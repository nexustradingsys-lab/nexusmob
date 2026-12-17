from __future__ import annotations

from datetime import date

import pytest
import requests

from app.mission04.reminder import (
    Mission04Reminder,
    ReminderContent,
    ReminderDeliveryError,
)
from app.mission04.telegram import (
    TelegramReminderDelivery,
    build_reminder_delivery,
)
from app.mission04.reminder import ConsoleReminderDelivery


class _Response:
    def __init__(self, status_code=200, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _Session:
    def __init__(self, *, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def post(self, url, *, json, timeout):
        self.calls.append((url, json, timeout))
        if self.error is not None:
            raise self.error
        return self.response


def test_telegram_send_message_payload_and_ok_validation():
    session = _Session(response=_Response(payload={"ok": True}))
    delivery = TelegramReminderDelivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
        session=session,
    )
    delivery.emit(
        ReminderContent(
            date(2027, 1, 25),
            __import__("app.mission04.calendar", fromlist=["CalendarStatus"]).CalendarStatus.OPEN,
            "Mission 04 power-up reminder",
        )
    )

    url, payload, timeout = session.calls[0]
    assert url.endswith("/botsynthetic-bot-token/sendMessage")
    assert url.startswith("https://api.telegram.org/bot")
    assert payload == {
        "chat_id": "synthetic-chat-id",
        "text": "Mission 04 power-up reminder",
    }
    assert timeout == 10.0


def test_telegram_missing_credentials_fail_closed_without_request():
    session = _Session(response=_Response(payload={"ok": True}))
    delivery = TelegramReminderDelivery(bot_token="", chat_id="", session=session)
    with pytest.raises(ReminderDeliveryError, match="not configured"):
        delivery.emit(ReminderContent(date(2027, 1, 25), None, "reminder"))
    assert session.calls == []


def test_telegram_network_timeout_is_safe():
    session = _Session(error=requests.Timeout())
    delivery = TelegramReminderDelivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
        session=session,
    )
    with pytest.raises(ReminderDeliveryError, match="timed out"):
        delivery.emit(ReminderContent(date(2027, 1, 25), None, "reminder"))


def test_telegram_api_error_response_is_safe():
    session = _Session(response=_Response(status_code=429, payload={"ok": False}))
    delivery = TelegramReminderDelivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
        session=session,
    )
    with pytest.raises(ReminderDeliveryError, match="HTTP error"):
        delivery.emit(ReminderContent(date(2027, 1, 25), None, "reminder"))


def test_telegram_ok_false_response_is_safe():
    session = _Session(response=_Response(payload={"ok": False}))
    delivery = TelegramReminderDelivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
        session=session,
    )
    with pytest.raises(ReminderDeliveryError, match="rejected"):
        delivery.emit(ReminderContent(date(2027, 1, 25), None, "reminder"))


def test_telegram_invalid_json_is_safe():
    session = _Session(
        response=_Response(json_error=ValueError("synthetic-secret-must-not-leak"))
    )
    delivery = TelegramReminderDelivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
        session=session,
    )
    with pytest.raises(ReminderDeliveryError, match="invalid JSON"):
        delivery.emit(ReminderContent(date(2027, 1, 25), None, "reminder"))


def test_delivery_selection_uses_telegram_when_both_credentials_exist():
    delivery = build_reminder_delivery(
        bot_token="synthetic-bot-token",
        chat_id="synthetic-chat-id",
    )
    assert isinstance(delivery, TelegramReminderDelivery)


@pytest.mark.parametrize(
    ("bot_token", "chat_id"),
    [
        ("", "synthetic-chat-id"),
        ("synthetic-bot-token", ""),
        ("", ""),
    ],
)
def test_delivery_selection_falls_back_to_console(bot_token, chat_id):
    delivery = build_reminder_delivery(
        bot_token=bot_token,
        chat_id=chat_id,
    )
    assert isinstance(delivery, ConsoleReminderDelivery)
