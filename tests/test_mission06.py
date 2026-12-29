from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mission06.core import Mission06PaperEngine, Mission06Store, Setup
from app.routes.mission06_ui import MISSION06_UI_HTML, MISSION06_UI_SCRIPT, router


IST = ZoneInfo("Asia/Kolkata")


class FakeKite:
    def instruments(self, exchange):
        assert exchange == "NSE"
        return [{
            "exchange": "NSE", "instrument_type": "EQ",
            "tradingsymbol": "TCS", "instrument_token": 12345,
        }]

    def order_margins(self, params):
        assert params[0]["product"] == "MIS"
        return [{"total": 20.2}]


def _setup(direction="LONG", setup_at=None):
    setup_at = setup_at or datetime(2026, 12, 29, 3, 45, tzinfo=timezone.utc)
    return Setup(
        symbol="TCS", direction=direction, setup_at=setup_at,
        setup_open=99, setup_high=100, setup_low=98, setup_close=101,
        ha_open=99, ha_high=100, ha_low=98, ha_close=101,
        dwma=99.5, trigger=100 if direction == "LONG" else 98,
        instrument_token=12345,
    )


def test_paper_entry_targets_ha_stop_and_reverse(tmp_path):
    store = Mission06Store(tmp_path / "mission06.sqlite3")
    engine = Mission06PaperEngine(store, clock=lambda: datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc))
    engine.arm_setups([_setup()])
    position = engine.process_tick(
        FakeKite(), "TCS", Decimal("101"), datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc),
        received_at=datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc),
    )
    assert position is not None
    assert position.quantity == 990
    assert position.slippage_pct > 0
    engine.monitor("TCS", position.target1, datetime(2026, 12, 29, 4, 5, tzinfo=timezone.utc))
    assert position.target1_hit
    assert position.remaining == 495
    engine.monitor_candle("TCS", "SHORT", Decimal("102"), datetime(2026, 12, 29, 4, 10, tzinfo=timezone.utc))
    engine.monitor_candle("TCS", "SHORT", Decimal("102"), datetime(2026, 12, 29, 4, 25, tzinfo=timezone.utc))
    assert position.ha_stop_used
    assert position.remaining == 248

    engine.arm_setups([_setup("SHORT", datetime(2026, 12, 29, 5, 45, tzinfo=timezone.utc))])
    reverse = engine.process_tick(
        FakeKite(), "TCS", Decimal("97"), datetime(2026, 12, 29, 6, 14, 59, tzinfo=timezone.utc),
        received_at=datetime(2026, 12, 29, 6, 14, 59, tzinfo=timezone.utc),
    )
    assert reverse is not None
    assert reverse.reversed
    assert reverse.direction == "SHORT"
    assert position.closed_at is not None
    assert position.reversal_used


def test_mission06_status_and_ui_have_trading_activity_and_slippage():
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = None
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/mission06/status")
    assert response.status_code == 200
    assert response.json()["paper_mode"] == "PAPER TRADING ONLY"
    assert "MISSION 06 — STOCKS FALCON" in MISSION06_UI_HTML
    assert "<h2>Status</h2>" in MISSION06_UI_HTML
    assert 'id="mission06-engine-status"' in MISSION06_UI_HTML
    assert 'id="mission06-worker-lease"' in MISSION06_UI_HTML
    assert 'id="mission06-kite-status"' in MISSION06_UI_HTML
    assert 'id="mission06-entry-cutoff"' in MISSION06_UI_HTML
    assert 'id="mission06-last-heartbeat"' in MISSION06_UI_HTML
    assert "Entry spot reference" in MISSION06_UI_SCRIPT
    assert "Simulated market execution" in MISSION06_UI_SCRIPT
    assert "Slippage" in MISSION06_UI_SCRIPT
    assert "const esc=" in MISSION06_UI_SCRIPT
