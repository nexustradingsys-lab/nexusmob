"""Canonical reusable scanner package."""

from __future__ import annotations

from typing import Any


def run_intraday_scan(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run the canonical intraday scanner with an authenticated Kite client."""
    from .intraday_scanner import run_intraday_scan as implementation

    return implementation(*args, **kwargs)


def run_daily_scan(*args: Any, **kwargs: Any) -> Any:
    """Run the independent daily scanner."""
    from .scanner import run_scan

    return run_scan(*args, **kwargs)


__all__ = ["run_daily_scan", "run_intraday_scan"]
