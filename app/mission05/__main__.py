from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
import signal
import sys
from threading import Event
from uuid import uuid4

from app.auth.zerodha import KiteAuthSession, KiteAuthenticationError
from app.config import settings
from app.mission04.__main__ import _shared_quote_limiter
from app.mission04.repository import LeaseUnavailableError
from app.mission04.runtime_configuration import Mission04ConfigurationError, load_runtime_configuration
from app.mission04.worker import WorkerRunError
from app.mission05.database import Mission05Database, Mission05DatabaseError
from app.mission05.repository import Mission05Repository
from app.mission05.option_market_data import KiteOptionMarketData
from app.mission05.options_worker import Mission05OptionsWorker
from app.mission05.spot_market_data import KiteSpotOnlyMarketData


def build_worker(database_path: str, owner: str) -> Mission05OptionsWorker:
    if not database_path or not owner:
        raise Mission04ConfigurationError("Mission 05 database and worker owner are required.")
    runtime = load_runtime_configuration(settings, require_contract_metadata=False)
    repository = Mission05Repository(Mission05Database(database_path))
    auth_session = KiteAuthSession(settings)
    clock = lambda: datetime.now(timezone.utc)
    limiter = _shared_quote_limiter()
    adapter = KiteSpotOnlyMarketData(
        auth_session, clock=clock, policy=runtime.policy,
        contract_metadata_path=runtime.contract_metadata_path,
        quote_limiter=limiter,
    )
    options = KiteOptionMarketData(
        auth_session, clock=clock, quote_max_age=runtime.policy.execution.quote_max_age,
        clock_skew=runtime.policy.execution.quote_clock_skew, quote_limiter=limiter,
    )

    def credentials() -> tuple[str, str]:
        client = auth_session.create_kite_client(verify_profile=False)
        if not client.api_key or not client.access_token:
            raise KiteAuthenticationError("Verified streaming credentials are unavailable.")
        return client.api_key, client.access_token

    return Mission05OptionsWorker(
        repository, clock=clock, calendar=runtime.calendar,
        previous_calendar=runtime.previous_calendar, authentication=adapter,
        spot_provider=adapter, futures_provider=adapter, instrument_metadata=adapter,
        execution_policy=runtime.policy.execution, master_freshness=runtime.freshness_policy,
        owner_id=owner, credentials=credentials, option_provider=options,
    )


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m app.mission05")
    parser.add_argument("command", choices=("worker", "status"))
    parser.add_argument("--database", default=None)
    parser.add_argument("--owner", default=None)
    args = parser.parse_args()
    database_path = args.database or os.getenv("MISSION05_DATABASE_PATH", "").strip()
    if not database_path:
        print("MISSION05_DATABASE_PATH or --database must be configured.", file=sys.stderr)
        return 2
    try:
        if args.command == "status":
            database = Mission05Database(database_path)
            print(f"Mission 05 database schema: {database.schema_version()}")
            print(f"Mission 05 database: {database.path}")
            return 0
        worker = build_worker(database_path, args.owner or f"mission05-worker-{uuid4().hex}")
    except (Mission04ConfigurationError, Mission05DatabaseError, OSError, ValueError) as exc:
        print(f"Mission 05 worker configuration error ({type(exc).__name__}).", file=sys.stderr)
        return 2
    stop_event = Event()
    previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}

    def request_stop(_number, _frame) -> None:
        stop_event.set()

    try:
        for number in previous:
            signal.signal(number, request_stop)
        worker.run_forever(stop_requested=stop_event.is_set, wait=stop_event.wait)
    except LeaseUnavailableError:
        print("Mission 05 worker lease is already held.", file=sys.stderr)
        return 3
    except WorkerRunError as exc:
        print(
            f"Mission 05 worker failed (category={exc.error_category}, retries={exc.retries}).",
            file=sys.stderr,
        )
        return 1
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
