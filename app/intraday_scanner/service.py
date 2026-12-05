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
from app.intraday_scanner.adapter import (
    ScannerAuthenticationError,
    load_scanner_symbols,
    run_authenticated_intraday_scan,
    scanner_market_status,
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


class ScannerServiceError(RuntimeError):
    pass


class ScannerMarketClosedError(ScannerServiceError):
    def __init__(self, market_status: dict[str, Any]):
        super().__init__("The market is closed; no scan was started.")
        self.market_status = jsonable_encoder(market_status)


class ScannerRunNotFoundError(ScannerServiceError):
    pass


class ScannerRunLockedError(ScannerServiceError):
    pass


def _thread_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _file_lock(path: Path, *, blocking: bool = False) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ScannerServiceError("Scanner lock files cannot be symbolic links.")
    thread_lock = _thread_lock(path)
    if not thread_lock.acquire(blocking=blocking):
        raise ScannerRunLockedError("A scanner run is already active.")
    descriptor = None
    acquired = False
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            if msvcrt is None:
                raise ScannerServiceError("Cross-process scanner locking is unavailable.")
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ScannerRunLockedError("A scanner run is already active.") from exc
        else:
            if fcntl is None:
                raise ScannerServiceError("Cross-process scanner locking is unavailable.")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ScannerRunLockedError("A scanner run is already active.") from exc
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
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.tmp-",
        dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                jsonable_encoder(payload),
                handle,
                ensure_ascii=True,
                allow_nan=False,
                indent=2,
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary_name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _read_json(path: Path) -> dict[str, Any] | None:
    for attempt in range(3):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as exc:
            if attempt < 2:
                time.sleep(0.01)
                continue
            logger.error(
                "Scanner state read failed file=%s category=%s",
                path.name,
                type(exc).__name__,
            )
    return None


def _normalize_candidate_directions(frame: pd.DataFrame) -> pd.DataFrame:
    normalized = frame.copy()
    if "direction" not in normalized:
        normalized["direction"] = None
    required = {
        "setup_ha_open",
        "setup_dwma",
        "setup_ha_close",
        "setup_ha_high",
        "confirmation_ha_close",
        "setup_candle_time",
        "confirmation_candle_time",
    }
    if normalized.empty or not required.issubset(normalized.columns):
        return normalized
    setup_open = pd.to_numeric(normalized["setup_ha_open"], errors="coerce")
    setup_ma = pd.to_numeric(normalized["setup_dwma"], errors="coerce")
    setup_close = pd.to_numeric(normalized["setup_ha_close"], errors="coerce")
    setup_high = pd.to_numeric(normalized["setup_ha_high"], errors="coerce")
    confirmation_close = pd.to_numeric(
        normalized["confirmation_ha_close"],
        errors="coerce",
    )
    setup_time = pd.to_datetime(normalized["setup_candle_time"], errors="coerce", utc=True)
    confirmation_time = pd.to_datetime(
        normalized["confirmation_candle_time"],
        errors="coerce",
        utc=True,
    )
    verified_long = (
        (setup_open < setup_ma)
        & (setup_close > setup_ma)
        & (confirmation_close > setup_high)
        & ((confirmation_time - setup_time) == pd.Timedelta(minutes=15))
        & (confirmation_time.dt.date == setup_time.dt.date)
    )
    missing_direction = normalized["direction"].isna() | normalized["direction"].eq("")
    normalized.loc[missing_direction & verified_long, "direction"] = "LONG"
    return normalized


def _csv_records(
    path: Path,
    *,
    normalize_directions: bool = False,
) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ScannerServiceError("The completed scanner archive is incomplete.")
    frame = pd.read_csv(path)
    if normalize_directions:
        frame = _normalize_candidate_directions(frame)
    frame = frame.astype(object).where(pd.notna(frame), None)
    return jsonable_encoder(frame.to_dict(orient="records"))


class ScannerService:
    def __init__(
        self,
        paths: ScannerPaths,
        *,
        scan_runner: Callable[..., dict[str, Any]] = run_authenticated_intraday_scan,
        clock: Callable[[], datetime] | None = None,
    ):
        self.paths = paths
        self.scan_runner = scan_runner
        self.clock = clock or (lambda: datetime.now(IST))
        self.runs_dir = paths.run_state / "runs"
        self.lock_path = paths.run_state / "scanner.lock"
        paths.ensure_writable()
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._recover_interrupted_runs()

    def _record_path(self, run_id: str) -> Path:
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise ScannerRunNotFoundError("Scanner run was not found.")
        path = self.runs_dir / f"{run_id}.json"
        if path.is_symlink():
            raise ScannerRunNotFoundError("Scanner run was not found.")
        return path

    def _load_record(self, run_id: str) -> dict[str, Any]:
        record = _read_json(self._record_path(run_id))
        if record is None:
            raise ScannerRunNotFoundError("Scanner run was not found.")
        for key in ("candidates", "candle_pairs"):
            rows = record.get(key)
            if isinstance(rows, list) and rows:
                frame = _normalize_candidate_directions(pd.DataFrame(rows))
                record[key] = frame.astype(object).where(pd.notna(frame), None).to_dict(
                    orient="records"
                )
        return record

    def _write_record(self, record: dict[str, Any]) -> None:
        _atomic_json(self._record_path(record["run_id"]), record)

    def _all_records(self) -> list[dict[str, Any]]:
        records = []
        for path in self.runs_dir.glob("*.json"):
            if path.is_symlink():
                continue
            record = _read_json(path)
            if record and RUN_ID_PATTERN.fullmatch(str(record.get("run_id", ""))):
                records.append(record)
        return sorted(
            records,
            key=lambda record: str(record.get("started_at", "")),
            reverse=True,
        )

    def _recover_locked(self) -> None:
        now = self.clock().astimezone(IST).isoformat()
        for record in self._all_records():
            if record.get("status") != "RUNNING":
                continue
            record.update({
                "status": "FAILED",
                "finished_at": now,
                "failure_reason": "Application stopped before the scan completed.",
                "progress": None,
            })
            self._write_record(record)

    def _recover_interrupted_runs(self) -> None:
        try:
            with _file_lock(self.lock_path):
                self._recover_locked()
        except ScannerRunLockedError:
            return

    def _market_status(self, now: datetime) -> dict[str, Any]:
        return scanner_market_status(now)

    def start(
        self,
        auth_session: KiteAuthSession,
        provider: Any,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        scan_now = now or self.clock()
        try:
            kite = auth_session.create_kite_client(verify_profile=True)
        except KiteAuthenticationError:
            raise ScannerAuthenticationError(
                "The Nexus Kite session is missing or expired; authenticate through Nexus Mobile."
            ) from None

        symbols = load_scanner_symbols()
        run_id = uuid4().hex
        lock = _file_lock(self.lock_path)
        try:
            lock.__enter__()
        except ScannerRunLockedError:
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
            raise ScannerRunLockedError(
                "A scanner run is already active."
            ) from None

        record = None
        worker_started = False
        try:
            self._recover_locked()
            market_status = self._market_status(scan_now)
            if not market_status["open"]:
                raise ScannerMarketClosedError(market_status)
            record = {
                "run_id": run_id,
                "status": "RUNNING",
                "started_at": scan_now.astimezone(IST).isoformat(),
                "finished_at": None,
                "market_status": jsonable_encoder(market_status),
                "universe_size": len(symbols),
                "successfully_scanned": 0,
                "successfully_evaluated": 0,
                "api_failures": 0,
                "failed_stocks": 0,
                "insufficient_history": 0,
                "historical_candles_retrieved": 0,
                "current_day_completed_candles": 0,
                "latest_completed_candle": None,
                "qualifying_stock_count": 0,
                "qualifying_candle_pair_count": 0,
                "long_signal_stocks": 0,
                "short_signal_stocks": 0,
                "long_signal_candles": 0,
                "short_signal_candles": 0,
                "progress": {
                    "completed_stocks": 0,
                    "total_stocks": len(symbols),
                    "active_symbol": None,
                },
                "diagnostics": [],
                "candidates": [],
                "candle_pairs": [],
                "failures": [],
                "failure_reason": None,
                "archive_run_id": None,
            }
            self._write_record(record)
            worker = threading.Thread(
                target=self._execute,
                args=(record, lock, auth_session, provider, symbols, kite, scan_now),
                name=f"intraday-scanner-{run_id[:8]}",
                daemon=True,
            )
            worker.start()
            worker_started = True
        except ScannerMarketClosedError:
            raise
        except Exception:
            if record is not None:
                record.update({
                    "status": "FAILED",
                    "finished_at": self.clock().astimezone(IST).isoformat(),
                    "failure_reason": "The scanner worker could not be started.",
                    "progress": None,
                })
                try:
                    self._write_record(record)
                except OSError:
                    logger.error("Could not persist failed scanner start run_id=%s", run_id)
            raise ScannerServiceError("The scanner could not be started.") from None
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

    def _update_progress(self, record: dict[str, Any], progress: dict[str, Any]) -> None:
        record["progress"] = progress
        self._write_record(record)

    def _execute(
        self,
        record: dict[str, Any],
        lock: Any,
        auth_session: KiteAuthSession,
        provider: Any,
        symbols: list[str],
        kite: Any,
        now: datetime,
    ) -> None:
        try:
            output_dir = self.paths.intraday_archives / "runs" / record["run_id"]
            result = self.scan_runner(
                auth_session,
                provider,
                now=now,
                symbols=symbols,
                paths=self.paths,
                output_dir=output_dir,
                kite_client=kite,
                progress_callback=lambda progress: self._update_progress(record, progress),
            )
            if not result.get("executed"):
                raise ScannerServiceError("The scanner did not complete a current-session run.")
            summary = result["summary"]
            archive_dir = (
                output_dir
                / "history"
                / str(summary["scan_date"])
                / f"run_{int(str(summary['run_id']).rsplit('_', 1)[1]):03d}"
            )
            candidates = _csv_records(
                archive_dir / "intraday_stock_summary.csv",
                normalize_directions=True,
            )
            candle_pairs = _csv_records(
                archive_dir / "intraday_signals.csv",
                normalize_directions=True,
            )
            failures = _csv_records(archive_dir / "intraday_failures.csv")
            complete = (
                int(summary.get("successfully_scanned", 0)) == int(summary.get("total_universe", -1))
                and int(summary.get("failed_stocks", 0)) == 0
                and int(summary.get("api_failures", 0)) == 0
            )
            record.update({
                "finished_at": summary.get("scan_completed_at") or self.clock().astimezone(IST).isoformat(),
                "market_status": jsonable_encoder(result.get("status", record["market_status"])),
                "universe_size": int(summary["total_universe"]),
                "successfully_scanned": int(summary.get("successfully_scanned", 0)),
                "successfully_evaluated": int(summary.get("successfully_evaluated", 0)),
                "api_failures": int(summary.get("api_failures", 0)),
                "failed_stocks": int(summary.get("failed_stocks", 0)),
                "insufficient_history": int(summary.get("insufficient_history", 0)),
                "historical_candles_retrieved": int(summary.get("historical_candles_retrieved", 0)),
                "current_day_completed_candles": int(summary.get("current_day_completed_candles", 0)),
                "latest_completed_candle": summary.get("latest_completed_candle"),
                "qualifying_stock_count": int(summary.get("unique_signal_stocks", 0)),
                "qualifying_candle_pair_count": int(summary.get("total_signal_candles", 0)),
                "long_signal_stocks": int(summary.get("long_signal_stocks", 0)),
                "short_signal_stocks": int(summary.get("short_signal_stocks", 0)),
                "long_signal_candles": int(summary.get("long_signal_candles", 0)),
                "short_signal_candles": int(summary.get("short_signal_candles", 0)),
                "diagnostics": result.get("diagnostics", []),
                "candidates": candidates,
                "candle_pairs": candle_pairs,
                "failures": failures,
                "archive_run_id": summary.get("run_id"),
                "summary": summary,
                "progress": None,
                "failure_reason": (
                    None if complete
                    else "The scan finished with missing or failed universe data."
                ),
                "status": "COMPLETED" if complete else "FAILED",
            })
            self._write_record(record)
            if complete:
                _atomic_json(
                    self.paths.run_state / "latest_success.json",
                    {"run_id": record["run_id"]},
                )
        except Exception as exc:
            logger.error(
                "Intraday scanner run failed run_id=%s category=%s",
                record["run_id"],
                type(exc).__name__,
            )
            record.update({
                "status": "FAILED",
                "finished_at": self.clock().astimezone(IST).isoformat(),
                "failure_reason": (
                    "Kite authentication expired before the scan completed."
                    if isinstance(exc, (KiteAuthenticationError, ScannerAuthenticationError))
                    else f"Scan execution failed ({type(exc).__name__})."
                ),
                "progress": None,
            })
            try:
                self._write_record(record)
            except OSError:
                logger.error("Could not persist failed scanner run run_id=%s", record["run_id"])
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
                "successfully_evaluated",
                "api_failures",
                "failed_stocks",
                "insufficient_history",
                "historical_candles_retrieved",
                "current_day_completed_candles",
                "latest_completed_candle",
                "qualifying_stock_count",
                "qualifying_candle_pair_count",
                "long_signal_stocks",
                "short_signal_stocks",
                "long_signal_candles",
                "short_signal_candles",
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
        pointer = _read_json(self.paths.run_state / "latest_success.json")
        record = (
            self._load_record(str(pointer["run_id"]))
            if pointer and pointer.get("run_id")
            else next(
                (row for row in self._all_records() if row.get("status") == "COMPLETED"),
                None,
            )
        )
        if record is None:
            raise ScannerRunNotFoundError("No completed scanner run is available.")
        if record.get("status") != "COMPLETED":
            raise ScannerRunNotFoundError("No completed scanner run is available.")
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
