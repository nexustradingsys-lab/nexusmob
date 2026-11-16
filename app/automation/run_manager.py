import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterator, Optional
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.automation.schemas import (
    ArtifactInfo,
    RunListing,
    RunMetadata,
    RunStatus,
    StageStatus,
)

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


IST = ZoneInfo("Asia/Kolkata")
RUN_ID_PATTERN = re.compile(r"NX-(\d{8})-(\d{3})\Z")
SOP_FILENAMES = (
    "Nexus_Institutional_Equity_Trading_Desk_SOP_v6.0.pdf",
    "sop.yaml",
    "SHA256.txt",
)
DEFAULT_SOP_DIRECTORY = Path(__file__).resolve().parents[2] / "docs" / "sop" / "v6.0"
APPROVED_SOP_V6_SHA256 = "792D7A1766AFBD512732AFF7C470D83DA98F716840747BF0B557ADFA52E8EC05"
logger = logging.getLogger(__name__)


class RunManagerError(RuntimeError):
    pass


class InvalidRunIdError(RunManagerError):
    pass


class RunNotFoundError(RunManagerError):
    pass


class SopValidationError(RunManagerError):
    pass


class ArtifactExistsError(RunManagerError):
    pass


class RunLockError(RunManagerError):
    pass


class RunCreationError(RunManagerError):
    def __init__(self, run_id: str, message: str):
        super().__init__(message)
        self.run_id = run_id


@dataclass(frozen=True)
class SopResources:
    sop_id: str
    version: str
    filename: str
    sha256: str
    source_directory: Path


_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RunManagerError("Lock files cannot be symbolic links.")
    thread_lock = _thread_lock(path)
    acquired = thread_lock.acquire(blocking=blocking)
    if not acquired:
        raise RunLockError("Run is already locked.")
    descriptor = None
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            if msvcrt is None:
                raise RunManagerError("Windows file locking is unavailable.")
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(descriptor, mode, 1)
            except OSError as exc:
                raise RunLockError("Run is already locked.") from exc
        else:
            if fcntl is None:
                raise RunManagerError("POSIX file locking is unavailable.")
            mode = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(descriptor, mode)
            except BlockingIOError as exc:
                raise RunLockError("Run is already locked.") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        thread_lock.release()


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.tmp-", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        except OSError:
            pass
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _parse_metadata_yaml(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition(":")
            if not separator or not key.strip():
                raise SopValidationError("SOP metadata is malformed.")
            result[key.strip()] = value.strip().strip("\"'")
    except (OSError, UnicodeError) as exc:
        raise SopValidationError("SOP metadata could not be read.") from exc
    return result


def _parse_checksum(path: Path) -> tuple[str, str, str, str]:
    try:
        entries = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise SopValidationError("SOP checksum file could not be read.") from exc
    fields = {}
    for line in entries:
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    filename = fields.get("Filename")
    checksum = fields.get("SHA-256")
    version = fields.get("SOP version")
    title = fields.get("Document title")
    if (
        not filename
        or not checksum
        or not version
        or not title
        or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum)
    ):
        raise SopValidationError("SOP checksum file is malformed.")
    return filename, checksum.lower(), version, title


class RunManager:
    def __init__(
        self,
        runs_path: Path,
        sop_directory: Optional[Path] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        self.root = Path(runs_path).resolve()
        self.sop_directory = Path(sop_directory or DEFAULT_SOP_DIRECTORY).resolve()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._load_sop()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise RunManagerError("RunManager clock must return a timezone-aware datetime.")
        return now.astimezone(timezone.utc)

    def _load_sop(self) -> SopResources:
        metadata_path = self.sop_directory / "sop.yaml"
        checksum_path = self.sop_directory / "SHA256.txt"
        metadata = _parse_metadata_yaml(metadata_path)
        filename, listed_checksum, listed_version, listed_title = _parse_checksum(
            checksum_path
        )
        if (
            metadata.get("sop_id") != "nexus_institutional_equity_trading_desk"
            or metadata.get("version") != "6.0"
            or metadata.get("filename") != SOP_FILENAMES[0]
            or metadata.get("status") != "ACTIVE"
            or filename != SOP_FILENAMES[0]
            or listed_version != "6.0"
            or listed_title
            != "Nexus Institutional Equity Trading Desk \u2014 Standard Operating Procedure v6.0"
            or metadata.get("sha256", "").lower() != listed_checksum
        ):
            raise SopValidationError("The configured active SOP is not the approved v6.0 resource.")
        pdf_path = self.sop_directory / filename
        try:
            digest = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise SopValidationError("The active SOP PDF could not be read.") from exc
        if digest.upper() != APPROVED_SOP_V6_SHA256:
            message = (
                "The active SOP v6.0 PDF does not match the independently approved "
                f"SHA-256 ({APPROVED_SOP_V6_SHA256}). Restore the approved committed "
                "SOP resource before initializing automation or creating runs."
            )
            logger.error("SOP validation failed: %s", message)
            raise SopValidationError(message)
        if digest != listed_checksum or metadata.get("sha256", "").lower() != digest:
            raise SopValidationError(
                "The active SOP sidecar checksums do not match the approved PDF. "
                "Restore the committed v6.0 SOP metadata."
            )
        for resource in SOP_FILENAMES:
            if not (self.sop_directory / resource).is_file():
                raise SopValidationError("An active SOP resource is missing.")
        return SopResources(
            sop_id=metadata["sop_id"],
            version=metadata["version"],
            filename=filename,
            sha256=digest,
            source_directory=self.sop_directory,
        )

    def validate_sop(self) -> SopResources:
        return self._load_sop()

    def _sequence_path(self, date_key: str) -> Path:
        return self.root / f".sequence-{date_key}"

    def _allocate_run_directory(self, date_key: str) -> tuple[str, Path]:
        self.root.mkdir(parents=True, exist_ok=True)
        counter_path = self._sequence_path(date_key)
        with _file_lock(self.root / ".allocation.lock"):
            if counter_path.is_symlink():
                raise RunManagerError("Persistent run sequence cannot be a symbolic link.")
            try:
                raw_counter = counter_path.read_text(encoding="ascii").strip()
                last_sequence = int(raw_counter) if raw_counter else 0
            except FileNotFoundError:
                last_sequence = 0
            except (OSError, ValueError) as exc:
                raise RunManagerError("Persistent run sequence is invalid.") from exc
            if not 0 <= last_sequence <= 999:
                raise RunManagerError("Daily run sequence is exhausted or invalid.")
            sequence = last_sequence
            while sequence < 999:
                sequence += 1
                _atomic_write(counter_path, f"{sequence:03d}\n".encode("ascii"))
                run_id = f"NX-{date_key}-{sequence:03d}"
                run_directory = self.root / run_id
                try:
                    run_directory.mkdir()
                except FileExistsError:
                    continue
                return run_id, run_directory
        raise RunManagerError("Daily run sequence is exhausted.")

    def _metadata_path(self, run_directory: Path) -> Path:
        return run_directory / "run-metadata.json"

    def _ensure_inside_root(self, path: Path) -> Path:
        resolved = path.resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise RunManagerError("Requested path is outside the analysis root.") from exc
        return resolved

    def _ensure_inside_run(self, path: Path, run_directory: Path) -> Path:
        resolved = self._ensure_inside_root(path)
        try:
            resolved.relative_to(run_directory.resolve())
        except ValueError as exc:
            raise RunManagerError("Requested path is outside the run directory.") from exc
        return resolved

    def _reject_symlink_components(self, run_directory: Path, relative: Path) -> Path:
        candidate = run_directory
        for component in relative.parts:
            candidate = candidate / component
            if candidate.is_symlink():
                raise RunManagerError("Artifact paths cannot contain symbolic links.")
        return candidate

    def _validated_run_id(self, run_id: str) -> str:
        if not isinstance(run_id, str):
            raise InvalidRunIdError("Invalid run ID.")
        match = RUN_ID_PATTERN.fullmatch(run_id)
        if match is None:
            raise InvalidRunIdError("Invalid run ID.")
        try:
            datetime.strptime(match.group(1), "%Y%m%d")
        except ValueError as exc:
            raise InvalidRunIdError("Invalid run ID date.") from exc
        return run_id

    def get_run_directory(self, run_id: str) -> Path:
        run_id = self._validated_run_id(run_id)
        candidate = self.root / run_id
        if candidate.is_symlink():
            raise RunNotFoundError("Run not found.")
        path = self._ensure_inside_root(candidate)
        if not path.is_dir():
            raise RunNotFoundError("Run not found.")
        return path

    def _load_metadata(self, run_id: str) -> RunMetadata:
        run_directory = self.get_run_directory(run_id)
        candidate = self._metadata_path(run_directory)
        if candidate.is_symlink():
            raise RunNotFoundError("Run metadata not found.")
        path = self._ensure_inside_root(candidate)
        if not path.is_file():
            raise RunNotFoundError("Run metadata not found.")
        try:
            metadata = RunMetadata.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError) as exc:
            raise RunManagerError("Run metadata is unreadable or invalid.") from exc
        if metadata.run_id != run_id:
            raise RunManagerError("Run metadata does not match its directory.")
        return metadata

    def create_run(self) -> RunMetadata:
        sop = self._load_sop()
        now_utc = self._now()
        now_ist = now_utc.astimezone(IST)
        run_id, run_directory = self._allocate_run_directory(now_ist.strftime("%Y%m%d"))
        metadata = RunMetadata(
            run_id=run_id,
            created_at_utc=now_utc,
            created_at_ist=now_ist,
            updated_at_utc=now_utc,
            updated_at_ist=now_ist,
            status=RunStatus.CREATED,
            sop_id=sop.sop_id,
            sop_version=sop.version,
            sop_sha256=sop.sha256,
            timestamps={"created": now_utc},
        )
        try:
            self._write_metadata(run_directory, metadata)
            for stage_directory in ("Stage_0", "Stage_1", "Stage_2", "SOP"):
                (run_directory / stage_directory).mkdir()
            self._copy_sop_resources(run_id, sop)
            return metadata
        except Exception as creation_error:
            metadata_path = self._metadata_path(run_directory)
            if metadata_path.is_file():
                try:
                    self.mark_run_failed(
                        run_id, "Run creation failed during resource initialization."
                    )
                except Exception as status_error:
                    raise RunCreationError(
                        run_id,
                        "Run creation failed and its failure status could not be persisted.",
                    ) from status_error
            raise RunCreationError(run_id, "Run directory creation failed.") from creation_error

    def _write_metadata(self, run_directory: Path, metadata: RunMetadata) -> None:
        path = self._ensure_inside_run(self._metadata_path(run_directory), run_directory)
        content = json.dumps(
            metadata.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        _atomic_write(path, content)

    def _copy_sop_resources(self, run_id: str, sop: SopResources) -> None:
        for filename in SOP_FILENAMES:
            source = sop.source_directory / filename
            destination = Path("SOP") / filename
            self.write_bytes_artifact(run_id, destination, source.read_bytes())
        copied_pdf = self.read_bytes_artifact(run_id, Path("SOP") / sop.filename)
        if hashlib.sha256(copied_pdf).hexdigest() != sop.sha256:
            raise SopValidationError("Copied SOP PDF checksum verification failed.")
        for filename in ("sop.yaml", "SHA256.txt"):
            source_bytes = (sop.source_directory / filename).read_bytes()
            if self.read_bytes_artifact(run_id, Path("SOP") / filename) != source_bytes:
                raise SopValidationError("Copied SOP metadata verification failed.")

    @contextmanager
    def _metadata_lock(self, run_directory: Path) -> Iterator[None]:
        with _file_lock(run_directory / ".metadata.lock"):
            yield

    def _update_metadata(self, run_id: str, mutate: Callable[[RunMetadata], RunMetadata]) -> RunMetadata:
        run_directory = self.get_run_directory(run_id)
        with self._metadata_lock(run_directory):
            metadata = self._load_metadata(run_id)
            updated = mutate(metadata)
            self._write_metadata(run_directory, updated)
            return updated

    def _updated(self, metadata: RunMetadata, **changes) -> RunMetadata:
        now_utc = self._now()
        now_ist = now_utc.astimezone(IST)
        timestamps = dict(metadata.timestamps)
        event = changes.pop("_event", None)
        timestamps["updated"] = now_utc
        if event:
            timestamps[event] = now_utc
        return metadata.model_copy(
            update={
                **changes,
                "updated_at_utc": now_utc,
                "updated_at_ist": now_ist,
                "timestamps": timestamps,
            }
        )

    def get_run(self, run_id: str) -> RunMetadata:
        return self._load_metadata(run_id)

    def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        current_stage: Optional[str] = None,
        error: Optional[str] = None,
    ) -> RunMetadata:
        if current_stage not in {None, "STAGE_0", "STAGE_1", "STAGE_2"}:
            raise ValueError("Invalid current stage.")
        if error is not None and not isinstance(error, str):
            raise ValueError("Error must be a string or None.")
        run_status = RunStatus(status)
        if run_status in {RunStatus.COMPLETED, RunStatus.NO_TRADE}:
            raise ValueError(
                "Use complete_run() to set COMPLETED or NO_TRADE status."
            )
        return self._update_metadata(
            run_id,
            lambda metadata: self._updated(
                metadata,
                status=run_status,
                current_stage=current_stage,
                error=error,
                _event=f"status_{run_status.value.lower()}",
            ),
        )

    def update_stage_status(
        self,
        run_id: str,
        stage: str,
        status: StageStatus,
        *,
        error: Optional[str] = None,
    ) -> RunMetadata:
        if stage not in {"STAGE_0", "STAGE_1", "STAGE_2"}:
            raise ValueError("Invalid stage.")
        stage_status = StageStatus(status)
        def mutate(metadata: RunMetadata) -> RunMetadata:
            statuses = metadata.stage_status.model_dump()
            statuses[stage] = stage_status
            changes = {
                "stage_status": type(metadata.stage_status)(**statuses),
                "_event": f"{stage.lower()}_{stage_status.value.lower()}",
            }
            if stage_status == StageStatus.RUNNING:
                changes.update(status=RunStatus.RUNNING, current_stage=stage, error=None)
            elif stage_status == StageStatus.FAILED:
                changes.update(status=RunStatus.FAILED, current_stage=stage, error=error)
            return self._updated(metadata, **changes)
        return self._update_metadata(run_id, mutate)

    def mark_stage_skipped(self, run_id: str, stage: str) -> RunMetadata:
        return self.update_stage_status(run_id, stage, StageStatus.SKIPPED)

    def mark_run_failed(
        self, run_id: str, error: str, *, stage: Optional[str] = None
    ) -> RunMetadata:
        if stage is not None:
            return self.update_stage_status(run_id, stage, StageStatus.FAILED, error=error)
        return self.update_run_status(run_id, RunStatus.FAILED, error=error)

    def complete_run(
        self, run_id: str, status: RunStatus = RunStatus.COMPLETED
    ) -> RunMetadata:
        terminal_status = RunStatus(status)
        if terminal_status not in {RunStatus.COMPLETED, RunStatus.NO_TRADE}:
            raise ValueError("A completed run must be COMPLETED or NO_TRADE.")
        def complete(metadata: RunMetadata) -> RunMetadata:
            terminal_stages = {StageStatus.COMPLETED, StageStatus.SKIPPED}
            if any(
                stage_status not in terminal_stages
                for stage_status in metadata.stage_status.model_dump().values()
            ):
                raise RunManagerError("All stages must complete or be skipped first.")
            return self._updated(
                metadata,
                status=terminal_status,
                current_stage=None,
                error=None,
                _event=f"status_{terminal_status.value.lower()}",
            )
        return self._update_metadata(run_id, complete)

    def write_json_artifact(self, run_id: str, name: str | Path, value) -> Path:
        try:
            content = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise RunManagerError("Artifact value is not valid JSON.") from exc
        return self.write_bytes_artifact(run_id, name, content)

    def write_bytes_artifact(self, run_id: str, name: str | Path, content: bytes) -> Path:
        run_directory = self.get_run_directory(run_id)
        relative = self._validate_artifact_name(name)
        if relative == Path("run-metadata.json"):
            raise RunManagerError("Run metadata must be updated through status methods.")
        candidate = self._reject_symlink_components(run_directory, relative)
        destination = self._ensure_inside_run(candidate, run_directory)
        with _file_lock(run_directory / ".artifacts.lock"):
            if destination.exists():
                raise ArtifactExistsError("Immutable artifact already exists.")
            _atomic_write(destination, content)
        return destination

    def _validate_artifact_name(self, name: str | Path) -> Path:
        raw_name = str(name)
        if not raw_name:
            raise RunManagerError("Invalid artifact name.")
        normalized_name = raw_name.replace("\\", "/")
        if any(part in {"", ".", ".."} for part in normalized_name.split("/")):
            raise RunManagerError("Invalid artifact name.")
        windows_path = PureWindowsPath(raw_name)
        relative = Path(normalized_name)
        if (
            relative.is_absolute()
            or windows_path.is_absolute()
            or windows_path.drive
            or any(part == ".." for part in windows_path.parts)
        ):
            raise RunManagerError("Invalid artifact name.")
        if any(part.startswith(".") for part in relative.parts):
            raise RunManagerError("Invalid artifact name.")
        return relative

    def read_json_artifact(self, run_id: str, name: str | Path):
        content = self.read_bytes_artifact(run_id, name)
        try:
            return json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunManagerError("Artifact is not valid JSON.") from exc

    def read_bytes_artifact(self, run_id: str, name: str | Path) -> bytes:
        run_directory = self.get_run_directory(run_id)
        relative = self._validate_artifact_name(name)
        try:
            candidate = self._reject_symlink_components(run_directory, relative)
            path = self._ensure_inside_run(candidate, run_directory)
        except RunManagerError as exc:
            raise RunNotFoundError("Artifact not found.") from exc
        if not path.is_file():
            raise RunNotFoundError("Artifact not found.")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise RunNotFoundError("Artifact not found.") from exc

    def list_artifacts(self, run_id: str) -> list[ArtifactInfo]:
        run_directory = self.get_run_directory(run_id)
        artifacts = []
        for path in run_directory.rglob("*"):
            if (
                path.is_symlink()
                or not path.is_file()
                or path.name.startswith(".")
                or ".tmp-" in path.name
            ):
                continue
            resolved = self._ensure_inside_run(path, run_directory)
            artifacts.append(
                ArtifactInfo(
                    name=path.relative_to(run_directory).as_posix(),
                    size_bytes=path.stat().st_size,
                )
            )
        return sorted(artifacts, key=lambda item: item.name)

    def _layout_complete(self, run_directory: Path) -> bool:
        return (
            self._metadata_path(run_directory).is_file()
            and all(
                not (run_directory / stage).is_symlink()
                and (run_directory / stage).is_dir()
                for stage in ("Stage_0", "Stage_1", "Stage_2")
            )
            and not (run_directory / "SOP").is_symlink()
            and (run_directory / "SOP").is_dir()
            and all(
                not (run_directory / "SOP" / filename).is_symlink()
                and (run_directory / "SOP" / filename).is_file()
                for filename in SOP_FILENAMES
            )
        )

    def _is_run_locked(self, run_directory: Path) -> bool:
        lock_path = run_directory / ".execution.lock"
        if not lock_path.exists():
            return False
        try:
            with _file_lock(lock_path, blocking=False):
                return False
        except RunLockError:
            return True

    def list_runs(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        status: Optional[RunStatus] = None,
    ) -> list[RunListing]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Invalid pagination values.")
        status_filter = RunStatus(status) if status is not None else None
        entries = []
        if not self.root.is_dir():
            return entries
        for directory in self.root.iterdir():
            match = RUN_ID_PATTERN.fullmatch(directory.name)
            if match is None or directory.is_symlink() or not directory.is_dir():
                continue
            try:
                metadata = self._load_metadata(directory.name)
            except RunManagerError:
                if status_filter is not None:
                    continue
                entries.append(
                    RunListing(
                        run_id=directory.name,
                        incomplete=True,
                        interrupted=False,
                    )
                )
                continue
            if status_filter is not None and metadata.status != status_filter:
                continue
            entries.append(
                RunListing(
                    run_id=metadata.run_id,
                    status=metadata.status,
                    current_stage=metadata.current_stage,
                    created_at_utc=metadata.created_at_utc,
                    updated_at_utc=metadata.updated_at_utc,
                    incomplete=not self._layout_complete(directory),
                    interrupted=(
                        metadata.status == RunStatus.RUNNING
                        and not self._is_run_locked(directory)
                    ),
                )
            )
        entries.sort(key=lambda item: item.run_id, reverse=True)
        return entries[offset : offset + limit]

    def health(self) -> dict[str, str | bool]:
        try:
            self._load_sop()
            sop_valid = True
        except SopValidationError:
            sop_valid = False
        parent = self.root
        if parent.exists() and not parent.is_dir():
            return {
                "status": "DEGRADED",
                "sop_valid": sop_valid,
                "storage_available": False,
            }
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        storage_available = parent.is_dir() and os.access(parent, os.W_OK)
        return {
            "status": "READY" if sop_valid and storage_available else "DEGRADED",
            "sop_valid": sop_valid,
            "storage_available": storage_available,
        }

    @contextmanager
    def lock_run(self, run_id: str, *, blocking: bool = False) -> Iterator[None]:
        run_directory = self.get_run_directory(run_id)
        with _file_lock(run_directory / ".execution.lock", blocking=blocking):
            yield
