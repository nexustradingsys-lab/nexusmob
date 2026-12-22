from __future__ import annotations

from argparse import Namespace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from app.mission04.calendar import TradingCalendar
from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.paper_execution import PaperExecutionPolicy
from app.mission04.runtime_configuration import Mission04ConfigurationError


def _execution_policy() -> PaperExecutionPolicy:
    return PaperExecutionPolicy(
        quote_max_age=timedelta(seconds=30),
        instrument_master_max_age=timedelta(hours=1),
        quote_clock_skew=timedelta(seconds=1),
    )


def test_worker_builder_starts_only_durable_lease_without_market_or_reminder_calls(
    monkeypatch, tmp_path: Path
):
    from app.mission04 import __main__ as mission_main

    calendar = TradingCalendar(None)
    policy = _execution_policy()
    runtime = SimpleNamespace(
        calendar=calendar,
        previous_calendar=None,
        policy=SimpleNamespace(execution=policy),
        freshness_policy=MasterFreshnessPolicy(max_age=timedelta(hours=1)),
        contract_metadata_path=tmp_path / "contracts.json",
    )
    adapter_instances = []
    auth_instances = []

    class FakeAuthSession:
        def __init__(self, _settings):
            auth_instances.append(self)

    class FakeReadOnlyAdapter:
        def __init__(self, auth_session, *, clock, policy, contract_metadata_path, quote_limiter):
            self.auth_session = auth_session
            self.clock = clock
            self.policy = policy
            self.contract_metadata_path = contract_metadata_path
            self.verify_calls = 0
            adapter_instances.append(self)

    monkeypatch.setattr(
        mission_main,
        "load_runtime_configuration",
        lambda _settings: runtime,
    )
    monkeypatch.setattr(mission_main, "KiteAuthSession", FakeAuthSession)
    monkeypatch.setattr(
        mission_main,
        "KiteReadOnlyMarketDataAdapter",
        FakeReadOnlyAdapter,
    )
    database_path = tmp_path / "mission04.sqlite3"
    worker = mission_main._build_worker(
        Namespace(database=str(database_path), owner=None)
    )

    worker.start()
    worker.stop()

    assert database_path.is_file()
    assert len(auth_instances) == 1
    assert len(adapter_instances) == 1
    assert worker.authentication is adapter_instances[0]
    assert worker.spot_provider is adapter_instances[0]
    assert worker.futures_provider is adapter_instances[0]
    assert worker.instrument_metadata is adapter_instances[0]
    assert worker.reminder is None
    assert adapter_instances[0].verify_calls == 0


def test_worker_builder_requires_explicit_database_path(monkeypatch):
    from app.mission04 import __main__ as mission_main

    monkeypatch.delenv("MISSION04_DATABASE_PATH", raising=False)

    with pytest.raises(Mission04ConfigurationError, match="MISSION04_DATABASE_PATH"):
        mission_main._build_worker(Namespace(database=None, owner=None))


def test_worker_builder_rejects_missing_runtime_calendar_before_database_creation(
    monkeypatch, tmp_path
):
    from app.mission04 import __main__ as mission_main

    database_path = tmp_path / "must-not-be-created.sqlite3"
    monkeypatch.setattr(
        mission_main,
        "settings",
        SimpleNamespace(request_timeout_seconds=10),
    )
    monkeypatch.delenv("MISSION04_CALENDAR_PATH", raising=False)
    monkeypatch.setenv("MISSION04_DATABASE_PATH", str(database_path))

    with pytest.raises(Mission04ConfigurationError, match="MISSION04_CALENDAR_PATH"):
        mission_main._build_worker(Namespace(database=None, owner=None))

    assert not database_path.exists()


def test_worker_cli_invalid_configuration_exits_without_starting_worker(
    monkeypatch, capsys
):
    from app.mission04 import __main__ as mission_main

    monkeypatch.setattr(sys, "argv", ["mission04", "worker"])
    monkeypatch.delenv("MISSION04_DATABASE_PATH", raising=False)

    assert mission_main.main() == 2
    assert "MISSION04_DATABASE_PATH" in capsys.readouterr().err
