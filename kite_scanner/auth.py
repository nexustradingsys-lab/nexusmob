import json
import os
import tempfile
import webbrowser
from pathlib import Path
from typing import Any

from kiteconnect import KiteConnect

from .config import SESSION_FILE


class AuthenticationError(RuntimeError):
    pass


class KiteSessionStore:
    def __init__(self, path: Path = SESSION_FILE):
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def save(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".kite-session-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)


def configured_credentials() -> tuple[str, str]:
    api_key = os.getenv("KITE_API_KEY", "").strip()
    api_secret = os.getenv("KITE_API_SECRET", "").strip()
    if not api_key or not api_secret:
        raise AuthenticationError(
            "Configure KITE_API_KEY and KITE_API_SECRET in the kite-scanner .env file."
        )
    return api_key, api_secret


def login() -> dict[str, Any]:
    api_key, api_secret = configured_credentials()
    kite = KiteConnect(api_key=api_key)
    login_url = kite.login_url()
    print("Open this Zerodha login URL:")
    print(login_url)
    try:
        webbrowser.open(login_url)
    except Exception:
        pass

    request_token = input(
        "\nPaste the request_token from the redirected browser URL: "
    ).strip()
    if not request_token:
        raise AuthenticationError("A request_token is required.")

    try:
        data = kite.generate_session(request_token, api_secret=api_secret)
    except Exception as exc:
        raise AuthenticationError(
            "Kite token exchange failed. Start a fresh login and try again."
        ) from exc

    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AuthenticationError("Kite did not return an access token.")

    kite.set_access_token(access_token)
    try:
        profile = kite.profile()
    except Exception as exc:
        raise AuthenticationError(
            "The new Kite session could not be validated."
        ) from exc

    KiteSessionStore().save(
        {
            "version": 1,
            "access_token": access_token,
            "user_id": data.get("user_id"),
        }
    )
    return profile


def create_verified_client() -> tuple[KiteConnect, dict[str, Any]]:
    api_key, _ = configured_credentials()
    session = KiteSessionStore().load()
    access_token = session.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AuthenticationError(
            "No Kite session found. Run 'python app.py login' first."
        )
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    try:
        profile = kite.profile()
    except Exception as exc:
        raise AuthenticationError(
            "The Kite access token is invalid or expired. Run 'python app.py login'."
        ) from exc
    return kite, profile
