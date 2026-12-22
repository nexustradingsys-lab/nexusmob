from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import time
from typing import Callable, TypeVar

from app.mission04.market_data import MarketDataUnavailableError


_T = TypeVar("_T")


class SharedQuoteLimiter:
    """Reserve quote request start times across worker processes."""

    def __init__(
        self,
        path: str | Path,
        *,
        interval_seconds: float = 1.1,
        max_wait_seconds: float = 10,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if interval_seconds < 1 or max_wait_seconds <= 0:
            raise ValueError("Invalid shared quote rate limit.")
        self.path = Path(path)
        self.interval_seconds = interval_seconds
        self.max_wait_seconds = max_wait_seconds
        self.clock = clock
        self.sleep = sleep
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS quote_rate_limit "
                    "(id INTEGER PRIMARY KEY CHECK (id = 1), next_at REAL NOT NULL)"
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise MarketDataUnavailableError("Shared quote limiter is unavailable.") from exc

    def call(self, operation: Callable[[], _T]) -> _T:
        try:
            with closing(sqlite3.connect(self.path, timeout=20, isolation_level=None)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                now = self.clock()
                row = connection.execute(
                    "SELECT next_at FROM quote_rate_limit WHERE id = 1"
                ).fetchone()
                delay = max(0, float(row[0]) - now) if row is not None else 0
                if delay > self.max_wait_seconds:
                    connection.rollback()
                    raise MarketDataUnavailableError("Shared quote rate limit backlog is too large.")
                if delay:
                    self.sleep(delay)
                try:
                    return operation()
                finally:
                    connection.execute(
                        "INSERT INTO quote_rate_limit(id, next_at) VALUES (1, ?) "
                        "ON CONFLICT(id) DO UPDATE SET next_at = excluded.next_at",
                        (self.clock() + self.interval_seconds,),
                    )
                    connection.commit()
        except sqlite3.Error as exc:
            raise MarketDataUnavailableError("Shared quote limiter is unavailable.") from exc
