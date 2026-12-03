from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi.encoders import jsonable_encoder

from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.daily_scanner.adapter import (
    DailyScannerAuthenticationError,
    daily_market_status,
    load_daily_symbols,
    run_authenticated_daily_scan,
)
from app.intraday_scanner.settings import ScannerPaths

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


IST = ZoneInfo("Asia/Kolkata")
RUN_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
logger = logging.getLogger(__name__)


class DailyScannerServiceError(RuntimeError):
    pass


class DailyScannerRunNotFoundError(DailyScannerServiceError):
    pass


class DailyScannerRunLockedError(DailyScannerServiceError):
    pass


def _thread_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    thread_lock = _thread_lock(path)
    if not thread_lock.acquire(blocking=False):
        raise DailyScannerRunLockedError("A daily scanner run is already active.")
    descriptor = None
    acquired = False
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            if msvcrt is None:
                raise DailyScannerServiceError("Cross-process daily scanner locking is unavailable.")
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise DailyScannerRunLockedError("A daily scanner run is already active.") from exc
        else:
            if fcntl is None:
                raise DailyScannerServiceError("Cross-process daily scanner locking is unavailable.")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DailyScannerRunLockedError("A daily scanner run is already active.") from exc
        acquired = True
        yield
    finally:
        if descriptor is not None:
            if acquired:
                if os.name == "nt":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
        thread_lock.release()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(jsonable_encoder(payload), handle, ensure_ascii=True, allow_nan=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return None


def _csv_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    frame = pd.read_csv(path)
    frame = frame.astype(object).where(pd.notna(frame), None)
    return jsonable_encoder(frame.to_dict(orient="records"))


class DailyScannerService:
    def __init__(
        self,
        paths: ScannerPaths,
        *,
        scan_runner: Callable[..., dict[str, Any]] = run_authenticated_daily_scan,
        clock: Callable[[], datetime] | None = None,
    ):
        self.paths = paths
        self.scan_runner = scan_runner
        self.clock = clock or (lambda: datetime.now(IST))
        self.runs_dir = paths.daily_run_state / "runs"
        self.lock_path = paths.daily_run_state / "daily-scanner.lock"
        paths.ensure_writable()
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._recover_interrupted_runs()

    def _record_path(self, run_id: str) -> Path:
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise DailyScannerRunNotFoundError("Daily scanner run was not found.")
        path = self.runs_dir / f"{run_id}.json"
        if path.is_symlink():
            raise DailyScannerRunNotFoundError("Daily scanner run was not found.")
        return path

    def _load_record(self, run_id: str) -> dict[str, Any]:
        record = _read_json(self._record_path(run_id))
        if record is None:
            raise DailyScannerRunNotFoundError("Daily scanner run was not found.")
        return record

    def _write_record(self, record: dict[str, Any]) -> None:
        _atomic_json(self._record_path(record["run_id"]), record)

    def _update_progress(self, record: dict[str, Any], progress: dict[str, Any]) -> None:
        record["progress"] = progress
        self._write_record(record)

    def _all_records(self) -> list[dict[str, Any]]:
        records = []
        for path in self.runs_dir.glob("*.json"):
            if path.is_symlink():
                continue
            record = _read_json(path)
            if record and RUN_ID_PATTERN.fullmatch(str(record.get("run_id", ""))):
                records.append(record)
        return sorted(records, key=lambda record: str(record.get("started_at", "")), reverse=True)

    def _recover_locked(self) -> None:
        now = self.clock().astimezone(IST).isoformat()
        for record in self._all_records():
            if record.get("status") == "RUNNING":
                record.update({
                    "status": "FAILED",
                    "finished_at": now,
                    "failure_reason": "Application stopped before the daily scan completed.",
                    "progress": None,
                })
                self._write_record(record)

    def _recover_interrupted_runs(self) -> None:
        try:
            with _file_lock(self.lock_path):
                self._recover_locked()
        except DailyScannerRunLockedError:
            return

    def start(
        self,
        auth_session: KiteAuthSession,
        provider: Any,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        scan_now = now or self.clock()
        market_status = daily_market_status(scan_now)

        try:
            kite = auth_session.create_kite_client(verify_profile=True)
        except KiteAuthenticationError:
            raise DailyScannerAuthenticationError(
                "The Nexus Kite session is missing or expired; authenticate through Nexus Mobile."
            ) from None

        symbols = load_daily_symbols()
        run_id = uuid4().hex
        try:
            lock = _file_lock(self.lock_path)
            lock.__enter__()
        except DailyScannerRunLockedError:
            active = next(
                (record for record in self._all_records() if record.get("status") == "RUNNING"),
                None,
            )
            if active is not None:
                return {
                    "run_id": active["run_id"],
                    "status": active["status"],
                    "started_at": active["started_at"],
                    "market_status": active["market_status"],
                    "already_running": True,
                }
            raise

        record = {
            "run_id": run_id,
            "status": "RUNNING",
            "started_at": scan_now.astimezone(IST).isoformat(),
            "finished_at": None,
            "market_status": jsonable_encoder(market_status),
            "universe_size": len(symbols),
            "successfully_scanned": 0,
            "failed_stocks": 0,
            "total_signals": 0,
            "near_miss_count": 0,
            "progress": {
                "completed_stocks": 0,
                "total_stocks": len(symbols),
                "active_symbol": None,
            },
            "signals": [],
            "near_misses": [],
            "failures": [],
            "summary": None,
            "archive_run_id": None,
            "failure_reason": None,
        }
        worker_started = False
        try:
            self._recover_locked()
            self._write_record(record)
            worker = threading.Thread(
                target=self._execute,
                args=(record, lock, auth_session, provider, symbols, kite),
                name=f"daily-scanner-{run_id[:8]}",
                daemon=True,
            )
            worker.start()
            worker_started = True
        except Exception:
            record.update({
                "status": "FAILED",
                "finished_at": self.clock().astimezone(IST).isoformat(),
                "failure_reason": "The daily scanner worker could not be started.",
                "progress": None,
            })
            self._write_record(record)
            raise DailyScannerServiceError("The daily scanner could not be started.") from None
        finally:
            if not worker_started:
                lock.__exit__(None, None, None)
        return {
            "run_id": run_id,
            "status": "RUNNING",
            "started_at": record["started_at"],
            "market_status": record["market_status"],
            "already_running": False,
        }

    def _execute(
        self,
        record: dict[str, Any],
        lock: Any,
        auth_session: KiteAuthSession,
        provider: Any,
        symbols: list[str],
        kite: Any,
    ) -> None:
        try:
            result = self.scan_runner(
                auth_session,
                provider,
                now=datetime.now(IST),
                symbols=symbols,
                paths=self.paths,
                output_dir=self.paths.daily_archives,
                kite_client=kite,
                progress_callback=lambda progress: self._update_progress(record, progress),
            )
            summary = result["summary"]
            signals = []
            confirmed_report = self.paths.daily_archives / "latest" / "scan_results_confirmed.csv"
            filenames = (
                ("scan_results_confirmed.csv",)
                if confirmed_report.is_file()
                else (
                    "scan_results_short_7_9.csv",
                    "scan_results_medium_10_15.csv",
                    "scan_results_long_16_plus.csv",
                )
            )
            for filename in filenames:
                signals.extend(_csv_records(self.paths.daily_archives / "latest" / filename))
            near_misses = _csv_records(self.paths.daily_archives / "latest" / "scan_near_misses.csv")
            failures = _csv_records(self.paths.daily_archives / "latest" / "scan_failures.csv")
            record.update({
                "status": "COMPLETED",
                "finished_at": summary.get("scan_completed_at") or datetime.now(IST).isoformat(),
                "successfully_scanned": int(summary.get("successfully_scanned", len(symbols) - len(failures))),
                "failed_stocks": int(summary.get("failed_stocks", len(failures))),
                "total_signals": int(summary.get("total_signals", len(signals))),
                "near_miss_count": int(summary.get("near_miss_count", len(near_misses))),
                "progress": None,
                "signals": signals,
                "near_misses": near_misses,
                "failures": failures,
                "summary": summary,
                "archive_run_id": summary.get("run_id"),
                "failure_reason": None,
            })
            self._write_record(record)
            _atomic_json(self.paths.daily_run_state / "latest_success.json", {"run_id": record["run_id"]})
        except Exception as exc:
            logger.error("Daily scanner run failed run_id=%s category=%s", record["run_id"], type(exc).__name__)
            record.update({
                "status": "FAILED",
                "finished_at": datetime.now(IST).isoformat(),
                "failure_reason": (
                    "Kite authentication expired before the daily scan completed."
                    if isinstance(exc, (KiteAuthenticationError, DailyScannerAuthenticationError))
                    else f"Daily scan execution failed ({type(exc).__name__})."
                ),
                "progress": None,
            })
            self._write_record(record)
        finally:
            lock.__exit__(None, None, None)

    def _history_item(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            key: record.get(key)
            for key in (
                "run_id",
                "status",
                "started_at",
                "finished_at",
                "market_status",
                "universe_size",
                "successfully_scanned",
                "failed_stocks",
                "total_signals",
                "near_miss_count",
                "archive_run_id",
                "failure_reason",
            )
        }

    def status(self) -> dict[str, Any]:
        self._recover_interrupted_runs()
        records = self._all_records()
        active = next((record for record in records if record["status"] == "RUNNING"), None)
        current = active or (records[0] if records else None)
        return {
            "current_run": self._history_item(current) if current else None,
            "progress": current.get("progress") if current else None,
        }

    def latest(self) -> dict[str, Any]:
        pointer = _read_json(self.paths.daily_run_state / "latest_success.json")
        record = (
            self._load_record(str(pointer["run_id"]))
            if pointer and pointer.get("run_id")
            else next((row for row in self._all_records() if row.get("status") == "COMPLETED"), None)
        )
        if record is None or record.get("status") != "COMPLETED":
            raise DailyScannerRunNotFoundError("No completed daily scanner run is available.")
        return record

    def history(self, *, limit: int, offset: int) -> dict[str, Any]:
        records = self._all_records()
        return {
            "total": len(records),
            "limit": limit,
            "offset": offset,
            "runs": [self._history_item(row) for row in records[offset:offset + limit]],
        }

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._load_record(run_id)

    def analytics(self) -> dict[str, Any]:
        analytics_dir = self.paths.daily_archives / "analytics"
        def csv_payload(name: str) -> list[dict[str, Any]]:
            return _csv_records(analytics_dir / name)
        return {
            "sessions": csv_payload("session_history.csv"),
            "signals": csv_payload("signal_history.csv"),
            "near_misses": csv_payload("near_miss_history.csv"),
        }
