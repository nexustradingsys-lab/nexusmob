from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os

from app.mission04.database import Mission04Database
from app.mission04.repository import Mission04Repository
from app.mission04.calendar import TradingCalendar
from app.mission04.reminder import ConsoleReminderDelivery, Mission04Reminder
from app.mission04.market_data_diagnostic import market_data_check_not_requested
from app.mission04.telegram import build_reminder_delivery


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m app.mission04")
    parser.add_argument(
        "command",
        choices=("status", "reminder", "market-data-check"),
        help="Mission 04 read-only status, reminder, or market-data diagnostic command.",
    )
    parser.add_argument("--database", default=None)
    parser.add_argument("--calendar", default=None)
    parser.add_argument("--date", default=None)
    parser.add_argument("--owner", default="mission04-reminder")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Request live validation (disabled in this phase; no client is created).",
    )
    args = parser.parse_args()

    if args.command == "market-data-check":
        if args.live:
            print(
                json.dumps(
                    {
                        "status": "LIVE_MODE_DISABLED_FOR_PHASE_9",
                        "live_validation_requested": True,
                        "live_validation_performed": False,
                        "network_calls_made": False,
                    },
                    sort_keys=True,
                )
            )
            return 2
        print(json.dumps(asdict(market_data_check_not_requested()), sort_keys=True))
        return 0

    if not args.database:
        print("Mission 04 database path was not supplied.")
        return 2

    database = Mission04Database(args.database)
    repository = Mission04Repository(database)
    if args.command == "status":
        print(f"Mission 04 database schema: {database.schema_version()}")
        print(f"Mission 04 database: {database.path}")
        print("Worker execution is available through Mission04Worker and synthetic providers.")
        print("Status mutations are not exposed through this entry point.")
        return 0

    if not args.calendar:
        print("Mission 04 reminder requires --calendar.")
        return 2
    if not args.date:
        print("Mission 04 reminder requires --date YYYY-MM-DD.")
        return 2
    trading_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    calendar = TradingCalendar.from_file(
        args.calendar,
        max_age=timedelta(days=7),
    )
    checked_at = datetime.now(timezone.utc)
    lease = repository.acquire_worker_lease(
        args.owner,
        lease_duration=timedelta(minutes=5),
    )
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    delivery = build_reminder_delivery(
        bot_token=bot_token,
        chat_id=chat_id,
    )
    reminder = Mission04Reminder(repository, calendar, delivery)
    reminder.emit_once(
        trading_date,
        checked_at=checked_at,
        lease=lease,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
