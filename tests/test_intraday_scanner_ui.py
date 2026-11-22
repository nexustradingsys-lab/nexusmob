from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.mobile import router


def test_mobile_page_preserves_existing_controls_and_renders_intraday_scanner():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        response = client.get("/mobile")

    assert response.status_code == 200
    html = response.text
    for existing_control in (
        'id="kite-login"',
        'id="kite-logout"',
        'data-stage="stage0"',
        'data-stage="stage1"',
        'id="symbols"',
        'id="stage2"',
        "refreshKiteStatus()",
        "/auth/zerodha/status",
        "/mobile/stage2/raw",
    ):
        assert existing_control in html
    for scanner_element in (
        'id="scanner-title"',
        "Intraday Scanner",
        "RUN INTRADAY SCAN",
        'id="scanner-market-status"',
        'id="scanner-current-time"',
        'id="scanner-latest-candle"',
        'id="scanner-last-scan"',
        'id="scanner-summary"',
        'id="scanner-candidates"',
        'id="scanner-verification"',
        'id="scanner-history"',
        'id="scanner-history-prev"',
        'id="scanner-history-next"',
    ):
        assert scanner_element in html


def test_scanner_page_uses_only_phase_three_api_and_is_mobile_friendly():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        html = client.get("/mobile").text

    assert "const api = '/api/intraday-scanner';" in html
    for endpoint in ("api+'/run'", "api+'/status'", "api+'/latest'", "`${api}/history?", "`${api}/history/"):
        assert endpoint in html
    assert "method:'POST'" in html
    assert "localStorage" not in html
    assert "scanner-candle-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))" in html
    assert "@media(max-width:520px)" in html
    assert "No candidates in this successful scan." in html
    assert "aria-live=\"polite\"" in html
    for interaction in (
        "setActive(true)",
        "setInterval(refreshStatus,2500)",
        "refreshLatest(); await refreshHistory()",
        "Kite session expired or unavailable.",
        "Market is closed; no scan was started.",
        "No candidates in this successful scan.",
        "history/${encodeURIComponent(runId)}",
        "confirmation_minus_setup_high_pct",
        "row[prefix+'_ha_open']",
        "row[prefix+'_ha_close']",
        "IST Timestamp",
    ):
        assert interaction in html
