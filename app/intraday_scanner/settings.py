from dataclasses import dataclass
import os
from pathlib import Path
import tempfile


@dataclass(frozen=True)
class ScannerPaths:
    analysis_root: Path
    daily_archives: Path
    intraday_archives: Path
    run_state: Path
    logs: Path
    daily_run_state: Path

    @classmethod
    def from_env(
        cls,
        analysis_runs_path: Path,
        environ: dict[str, str] | None = None,
    ) -> "ScannerPaths":
        env = os.environ if environ is None else environ
        analysis_root = Path(analysis_runs_path).resolve()
        scanner_root = Path(
            env.get("KITE_SCANNER_STORAGE_ROOT") or analysis_root / "kite-scanner"
        ).resolve()
        paths = cls(
            analysis_root=analysis_root,
            daily_archives=Path(
                env.get("KITE_SCANNER_DAILY_ARCHIVE_PATH") or scanner_root / "daily"
            ).resolve(),
            intraday_archives=Path(
                env.get("KITE_SCANNER_INTRADAY_ARCHIVE_PATH") or scanner_root / "intraday"
            ).resolve(),
            run_state=Path(
                env.get("KITE_SCANNER_RUN_STATE_PATH") or scanner_root / "state"
            ).resolve(),
            logs=Path(
                env.get("KITE_SCANNER_LOG_PATH") or scanner_root / "logs"
            ).resolve(),
            daily_run_state=Path(
                env.get("KITE_SCANNER_DAILY_RUN_STATE_PATH") or scanner_root / "daily-state"
            ).resolve(),
        )
        for path in (paths.daily_archives, paths.intraday_archives, paths.run_state, paths.logs, paths.daily_run_state):
            if not path.is_relative_to(analysis_root):
                raise ValueError("Scanner storage paths must remain under ANALYSIS_RUNS_PATH.")
        return paths

    def ensure_writable(self) -> None:
        for path in (self.daily_archives, self.intraday_archives, self.run_state, self.logs, self.daily_run_state):
            path.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix=".kite-scanner-write-check-",
                dir=path,
                delete=True,
            ):
                pass
