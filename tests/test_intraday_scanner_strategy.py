from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.intraday_scanner.adapter import _load_scanner_implementation


IST = ZoneInfo("Asia/Kolkata")
intraday_scanner = _load_scanner_implementation()


@pytest.mark.parametrize(
    ("direction", "setup_open", "setup_close", "confirmation_high", "confirmation_low"),
    [
        ("LONG", 99.0, 101.0, 103.0, 99.0),
        ("SHORT", 101.0, 99.0, 101.0, 97.0),
    ],
)
def test_wick_breakout_requires_completed_confirmation(
    monkeypatch, direction, setup_open, setup_close, confirmation_high, confirmation_low
):
    dates = pd.date_range("2026-11-20 09:30", periods=2, freq="15min", tz=IST)
    raw = pd.DataFrame({
        "date": dates, "open": [100.0, 100.0], "high": [102.0, 102.0],
        "low": [98.0, 98.0], "close": [100.0, 100.0],
    })
    ha = pd.DataFrame({
        "date": dates, "open": [setup_open, 100.0],
        "high": [102.0, confirmation_high], "low": [98.0, confirmation_low],
        "close": [setup_close, 100.0],
    })
    monkeypatch.setattr(intraday_scanner, "to_heikin_ashi", lambda _: ha)
    monkeypatch.setattr(
        intraday_scanner, "dwma", lambda close, length: pd.Series([100.0] * len(close)),
    )
    early, _ = intraday_scanner.calculate_intraday_signals(
        raw, "2026-11-20", datetime(2026, 11, 20, 9, 50, tzinfo=IST),
    )
    closed, _ = intraday_scanner.calculate_intraday_signals(
        raw, "2026-11-20", datetime(2026, 11, 20, 10, 0, tzinfo=IST),
    )
    assert early == []
    assert len(closed) == 1
    assert closed[0]["direction"] == direction
    assert closed[0]["confirmation_basis"] == "HA_WICK"
    assert closed[0]["breakout_points"] == 1.0
    assert closed[0]["breakout_pct"] == (0.98 if direction == "LONG" else 1.02)

    ha.loc[1, "high" if direction == "LONG" else "low"] = (
        102.0 if direction == "LONG" else 98.0
    )
    equal, _ = intraday_scanner.calculate_intraday_signals(
        raw, "2026-11-20", datetime(2026, 11, 20, 10, 0, tzinfo=IST),
    )
    assert equal == []
