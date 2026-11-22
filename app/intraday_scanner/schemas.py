from typing import Any, Literal

from pydantic import BaseModel


class ScannerRunStart(BaseModel):
    run_id: str
    status: Literal["RUNNING"]
    started_at: str
    market_status: dict[str, Any]
    already_running: bool


class ScannerStatus(BaseModel):
    current_run: dict[str, Any] | None
    progress: dict[str, Any] | None


class ScannerHistory(BaseModel):
    total: int
    limit: int
    offset: int
    runs: list[dict[str, Any]]
