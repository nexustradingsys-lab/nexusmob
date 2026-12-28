from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mission04.models import EventSeverity
from app.mission04.trade_events import persist_execution_event
from app.mission05.database import Mission05Database
from app.mission05.repository import Mission05Repository
from app.routes.jarvis_ui import JARVIS_HOME_HTML, JARVIS_HOME_SCRIPT
from app.routes.mission05_ui import MISSION05_UI_HTML, MISSION05_UI_SCRIPT, router


def test_mission05_status_and_daily_activity_use_only_its_own_ledger(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.kite_auth = None
    app.state.mission04_repository = None
    app.state.mission05_repository = Mission05Repository(Mission05Database(tmp_path / "mission05.sqlite3"))
    persist_execution_event(
        app.state.mission05_repository, session_id=None, event_type="INTRABAR_SETUP",
        idempotency_key="mission05:test", occurred_at=datetime(2026, 12, 22, 8, 30, tzinfo=timezone.utc),
        severity=EventSeverity.INFO, payload={"breakout_level": 25391.3},
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        status = client.get("/api/mission05/status")
        days = client.get("/api/mission05/activity/days")
        day = client.get("/api/mission05/activity/2026-12-22")
    assert status.status_code == 200
    assert status.json()["safety"]["paper_only"] is True
    assert days.json()["days"] == ["2026-12-22"]
    assert day.json()["events"][0]["payload"] == {"breakout_level": 25391.3}


def test_dashboard_has_independent_navigation_and_safe_activity_text():
    assert 'data-open-screen="mission05-rover"' in JARVIS_HOME_HTML
    assert 'aria-label="Original black panther mask"' in JARVIS_HOME_HTML
    assert "NIFTY 50 INTRABAR OPTIONS PANTHER" in JARVIS_HOME_HTML
    assert "NIFTY 50 INTRABAR FUTURES ROVER" in JARVIS_HOME_HTML
    assert "nexus:mission05-open" in JARVIS_HOME_SCRIPT
    assert 'id="mission05-rover-screen"' in MISSION05_UI_HTML
    assert "MISSION 05 — NIFTY 50 INTRABAR OPTIONS PANTHER" in MISSION05_UI_HTML
    assert "Buy CE for LONG at rounded spot +100" in MISSION05_UI_HTML
    assert "PE for SHORT at rounded spot -100" in MISSION05_UI_HTML
    assert "trails by 30 points after +50" in MISSION05_UI_HTML
    assert "paper futures lots" not in MISSION05_UI_HTML
    assert "/api/mission05/activity/" in MISSION05_UI_SCRIPT
    assert "event.payload ? '· '+JSON.stringify(event.payload)" in MISSION05_UI_SCRIPT
    assert "node.textContent=text" in MISSION05_UI_SCRIPT
