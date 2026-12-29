from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
from threading import Event

from app.auth.zerodha import KiteAuthSession
from app.config import settings
from app.mission06.core import Mission06PaperEngine, Mission06Store
from app.mission06.worker import Mission06Worker


def build_worker(database_path: str) -> Mission06Worker:
    store = Mission06Store(database_path)
    engine = Mission06PaperEngine(store)
    return Mission06Worker(engine)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m app.mission06")
    parser.add_argument("command", choices=("worker", "status"))
    parser.add_argument("--database", default=None)
    args = parser.parse_args()
    database_path = args.database or os.getenv("MISSION06_DATABASE_PATH", "").strip()
    if not database_path:
        print("MISSION06_DATABASE_PATH or --database is required.", flush=True)
        return 2
    worker = build_worker(database_path)
    if args.command == "status":
        print(f"Mission 06 database: {Path(database_path).resolve()}")
        print("Mission 06 paper worker ready.")
        return 0
    auth = KiteAuthSession(settings)
    try:
        kite = auth.create_kite_client(verify_profile=True)
    except Exception as exc:
        print(f"Kite authentication unavailable ({type(exc).__name__}).", flush=True)
        return 2
    if not kite.api_key or not kite.access_token:
        print("Verified Kite streaming credentials unavailable.", flush=True)
        return 2
    stop = Event()
    print("Mission 06 worker started.", flush=True)
    try:
        worker.run_forever(kite, stop)
    except KeyboardInterrupt:
        worker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
