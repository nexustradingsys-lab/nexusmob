import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import main
from app.auth import zerodha
from app.config import Settings
from app.routes.mobile import _private_auth_client


def settings_for(path: Path, token: str = "") -> Settings:
    return Settings("api-key", "api-secret", token, Path("archive"), "INFO", "127.0.0.1", 8000, 5, 1, path)


class FakeKite:
    def __init__(self, api_key, timeout=None):
        self.api_key = api_key
        self.timeout = timeout
        self.access_token = None

    def login_url(self):
        return "https://kite.zerodha.com/connect/login?api_key=masked&v=3"

    def generate_session(self, request_token, api_secret):
        return {
            "access_token": "session-access-token",
            "user_id": "u-100",
            "login_time": datetime(2026, 10, 4, tzinfo=timezone.utc),
        }

    def set_access_token(self, access_token):
        self.access_token = access_token

    def profile(self):
        if self.access_token == "expired-session-token":
            raise RuntimeError("simulated expired token")
        return {"user_id": "u-100"}

    def instruments(self):
        return []


def state_from_login_url(login_url: str) -> str:
    outer_query = parse_qs(urlsplit(login_url).query)
    redirect_params = parse_qs(outer_query["redirect_params"][0])
    return redirect_params["state"][0]


def test_login_url_generation(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    auth = zerodha.KiteAuthSession(settings_for(tmp_path / "session.json"))
    session_id = auth.new_login_session_id()
    login_url = auth.get_login_url(session_id)
    query = parse_qs(urlsplit(login_url).query)

    assert urlsplit(login_url).scheme == "https"
    assert urlsplit(login_url).netloc == "kite.zerodha.com"
    assert query["api_key"] == ["masked"]
    assert query["v"] == ["3"]
    assert auth.consume_login_state(state_from_login_url(login_url), session_id) is True


def test_login_state_is_browser_bound_single_use_and_expires(tmp_path):
    now = [1_000.0]
    state_store = zerodha.KiteLoginStateStore(
        zerodha.KiteSessionStore(tmp_path / "auth" / "session.json"),
        clock=lambda: now[0],
    )
    browser_session = zerodha.KiteAuthSession.new_login_session_id()
    other_browser_session = zerodha.KiteAuthSession.new_login_session_id()

    state = state_store.issue(browser_session)
    assert state_store.consume(state, other_browser_session) is False
    assert state_store.consume(state, browser_session) is True
    assert state_store.consume(state, browser_session) is False

    expired_state = state_store.issue(browser_session)
    now[0] += zerodha.LOGIN_STATE_TTL_SECONDS
    assert state_store.consume(expired_state, browser_session) is False


def test_concurrent_login_attempts_are_independent_and_state_is_consumed_once(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    auth = zerodha.KiteAuthSession(settings_for(tmp_path / "session.json"))
    session_id = auth.new_login_session_id()

    first_state = state_from_login_url(auth.get_login_url(session_id))
    second_state = state_from_login_url(auth.get_login_url(session_id))
    assert first_state != second_state
    assert auth.consume_login_state(first_state, session_id) is True
    assert auth.consume_login_state(second_state, session_id) is True

    replay_state = state_from_login_url(auth.get_login_url(session_id))
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(
                lambda _: auth.consume_login_state(replay_state, session_id),
                range(8),
            )
        )
    assert results.count(True) == 1
    assert results.count(False) == 7


def test_callback_exchange_persists_mobile_session_and_safe_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    path = tmp_path / "auth" / "session.json"
    auth = zerodha.KiteAuthSession(settings_for(path))

    result = auth.authenticate("request-token-value")
    stored = json.loads(path.read_text(encoding="utf-8"))

    assert result == {"authenticated": True, "session_valid": True}
    assert stored == {
        "version": 1,
        "access_token": "session-access-token",
        "user_id": "u-100",
        "login_time": "2026-10-04T00:00:00+00:00",
    }
    assert "token_length" not in auth.status()
    assert "session-access-token" not in str(result)
    assert "token_sha256" not in auth.status()
    assert "session-access-token" not in str(auth.status())
    assert "request-token-value" not in path.read_text(encoding="utf-8")


def test_persisted_session_loads_before_bootstrap_token(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    path = tmp_path / "session.json"
    zerodha.KiteSessionStore(path).replace({"version": 1, "access_token": "session-access-token"})
    auth = zerodha.KiteAuthSession(settings_for(path, token="stale-bootstrap-token"))

    client = auth.initialize()

    assert client is not None
    assert client.access_token == "session-access-token"
    assert auth.status()["session_source"] == "persisted"
    assert auth.status()["authenticated"] is True


def test_invalid_persisted_token_blocks_bootstrap_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    path = tmp_path / "session.json"
    zerodha.KiteSessionStore(path).replace({"version": 1, "access_token": "expired-session-token"})
    auth = zerodha.KiteAuthSession(settings_for(path, token="stale-bootstrap-token"))

    assert auth.initialize() is None
    state = auth.status()
    assert state["authenticated"] is False
    assert state["action_required"] == "LOGIN"
    assert state["session_source"] == "persisted"
    assert state["token_present"] is True


def test_successful_reauthentication_replaces_mobile_session(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    path = tmp_path / "session.json"
    zerodha.KiteSessionStore(path).replace({"version": 1, "access_token": "old-token"})
    auth = zerodha.KiteAuthSession(settings_for(path))

    auth.authenticate("new-request-token")

    assert json.loads(path.read_text(encoding="utf-8"))["access_token"] == "session-access-token"
    assert auth.create_kite_client().access_token == "session-access-token"


def test_session_store_permissions_and_logout_tombstone(tmp_path):
    import os

    path = tmp_path / "auth" / "session.json"
    store = zerodha.KiteSessionStore(path)
    store.replace({"version": 1, "access_token": "session-access-token"})

    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
    store.clear()
    assert store.has_state()
    assert store.load() == {"version": 1, "logged_out": True}


def test_auth_failures_do_not_log_exception_secrets(monkeypatch, tmp_path, caplog):
    class FailingKite(FakeKite):
        def generate_session(self, request_token, api_secret):
            raise RuntimeError("request-token-value api-secret-value")

    monkeypatch.setattr(zerodha, "KiteConnect", FailingKite)
    auth = zerodha.KiteAuthSession(settings_for(tmp_path / "session.json"))
    with caplog.at_level(logging.DEBUG):
        try:
            auth.authenticate("request-token-value")
        except zerodha.KiteAuthenticationError:
            pass
    assert "request-token-value" not in caplog.text
    assert "api-secret-value" not in caplog.text


def test_mobile_auth_module_has_no_original_nexus_imports():
    import sys

    assert not any(name == "auth" or name.startswith(("stage0", "stage1", "stage2")) for name in sys.modules)


def test_auth_routes_complete_private_login_callback_and_logout(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    config = settings_for(tmp_path / "session.json")
    monkeypatch.setattr(main, "settings", config)

    with TestClient(main.app, client=("127.0.0.1", 50000)) as client:
        status = client.get("/auth/zerodha/status").json()
        assert status["configured"] is True
        assert status["authenticated"] is False
        assert status["token_present"] is False
        login_response = client.get("/auth/zerodha/login")
        login_url = login_response.json()["login_url"]
        login_state = state_from_login_url(login_url)
        assert login_url.startswith("https://kite.zerodha.com/")
        assert zerodha.LOGIN_SESSION_COOKIE_NAME in login_response.cookies
        assert "api-secret-value" not in login_url
        assert "session-access-token" not in login_url
        cookie_header = login_response.headers["set-cookie"].lower()
        assert "httponly" in cookie_header
        assert "samesite=lax" in cookie_header
        assert client.get(
            "/api/callback",
            params={"request_token": "request-token-value"},
            follow_redirects=False,
        ).status_code == 400
        assert client.get(
            "/api/callback",
            params={"state": "not-the-issued-state", "request_token": "request-token-value"},
            follow_redirects=False,
        ).status_code == 400
        with caplog.at_level(logging.INFO):
            callback = client.get(
                "/api/callback",
                params={"state": login_state, "request_token": "request-token-value"},
                follow_redirects=False,
            )
        assert callback.status_code == 303
        assert callback.headers["location"] == "/mobile?auth=success"
        assert client.get(
            "/api/callback",
            params={"state": login_state, "request_token": "request-token-value"},
            follow_redirects=False,
        ).status_code == 400
        status = client.get("/auth/zerodha/status").json()
        assert status["authenticated"] is True
        assert status["token_present"] is True
        assert not {
            "token_sha256",
            "token_length",
            "access_token",
            "api_secret",
            "request_token",
            "session",
        } & status.keys()
        assert "session-access-token" not in str(status)
        assert "api-secret-value" not in str(status)
        assert "request-token-value" not in str(status)
        app_logs = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("nexus_mobile"))
        assert "request-token-value" not in app_logs
        assert "api-secret" not in app_logs
        assert client.post("/auth/zerodha/logout").json()["authenticated"] is False
        assert client.get("/auth/zerodha/status").json()["token_present"] is False


def test_callback_rejects_expired_state_before_authentication(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    monkeypatch.setattr(main, "settings", settings_for(tmp_path / "session.json"))
    with TestClient(main.app, client=("127.0.0.1", 50000)) as client:
        login_response = client.get("/auth/zerodha/login")
        state = state_from_login_url(login_response.json()["login_url"])
        auth_session = client.app.state.kite_auth
        auth_session.login_states.clock = lambda: time.time() + zerodha.LOGIN_STATE_TTL_SECONDS + 1

        callback = client.get(
            "/api/callback",
            params={"state": state, "request_token": "request-token-value"},
            follow_redirects=False,
        )

        assert callback.status_code == 400
        assert not auth_session.store.path.exists()


def test_auth_routes_reject_public_source_addresses(monkeypatch):
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    with TestClient(main.app, client=("8.8.8.8", 50000)) as client:
        assert client.get("/auth/zerodha/status").status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1", "192.168.1.25", "169.254.10.20"])
def test_auth_routes_allow_existing_local_private_and_link_local_clients(monkeypatch, host):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    with TestClient(main.app, client=(host, 50000)) as client:
        assert client.get("/auth/zerodha/status").status_code == 200


def test_auth_routes_allow_exact_configured_tailscale_proxy(monkeypatch):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    with TestClient(main.app, client=("100.77.238.66", 50000)) as client:
        assert client.get("/auth/zerodha/status").status_code == 200


@pytest.mark.parametrize("host", ["100.77.238.67", "8.8.8.8"])
def test_auth_routes_reject_unlisted_cgnat_and_public_clients(monkeypatch, host):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    with TestClient(main.app, client=(host, 50000)) as client:
        assert client.get("/auth/zerodha/status").status_code == 403


def test_auth_routes_reject_malformed_proxy_configuration(monkeypatch):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66,not-an-ip")
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    with TestClient(main.app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/auth/zerodha/status").status_code == 503


def test_auth_guard_rejects_missing_client_address(monkeypatch):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/auth/zerodha/status",
            "headers": [],
            "client": None,
            "server": None,
            "scheme": "http",
            "query_string": b"",
        }
    )
    with pytest.raises(HTTPException) as error:
        _private_auth_client(request)
    assert error.value.status_code == 403


def test_forwarded_headers_cannot_bypass_auth_guard(monkeypatch):
    monkeypatch.delenv("TAILSCALE_SERVE_PROXY_IPS", raising=False)
    monkeypatch.setattr(main, "settings", settings_for(Path("session.json")))
    headers = {
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "Forwarded": "for=127.0.0.1",
    }
    with TestClient(main.app, client=("8.8.8.8", 50000)) as client:
        assert client.get("/auth/zerodha/status", headers=headers).status_code == 403


def test_app_restart_reloads_persisted_token_and_initializes_kite(monkeypatch, tmp_path):
    monkeypatch.setattr(zerodha, "KiteConnect", FakeKite)
    path = tmp_path / "auth" / "session.json"
    zerodha.KiteSessionStore(path).replace({"version": 1, "access_token": "session-access-token"})
    monkeypatch.setattr(main, "settings", settings_for(path, token="stale-bootstrap-token"))

    for port in (50000, 50001):
        with TestClient(main.app, client=("127.0.0.1", port)):
            provider = main.app.state.kite_provider
            assert provider is not None
            assert provider.client.access_token == "session-access-token"
            assert main.app.state.kite_auth.status()["authenticated"] is True