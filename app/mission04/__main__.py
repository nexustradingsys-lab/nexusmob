from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
import signal
import sys
from threading import Event
from uuid import uuid4

from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.config import settings
from app.mission04.calendar import TradingCalendar
from app.mission04.database import Mission04Database
from app.mission04.kite_market_data import KiteReadOnlyMarketDataAdapter
from app.mission04.futures_metadata_diagnostic import (
    build_futures_metadata_report,
)
from app.mission04.market_data_diagnostic import market_data_check_not_requested
from app.mission04.market_data import (
    MarketDataMalformedError,
    MarketDataUnavailableError,
)
from app.mission04.reminder import ConsoleReminderDelivery, Mission04Reminder
from app.mission04.repository import LeaseUnavailableError, Mission04Repository
from app.mission04.runtime_configuration import (
    Mission04ConfigurationError,
    load_runtime_configuration,
)
from app.mission04.telegram import build_reminder_delivery
from app.mission04.worker import Mission04Worker, WorkerRunError


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m app.mission04")
    parser.add_argument(
        "command",
        choices=(
            "status",
            "reminder",
            "market-data-check",
            "futures-metadata-check",
            "worker",
        ),
        help=(
            "Mission 04 status, reminder, diagnostics, or paper-worker command."
        ),
    )
    parser.add_argument("--database", default=None)
    parser.add_argument("--calendar", default=None)
    parser.add_argument("--date", default=None)
    parser.add_argument("--owner", default=None)
    parser.add_argument(
        "--live",
        action="store_true",
        help="Request live validation (disabled in this phase; no client is created).",
    )
    parser.add_argument(
        "--confirm-read-only-kite-request",
        action="store_true",
        help="Acknowledge that futures-metadata-check makes a read-only Kite request.",
    )
    args = parser.parse_args()

    if args.command == "futures-metadata-check":
        if not args.confirm_read_only_kite_request:
            print(
                json.dumps(
                    {
                        "error": "Explicit read-only Kite request acknowledgement required.",
                        "network_calls_made": False,
                        "status": "ACKNOWLEDGEMENT_REQUIRED",
                    },
                    sort_keys=True,
                )
            )
            return 2
        if args.live:
            print(
                json.dumps(
                    {
                        "error": "--live is not supported by this diagnostic.",
                        "network_calls_made": False,
                        "status": "REJECTED",
                    },
                    sort_keys=True,
                )
            )
            return 2
        return _run_futures_metadata_check()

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

    if args.command == "worker":
        if args.live:
            print(
                "The worker command has no live-broker mode; --live is not accepted.",
                file=sys.stderr,
            )
            return 2
        return _run_worker(args)

    if not args.database:
        print("Mission 04 database path was not supplied.")
        return 2

    database = Mission04Database(args.database)
    repository = Mission04Repository(database)
    if args.command == "status":
        print(f"Mission 04 database schema: {database.schema_version()}")
        print(f"Mission 04 database: {database.path}")
        print("Paper-worker execution requires the explicit worker command.")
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
        args.owner or "mission04-reminder",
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


def _run_futures_metadata_check() -> int:
    if not settings.kite_credentials_configured:
        print(
            json.dumps(
                {
                    "requirement": (
                        "Kite API key and API secret must be available through "
                        "the approved local secret loader."
                    ),
                    "network_calls_made": False,
                    "status": "AUTHENTICATION_CONFIGURATION_REQUIRED",
                },
                sort_keys=True,
            )
        )
        return 3

    auth_session = KiteAuthSession(settings)
    if not auth_session.get_access_token():
        print(
            json.dumps(
                {
                    "requirement": (
                        "An authenticated Kite session must be available in the "
                        "approved persisted session or bootstrap configuration."
                    ),
                    "network_calls_made": False,
                    "status": "AUTHENTICATION_CONFIGURATION_REQUIRED",
                },
                sort_keys=True,
            )
        )
        return 3

    reference_at = datetime.now(timezone.utc)
    adapter = KiteReadOnlyMarketDataAdapter.for_instrument_master_diagnostic(
        auth_session,
        clock=lambda: datetime.now(timezone.utc),
    )
    authentication = adapter.verify(reference_at)
    if not authentication.authenticated:
        print(
            json.dumps(
                {
                    "network_calls_made": True,
                    "status": "AUTHENTICATION_UNAVAILABLE",
                },
                sort_keys=True,
            )
        )
        return 3

    try:
        snapshot = adapter.fetch_raw_instrument_master_for_diagnostic(reference_at)
    except KiteAuthenticationError:
        print(
            json.dumps(
                {
                    "error_category": "authentication",
                    "network_calls_made": True,
                    "status": "FAILED",
                },
                sort_keys=True,
            )
        )
        return 3
    except (MarketDataMalformedError, MarketDataUnavailableError):
        print(
            json.dumps(
                {
                    "error_category": "market_data",
                    "network_calls_made": True,
                    "status": "FAILED",
                },
                sort_keys=True,
            )
        )
        return 1

    print(
        json.dumps(
            build_futures_metadata_report(snapshot),
            sort_keys=True,
            indent=2,
        )
    )
    return 0


def _run_worker(args: argparse.Namespace) -> int:
    try:
        worker = _build_worker(args)
    except Mission04ConfigurationError as exc:
        print(f"Mission 04 worker configuration error: {exc}", file=sys.stderr)
        return 2

    stop_event = Event()
    handled_signals = (signal.SIGINT, signal.SIGTERM)
    previous_handlers = {
        signum: signal.getsignal(signum)
        for signum in handled_signals
    }

    def request_stop(_signum, _frame) -> None:
        stop_event.set()

    try:
        for signum in handled_signals:
            signal.signal(signum, request_stop)
        worker.run_forever(
            stop_requested=stop_event.is_set,
            wait=stop_event.wait,
        )
    except LeaseUnavailableError as exc:
        print(
            f"Mission 04 worker could not acquire its durable lease: {exc}",
            file=sys.stderr,
        )
        return 3
    except WorkerRunError as exc:
        print(
            "Mission 04 worker stopped after repeated failures "
            f"(category={exc.error_category}, retries={exc.retries}).",
            file=sys.stderr,
        )
        return 1
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


def _build_worker(args: argparse.Namespace) -> Mission04Worker:
    database_value = args.database or os.getenv("MISSION04_DATABASE_PATH", "").strip()
    if not database_value:
        raise Mission04ConfigurationError(
            "MISSION04_DATABASE_PATH or --database must be configured for the worker."
        )
    owner_id = args.owner.strip() if args.owner else f"mission04-worker-{uuid4().hex}"
    if not owner_id:
        raise Mission04ConfigurationError("Worker owner must be non-empty.")

    runtime = load_runtime_configuration(settings)
    database = Mission04Database(database_value)
    repository = Mission04Repository(database)
    auth_session = KiteAuthSession(settings)
    adapter = KiteReadOnlyMarketDataAdapter(
        auth_session,
        clock=lambda: datetime.now(timezone.utc),
        policy=runtime.policy,
    )
    return Mission04Worker(
        repository,
        clock=lambda: datetime.now(timezone.utc),
        calendar=runtime.calendar,
        authentication=adapter,
        spot_provider=adapter,
        futures_provider=adapter,
        instrument_master=adapter,
        execution_policy=runtime.policy.execution,
        master_freshness=runtime.freshness_policy,
        owner_id=owner_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
