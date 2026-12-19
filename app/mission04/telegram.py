from __future__ import annotations

from dataclasses import dataclass
import os

import requests

from app.mission04.reminder import (
    OperatorAlertContent,
    ReminderContent,
    ReminderDeliveryError,
)


@dataclass(frozen=True)
class TelegramDeliveryConfig:
    bot_token: str
    chat_id: str
    timeout_seconds: float = 10.0


class TelegramReminderDelivery:
    def __init__(
        self,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        timeout_seconds: float = 10.0,
        session: requests.Session | None = None,
    ) -> None:
        self.config = TelegramDeliveryConfig(
            bot_token=(bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip(),
            chat_id=(chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip(),
            timeout_seconds=timeout_seconds,
        )
        self.session = session or requests.Session()

    def emit(self, content: ReminderContent | OperatorAlertContent) -> None:
        if not self.config.bot_token or not self.config.chat_id:
            raise ReminderDeliveryError("Telegram delivery is not configured.")
        if self.config.timeout_seconds <= 0:
            raise ReminderDeliveryError("Telegram timeout is invalid.")

        url = f"https://api.telegram.org/bot{self.config.bot_token}/sendMessage"
        payload = {"chat_id": self.config.chat_id, "text": content.message}
        try:
            response = self.session.post(
                url,
                json=payload,
                timeout=self.config.timeout_seconds,
            )
        except requests.Timeout:
            raise ReminderDeliveryError("Telegram delivery timed out.") from None
        except requests.RequestException:
            raise ReminderDeliveryError("Telegram delivery failed.") from None

        if not 200 <= response.status_code < 300:
            raise ReminderDeliveryError("Telegram delivery returned an HTTP error.") from None
        try:
            body = response.json()
        except (AttributeError, ValueError):
            raise ReminderDeliveryError("Telegram delivery returned invalid JSON.") from None
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise ReminderDeliveryError("Telegram delivery was rejected.") from None


def build_reminder_delivery(
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    session: requests.Session | None = None,
):
    from app.mission04.reminder import ConsoleReminderDelivery

    token = (
        bot_token
        if bot_token is not None
        else os.getenv("TELEGRAM_BOT_TOKEN", "")
    ).strip()
    recipient = (
        chat_id
        if chat_id is not None
        else os.getenv("TELEGRAM_CHAT_ID", "")
    ).strip()
    if token and recipient:
        return TelegramReminderDelivery(
            bot_token=token,
            chat_id=recipient,
            session=session,
        )
    return ConsoleReminderDelivery()
