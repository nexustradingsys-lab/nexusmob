from dataclasses import dataclass, field
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _read_secret(env_name: str | None, secret_name: str) -> str:
    env_val = os.getenv(env_name, "").strip() if env_name else ""
    if env_val:
        return env_val
    configured_secrets_dir = os.getenv("SECRETS_DIR")
    secrets_dir = Path(configured_secrets_dir or "/run/secrets")
    secret_path = secrets_dir / secret_name
    if secret_path.is_file():
        try:
            return secret_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    if os.name == "nt" and env_name in {"KITE_API_KEY", "KITE_API_SECRET"}:
        local_secrets_dir = (
            Path(configured_secrets_dir)
            if configured_secrets_dir
            else Path(__file__).resolve().parents[1] / "secrets"
        )
        local_secret_path = local_secrets_dir / f"{secret_name}.txt"
        if local_secret_path.is_file():
            try:
                return local_secret_path.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
    return ""


def _read_secret_file(secret_name: str) -> str:
    return _read_secret(None, secret_name)


@dataclass(frozen=True)
class Settings:
    kite_api_key: str
    kite_api_secret: str
    kite_access_token: str
    archive_path: Path
    log_level: str
    host: str
    port: int
    request_timeout_seconds: int
    nse_retries: int
    auth_session_path: Path = Path("data/auth/zerodha_session.json")
    analysis_runs_path: Path = Path("data/analysis/runs")
    openai_api_key: str = field(default="", repr=False)
    openai_model: str = "gpt-4.1-mini"
    openai_timeout_seconds: int = 60
    mission04_diagnostic_operator_token: str = field(default="", repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            kite_api_key=_read_secret("KITE_API_KEY", "kite_api_key"),
            kite_api_secret=_read_secret("KITE_API_SECRET", "kite_api_secret"),
            kite_access_token=os.getenv("KITE_ACCESS_TOKEN", "").strip(),
            archive_path=Path(os.getenv("STAGE1_ARCHIVE_PATH", "data/stage1/runs")).resolve(),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            host=os.getenv("HOST", "0.0.0.0"),
            port=int(os.getenv("PORT", "8000")),
            request_timeout_seconds=int(os.getenv("REQUEST_TIMEOUT_SECONDS", "10")),
            nse_retries=int(os.getenv("NSE_RETRIES", "2")),
            auth_session_path=Path(
                os.getenv("MOBILE_AUTH_SESSION_PATH", "data/auth/zerodha_session.json")
            ).resolve(),
            analysis_runs_path=Path(
                os.getenv("ANALYSIS_RUNS_PATH", "data/analysis/runs")
            ).resolve(),
            openai_api_key=_read_secret_file("openai_api_key"),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip(),
            openai_timeout_seconds=int(os.getenv("OPENAI_TIMEOUT_SECONDS", "60")),
            mission04_diagnostic_operator_token=_read_secret(
                "MISSION04_DIAGNOSTIC_OPERATOR_TOKEN",
                "mission04_diagnostic_operator_token",
            ),
            telegram_bot_token=_read_secret(
                "TELEGRAM_BOT_TOKEN",
                "telegram_bot_token",
            ),
            telegram_chat_id=_read_secret(
                "TELEGRAM_CHAT_ID",
                "telegram_chat_id",
            ),
        )

    @property
    def kite_configured(self) -> bool:
        return bool(self.kite_api_key and self.kite_api_secret and self.kite_access_token)

    @property
    def kite_credentials_configured(self) -> bool:
        return bool(self.kite_api_key and self.kite_api_secret)

    @property
    def openai_api_key_configured(self) -> bool:
        return bool(self.openai_api_key)


settings = Settings.from_env()
