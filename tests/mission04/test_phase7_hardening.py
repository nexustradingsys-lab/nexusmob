from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from app.mission04.candle_engine import NormalizedSpotCandle
from app.mission04.database import (
    CURRENT_SCHEMA_VERSION,
    Mission04Database,
    _MIGRATION_1,
)
from app.mission04.instrument_registry import SpotInstrument
from app.mission04.models import (
    PersistenceErrorClass,
    PersistenceEntityType,
)
from app.mission04.paper_execution import (
    FuturesQuote,
    FuturesQuoteMalformedError,
    require_fresh_futures_quote,
)
from app.mission04.repository import PersistenceAttemptError
from app.mission04.trade_monitor import (
    StopLossStatus,
    evaluate_regular_spot_stop_loss,
)
from tests.mission04.conftest import (
    BASE,
    make_contract,
    make_trade,
)


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")


def spot_instrument() -> SpotInstrument:
    return SpotInstrument(
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        tradingsymbol="NIFTY 50",
        instrument_token=256265,
        underlying_identity="NIFTY 50",
    )


def candle(
    open_at: datetime,
    *,
    open: float,
    high: float,
    low: float,
    close: float,
    fingerprint: str | None = None,
) -> NormalizedSpotCandle:
    return NormalizedSpotCandle(
        instrument_token=256265,
        tradingsymbol="NIFTY 50",
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        underlying_identity="NIFTY 50",
        interval="15minute",
        candle_open_at=open_at.astimezone(UTC),
        candle_close_at=(open_at + timedelta(minutes=15)).astimezone(UTC),
        open=open,
        high=high,
        low=low,
        close=close,
        volume=None,
        source_timestamp=open_at.astimezone(UTC),
        received_at=(open_at + timedelta(minutes=15)).astimezone(UTC),
        data_source="synthetic",
        payload_fingerprint=fingerprint or f"fp:{open_at.isoformat()}:{open}:{close}",
    )


def make_trade_for_entry(entry_at: datetime, **overrides):
    return make_trade(
        entry_at=entry_at,
        trading_date=entry_at.astimezone(IST).date(),
        **overrides,
    )


def test_stop_loss_entry_at_seconds_excludes_opening_at_exact_grid_minute():
    entry = datetime(2026, 12, 16, 9, 45, 2, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(entry)
    grid_candle = candle(
        datetime(2026, 12, 16, 9, 45, tzinfo=IST),
        open=100,
        high=101,
        low=99,
        close=99,
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (grid_candle,),
        spot_instrument=spot_instrument(),
        reference_at=datetime(2026, 12, 16, 10, 0, tzinfo=IST),
    )
    assert result.status is StopLossStatus.NO_STOP
    assert result.candles == ()


def test_stop_loss_entry_exactly_at_open_includes_candle():
    entry = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(entry)
    first = candle(
        entry,
        open=100,
        high=101,
        low=98,
        close=99,
    )
    second = candle(
        entry + timedelta(minutes=15),
        open=99,
        high=100,
        low=97,
        close=98,
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (first, second),
        spot_instrument=spot_instrument(),
        reference_at=entry + timedelta(minutes=30),
    )
    assert result.status is StopLossStatus.CONFIRMED
    assert result.confirmed_at == second.candle_close_at


@pytest.mark.parametrize(
    ("direction", "first", "second"),
    [
        ("LONG", (100.0, 99.0), (99.0, 98.0)),
        ("SHORT", (99.0, 100.0), (98.0, 99.0)),
    ],
)
def test_long_and_short_two_candle_confirmation(direction, first, second):
    from app.mission04.models import Direction

    entry = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(
        entry,
        direction=Direction(direction),
    )
    candles = (
        candle(entry, open=first[0], high=max(first) + 1, low=min(first) - 1, close=first[1]),
        candle(
            entry + timedelta(minutes=15),
            open=second[0],
            high=max(second) + 1,
            low=min(second) - 1,
            close=second[1],
        ),
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        candles,
        spot_instrument=spot_instrument(),
        reference_at=entry + timedelta(minutes=30),
    )
    assert result.status is StopLossStatus.CONFIRMED


def test_doji_and_missing_interval_break_streak():
    entry = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(entry)
    red = candle(entry, open=100, high=101, low=99, close=99)
    doji = candle(
        entry + timedelta(minutes=15),
        open=100,
        high=101,
        low=99,
        close=100,
    )
    red_after_doji = candle(
        entry + timedelta(minutes=30),
        open=100,
        high=101,
        low=98,
        close=99,
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (red, doji, red_after_doji),
        spot_instrument=spot_instrument(),
        reference_at=entry + timedelta(minutes=45),
    )
    assert result.status is StopLossStatus.NO_STOP

    missing = candle(
        entry + timedelta(minutes=30),
        open=100,
        high=101,
        low=98,
        close=99,
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (red, missing),
        spot_instrument=spot_instrument(),
        reference_at=entry + timedelta(minutes=45),
    )
    assert result.status is StopLossStatus.NO_STOP


@pytest.mark.parametrize(
    ("duplicates", "reason"),
    [
        (("same", "same"), "DUPLICATE_CANDLE"),
        (("same", "different"), "CONFLICTING_CANDLE"),
    ],
)
def test_duplicate_and_conflicting_candles_are_invalid(duplicates, reason):
    entry = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(entry)
    first = candle(
        entry,
        open=100,
        high=101,
        low=99,
        close=99,
        fingerprint=duplicates[0],
    )
    second = candle(
        entry,
        open=100,
        high=101,
        low=99,
        close=99,
        fingerprint=duplicates[1],
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (first, second),
        spot_instrument=spot_instrument(),
        reference_at=entry + timedelta(minutes=30),
    )
    assert result.status is StopLossStatus.INVALID_DATA
    assert result.reason == reason


def test_incomplete_second_candle_is_not_confirmed():
    entry = datetime(2026, 12, 16, 10, 0, tzinfo=IST).astimezone(UTC)
    trade = make_trade_for_entry(entry)
    first = candle(entry, open=100, high=101, low=99, close=99)
    second = candle(
        entry + timedelta(minutes=15),
        open=99,
        high=100,
        low=97,
        close=98,
    )
    result = evaluate_regular_spot_stop_loss(
        trade,
        (first, second),
        spot_instrument=spot_instrument(),
        reference_at=second.candle_open_at,
    )
    assert result.status is StopLossStatus.NO_STOP


def test_database_unavailable_persistence_returns_non_durable_diagnostic(repo):
    evaluation = pytest.importorskip(
        "tests.mission04.conftest"
    ).make_evaluation()
    original_connect = repo.database.connection

    @pytest.fixture
    def unused():  # pragma: no cover
        yield

    def unavailable(*, read_only=False):
        raise sqlite3.OperationalError("database unavailable")

    repo.database.connection = unavailable
    try:
        with pytest.raises(PersistenceAttemptError) as caught:
            repo.persist_evaluation(evaluation)
        diagnostic = caught.value.diagnostic
        assert diagnostic.durable_audit_recorded is False
        assert diagnostic.error_classification is PersistenceErrorClass.DATABASE_ERROR
        assert diagnostic.database_error_type == "OperationalError"
    finally:
        repo.database.connection = original_connect


def test_quote_rejects_naive_future_and_invalid_prices():
    contract = make_contract()
    model_instrument = contract
    base_quote = FuturesQuote(
        instrument=model_instrument,
        last_price=Decimal("25000"),
        tick_size=Decimal("0.05"),
        source_timestamp=BASE,
        received_at=BASE,
        source="synthetic",
    )
    with pytest.raises(FuturesQuoteMalformedError):
        require_fresh_futures_quote(
            base_quote,
            expected_instrument=model_instrument,
            reference_at=BASE.replace(tzinfo=None),
            max_age=timedelta(seconds=30),
            clock_skew=timedelta(seconds=1),
        )


def test_schema_v1_fixture_migrates_preserving_records(tmp_path):
    path = tmp_path / "schema-v1.sqlite3"
    connection = sqlite3.connect(path)
    for statement in _MIGRATION_1.split(";"):
        if statement.strip():
            connection.execute(statement)
    connection.execute(
        "CREATE TABLE schema_version("
        "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL "
        "CHECK (substr(applied_at, -1) = 'Z'))"
    )
    connection.execute(
        "INSERT INTO schema_version(version, applied_at) "
        "VALUES (1, '2026-12-16T02:00:00.000000Z')"
    )
    connection.execute(
        "INSERT INTO trading_sessions("
        "session_id,trading_date,state,strategy_version,version,created_at,updated_at"
        ") VALUES ('s1','2026-12-16','ARMED','dwma10-v1',0,"
        "'2026-12-16T02:00:00.000000Z','2026-12-16T02:00:00.000000Z')"
    )
    connection.execute(
        "INSERT INTO scan_evaluations("
        "evaluation_id,session_id,candle_b_close_at,strategy_version,result,"
        "evaluation_json,created_at"
        ") VALUES ('e1','s1','2026-12-16T04:15:00.000000Z','dwma10-v1','NO_SIGNAL','{}',"
        "'2026-12-16T04:15:00.000000Z')"
    )
    connection.commit()
    connection.close()

    database = Mission04Database(path)
    assert database.schema_version() == CURRENT_SCHEMA_VERSION
    database.integrity_check()
    with database.connection(read_only=True) as reopened:
        evaluation = reopened.execute(
            "SELECT evaluation_id, created_at, evaluation_json "
            "FROM scan_evaluations WHERE evaluation_id='e1'"
        ).fetchone()
        session = reopened.execute(
            "SELECT session_id, trading_date, state FROM trading_sessions "
            "WHERE session_id='s1'"
        ).fetchone()
        assert reopened.execute(
            "SELECT COUNT(*) FROM persistence_attempts"
        ).fetchone()[0] == 0
    assert evaluation["evaluation_id"] == "e1"
    assert evaluation["created_at"] == "2026-12-16T04:15:00.000000Z"
    assert session["session_id"] == "s1"

    reopened = Mission04Database(path)
    assert reopened.schema_version() == CURRENT_SCHEMA_VERSION
