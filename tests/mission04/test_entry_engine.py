from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import ast
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from app.mission04.candle_engine import NormalizedSpotCandle, TradingSessionWindow
from app.mission04.database import Mission04Database
from app.mission04.dwma_strategy import (
    HeikinAshiCandle,
    PreparedStrategyInput,
    StrategyDataError,
    prepare_strategy_input,
)
from app.mission04.entry_engine import (
    ENTRY_CUTOFF_IST,
    EntryRejectionReason,
    evaluate_entry_pair,
    evaluate_latest_pair,
    evaluate_pair_eligibility,
    persist_strategy_evaluation,
)
from app.mission04.instrument_registry import FuturesInstrument
from app.mission04.models import (
    Direction,
    EvaluationResult,
    SessionState,
    TradingSession,
    utc_iso,
)
from app.mission04.repository import IdempotencyConflictError, Mission04Repository


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
TRADING_DATE = date(2032, 5, 4)
SESSION_OPEN = datetime.combine(TRADING_DATE, time(9, 15), tzinfo=IST)
SESSION_CLOSE = datetime.combine(TRADING_DATE, time(15, 30), tzinfo=IST)
SESSION_WINDOW = TradingSessionWindow(
    trading_date=TRADING_DATE,
    open_at=SESSION_OPEN,
    close_at=SESSION_CLOSE,
    calendar_version="synthetic-calendar-v1",
    source_reference="synthetic://calendar",
)
CUTOFF = datetime.combine(TRADING_DATE, ENTRY_CUTOFF_IST, tzinfo=IST)
STRATEGY_VERSION = "dwma10-mission04-v1"


def _ha(
    opening: datetime,
    open_: float,
    high: float,
    low: float,
    close: float,
    *,
    token: int = 256265,
) -> HeikinAshiCandle:
    opened = opening.astimezone(UTC)
    return HeikinAshiCandle(
        instrument_token=token,
        tradingsymbol="NIFTY 50",
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        underlying_identity="NIFTY 50",
        interval="15minute",
        candle_open_at=opened,
        candle_close_at=opened + timedelta(minutes=15),
        open=open_,
        high=high,
        low=low,
        close=close,
        source_timestamp=None,
        received_at=opened + timedelta(minutes=15),
        data_source="synthetic",
        payload_fingerprint=f"ha-{opened.isoformat()}",
    )


def _long_pair(
    *,
    a_open: float = 100.0,
    a_high: float = 104.0,
    a_low: float = 99.0,
    a_close: float = 102.0,
    b_open: float = 101.0,
    b_high: float = 106.0,
    b_low: float = 98.0,
    b_close: float = 105.0,
    a_at: datetime | None = None,
) -> tuple[HeikinAshiCandle, HeikinAshiCandle]:
    a_at = a_at or datetime.combine(TRADING_DATE, time(9, 30), tzinfo=IST)
    return (
        _ha(a_at, a_open, a_high, a_low, a_close),
        _ha(a_at + timedelta(minutes=15), b_open, b_high, b_low, b_close),
    )


def _short_pair(
    *,
    a_open: float = 102.0,
    a_high: float = 104.0,
    a_low: float = 98.0,
    a_close: float = 100.0,
    b_open: float = 101.0,
    b_high: float = 103.0,
    b_low: float = 96.0,
    b_close: float = 97.0,
) -> tuple[HeikinAshiCandle, HeikinAshiCandle]:
    a_at = datetime.combine(TRADING_DATE, time(9, 30), tzinfo=IST)
    return (
        _ha(a_at, a_open, a_high, a_low, a_close),
        _ha(a_at + timedelta(minutes=15), b_open, b_high, b_low, b_close),
    )


def _evaluate(
    pair,
    *,
    dwma_a=101.0,
    baseline=datetime.combine(TRADING_DATE, time(9, 40), tzinfo=IST),
    evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    cutoff=CUTOFF,
    window=SESSION_WINDOW,
    version=STRATEGY_VERSION,
):
    return evaluate_entry_pair(
        pair[0],
        pair[1],
        dwma_a=dwma_a,
        auth_baseline_at=baseline,
        evaluated_at=evaluated_at,
        trading_cutoff_at=cutoff,
        session_window=window,
        strategy_version=version,
    )


def _normalized(index: int, *, day: date = TRADING_DATE) -> NormalizedSpotCandle:
    local_open = datetime.combine(day, time(9, 15), tzinfo=IST) + timedelta(minutes=15 * index)
    opened = local_open.astimezone(UTC)
    closed = opened + timedelta(minutes=15)
    return NormalizedSpotCandle(
        instrument_token=256265,
        tradingsymbol="NIFTY 50",
        exchange="NSE",
        segment="INDICES",
        instrument_type="EQ",
        underlying_identity="NIFTY 50",
        interval="15minute",
        candle_open_at=opened,
        candle_close_at=closed,
        open=100.0,
        high=104.0,
        low=98.0,
        close=101.0,
        volume=1.0,
        source_timestamp=None,
        received_at=closed,
        data_source="synthetic",
        payload_fingerprint=f"spot-{day}-{index}",
    )


def _prepared_latest_pair(
    *,
    opens: tuple[datetime, ...] | None = None,
    dwma_values: tuple[float | None, ...] | None = None,
    ha_candles: tuple[HeikinAshiCandle, ...] | None = None,
    reference_at: datetime | None = None,
) -> PreparedStrategyInput:
    if opens is None:
        opens = (
            datetime.combine(TRADING_DATE, time(13, 45), tzinfo=IST),
            datetime.combine(TRADING_DATE, time(14, 0), tzinfo=IST),
        )
    regular = tuple(
        NormalizedSpotCandle(
            instrument_token=256265,
            tradingsymbol="NIFTY 50",
            exchange="NSE",
            segment="INDICES",
            instrument_type="EQ",
            underlying_identity="NIFTY 50",
            interval="15minute",
            candle_open_at=opened.astimezone(UTC),
            candle_close_at=opened.astimezone(UTC) + timedelta(minutes=15),
            open=100.0,
            high=104.0,
            low=98.0,
            close=101.0,
            volume=1.0,
            source_timestamp=None,
            received_at=opened.astimezone(UTC) + timedelta(minutes=15),
            data_source="synthetic",
            payload_fingerprint=f"prepared-{index}-{opened.isoformat()}",
        )
        for index, opened in enumerate(opens)
    )
    if ha_candles is None:
        ha_candles = (
            _ha(opens[-2], 100.0, 104.0, 99.0, 102.0),
            _ha(opens[-1], 101.0, 106.0, 98.0, 105.0),
        )
    if dwma_values is None:
        dwma_values = (101.0, 101.0)
    return PreparedStrategyInput(
        regular_candles=regular,
        heikin_ashi_candles=ha_candles,
        dwma_values=dwma_values,
        reference_at=reference_at
        or datetime.combine(TRADING_DATE, time(14, 15), tzinfo=IST),
    )


def test_long_uses_all_three_strict_conditions_and_returns_audit_values():
    pair = _long_pair()
    result = _evaluate(pair)

    assert result.result is EvaluationResult.LONG
    assert result.direction is Direction.LONG
    assert result.dwma_a == 101.0
    assert result.candle_a == pair[0]
    assert result.candle_b == pair[1]
    assert result.comparisons.as_dict() == {
        "long_a_open_below_dwma": True,
        "long_a_close_above_dwma": True,
        "long_b_high_above_a_high": True,
        "short_a_open_above_dwma": False,
        "short_a_close_below_dwma": False,
        "short_b_low_below_a_low": True,
    }


@pytest.mark.parametrize(
    ("pair", "failed_comparison"),
    [
        (_long_pair(a_open=101.0), "long_a_open_below_dwma"),
        (_long_pair(a_close=101.0), "long_a_close_above_dwma"),
        (_long_pair(b_high=104.0, b_close=103.0), "long_b_high_above_a_high"),
        (
            _long_pair(b_high=103.0, b_close=102.0),
            "long_b_high_above_a_high",
        ),
    ],
)
def test_long_rejects_each_failed_or_equal_strict_condition(pair, failed_comparison):
    result = _evaluate(pair)

    assert result.direction is None
    assert result.result is EvaluationResult.NO_SIGNAL
    assert result.rejection_reason is EntryRejectionReason.NO_SETUP
    assert getattr(result.comparisons, failed_comparison) is False


def test_long_does_not_use_b_low_as_a_filter():
    pair = _long_pair(b_open=103.0, b_high=106.0, b_low=102.5, b_close=105.0)

    result = _evaluate(pair)

    assert result.direction is Direction.LONG
    assert result.candle_b.low > result.candle_a.close


def test_long_accepts_wick_break_even_when_confirmation_body_is_below_dwma():
    result = _evaluate(_long_pair(b_open=100.0, b_high=106.0, b_close=99.5))

    assert result.direction is Direction.LONG
    assert result.candle_b.close < result.dwma_a
    assert result.candle_b.close < result.candle_a.high


def test_short_uses_all_three_strict_conditions():
    pair = _short_pair()
    result = _evaluate(pair)

    assert result.result is EvaluationResult.SHORT
    assert result.direction is Direction.SHORT
    assert result.comparisons.short_a_open_above_dwma is True
    assert result.comparisons.short_a_close_below_dwma is True
    assert result.comparisons.short_b_low_below_a_low is True


@pytest.mark.parametrize(
    ("pair", "failed_comparison"),
    [
        (_short_pair(a_open=101.0), "short_a_open_above_dwma"),
        (_short_pair(a_close=101.0), "short_a_close_below_dwma"),
        (_short_pair(b_low=98.0, b_close=99.0), "short_b_low_below_a_low"),
        (_short_pair(b_low=99.0, b_close=100.0), "short_b_low_below_a_low"),
    ],
)
def test_short_rejects_each_failed_or_equal_strict_condition(pair, failed_comparison):
    result = _evaluate(pair)

    assert result.direction is None
    assert result.result is EvaluationResult.NO_SIGNAL
    assert getattr(result.comparisons, failed_comparison) is False


def test_short_does_not_use_b_high_as_a_filter():
    pair = _short_pair(b_high=120.0)
    result = _evaluate(pair)

    assert result.direction is Direction.SHORT
    assert result.candle_b.high > result.candle_a.close


def test_short_accepts_wick_break_even_when_confirmation_body_is_above_dwma():
    result = _evaluate(_short_pair(b_open=102.0, b_low=96.0, b_close=102.5))

    assert result.direction is Direction.SHORT
    assert result.candle_b.close > result.dwma_a
    assert result.candle_b.close > result.candle_a.low


def test_december_21_chart_pair_does_not_confirm_long():
    pair = _long_pair(
        a_open=25566.30,
        a_high=25595.25,
        a_low=25566.30,
        a_close=25587.13,
        b_open=25576.71,
        b_high=25591.30,
        b_low=25569.55,
        b_close=25580.23,
    )

    result = _evaluate(pair, dwma_a=25582.40)

    assert result.result is EvaluationResult.NO_SIGNAL
    assert result.comparisons.long_a_open_below_dwma
    assert result.comparisons.long_a_close_above_dwma
    assert not result.comparisons.long_b_high_above_a_high


def test_december_22_recorded_pair_confirms_long_after_candle_close():
    pair = _long_pair(
        a_open=25310.638334341562,
        a_high=25391.3,
        a_low=25310.638334341562,
        a_close=25356.9375,
        b_open=25333.787917170783,
        b_high=25392.35,
        b_low=25333.787917170783,
        b_close=25376.7625,
    )

    result = _evaluate(pair, dwma_a=25340.144603305784)

    assert result.result is EvaluationResult.LONG
    assert result.comparisons.long_b_high_above_a_high
    assert result.candle_b.close < result.candle_a.high


def test_confirmation_open_is_not_a_dwma_filter():
    long_result = _evaluate(_long_pair(b_open=100.0))
    short_result = _evaluate(_short_pair(b_open=102.0))

    assert long_result.direction is Direction.LONG
    assert short_result.direction is Direction.SHORT


def test_latest_pair_uses_dwma_a_and_ignores_dwma_b():
    prepared = _prepared_latest_pair(dwma_values=(101.0, 1_000_000.0))
    other = replace(prepared, dwma_values=(101.0, 0.01))
    arguments = {
        "auth_baseline_at": datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST),
        "evaluated_at": datetime.combine(TRADING_DATE, time(14, 15), tzinfo=IST),
        "trading_cutoff_at": CUTOFF,
        "session_window": SESSION_WINDOW,
        "strategy_version": STRATEGY_VERSION,
    }

    first = evaluate_latest_pair(prepared, **arguments)
    second = evaluate_latest_pair(other, **arguments)

    assert first.direction is Direction.LONG
    assert second.direction is Direction.LONG
    assert first.dwma_a == second.dwma_a == 101.0


def test_latest_pair_requires_confirmation_dwma_to_be_available():
    prepared = _prepared_latest_pair(dwma_values=(101.0, None))
    result = evaluate_latest_pair(
        prepared,
        auth_baseline_at=datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(14, 15), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )

    assert result.result is EvaluationResult.DATA_INVALID
    assert result.rejection_reason is EntryRejectionReason.DWMA_WARMUP


def test_latest_pair_never_searches_back_after_a_missing_interval():
    opens = (
        datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        datetime.combine(TRADING_DATE, time(10, 15), tzinfo=IST),
        datetime.combine(TRADING_DATE, time(10, 45), tzinfo=IST),
    )
    ha = (
        _ha(opens[0], 100.0, 104.0, 99.0, 102.0),
        _ha(opens[1], 101.0, 104.0, 99.0, 103.0),
        _ha(opens[2], 100.0, 104.0, 99.0, 102.0),
    )
    prepared = _prepared_latest_pair(
        opens=opens,
        ha_candles=ha,
        dwma_values=(101.0, 101.0, 101.0),
        reference_at=datetime.combine(TRADING_DATE, time(11, 0), tzinfo=IST),
    )
    result = evaluate_latest_pair(
        prepared,
        auth_baseline_at=datetime.combine(TRADING_DATE, time(9, 45), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(11, 0), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )

    assert result.direction is None
    assert result.candle_a.candle_open_at == opens[-2].astimezone(UTC)
    assert result.candle_b.candle_open_at == opens[-1].astimezone(UTC)
    assert result.rejection_reason is EntryRejectionReason.PAIR_NOT_ADJACENT


def test_latest_pair_does_not_replay_a_prior_opportunity_after_authentication():
    opens = (
        datetime.combine(TRADING_DATE, time(9, 15), tzinfo=IST),
        datetime.combine(TRADING_DATE, time(9, 30), tzinfo=IST),
        datetime.combine(TRADING_DATE, time(9, 45), tzinfo=IST),
    )
    ha = (
        _ha(opens[0], 100.0, 104.0, 99.0, 102.0),
        _ha(opens[1], 101.0, 104.0, 99.0, 103.0),
        _ha(opens[2], 100.0, 104.0, 99.0, 102.0),
    )
    prepared = _prepared_latest_pair(
        opens=opens,
        ha_candles=ha,
        dwma_values=(101.0, 101.0, 101.0),
        reference_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )
    result = evaluate_latest_pair(
        prepared,
        auth_baseline_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )

    assert result.direction is None
    assert result.candle_b.candle_close_at == datetime.combine(
        TRADING_DATE, time(10, 0), tzinfo=IST
    ).astimezone(UTC)
    assert result.rejection_reason is EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE


def test_latest_pair_rejects_prepared_history_newer_than_evaluation_time():
    prepared = _prepared_latest_pair()
    result = evaluate_latest_pair(
        prepared,
        auth_baseline_at=datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(14, 0), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )

    assert result.direction is None
    assert result.rejection_reason is EntryRejectionReason.INPUT_PREPARED_AFTER_EVALUATION


def test_duplicate_and_out_of_order_candles_are_rejected_by_preparation():
    first = _normalized(0)
    second = _normalized(1)

    with pytest.raises(StrategyDataError, match="duplicate"):
        prepare_strategy_input((first, first), reference_at=second.candle_close_at)
    with pytest.raises(StrategyDataError, match="out-of-order"):
        prepare_strategy_input((second, first), reference_at=second.candle_close_at)


def test_pair_rejects_incomplete_b_different_session_and_insufficient_warmup():
    pair = _long_pair()
    before_close = pair[1].candle_open_at + timedelta(minutes=14)
    incomplete = _evaluate(pair, evaluated_at=before_close)
    other_date_b = _ha(
        datetime.combine(date(2032, 5, 5), time(9, 45), tzinfo=IST),
        101.0,
        103.0,
        98.0,
        102.0,
    )
    different_session = _evaluate((pair[0], other_date_b))
    warmup = _evaluate(pair, dwma_a=None)

    assert incomplete.rejection_reason is EntryRejectionReason.INCOMPLETE_CANDLE
    assert different_session.rejection_reason is EntryRejectionReason.DIFFERENT_TRADING_SESSION
    assert warmup.rejection_reason is EntryRejectionReason.DWMA_WARMUP
    assert all(result.direction is None for result in (incomplete, different_session, warmup))


def test_candles_outside_the_verified_window_and_malformed_ohlc_are_rejected():
    pair = _long_pair(a_at=datetime.combine(TRADING_DATE, time(9, 0), tzinfo=IST))
    outside = _evaluate(pair)

    with pytest.raises(ValueError, match="OHLC"):
        _ha(
            datetime.combine(TRADING_DATE, time(9, 30), tzinfo=IST),
            100.0,
            99.0,
            98.0,
            101.0,
        )
    assert outside.rejection_reason is EntryRejectionReason.CANDLE_OUTSIDE_SESSION


def test_authentication_baseline_strict_boundaries_staleness_and_missing_value():
    pair = _long_pair(a_at=datetime.combine(TRADING_DATE, time(9, 15), tzinfo=IST))
    b_close = pair[1].candle_close_at
    before = _evaluate(
        pair,
        baseline=datetime.combine(TRADING_DATE, time(9, 40), tzinfo=IST),
        evaluated_at=b_close,
    )
    equal = _evaluate(
        pair,
        baseline=b_close,
        evaluated_at=b_close,
    )
    before_baseline = _evaluate(
        pair,
        baseline=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )
    late = _evaluate(
        pair,
        baseline=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )
    at_late_baseline = _long_pair(a_at=datetime.combine(TRADING_DATE, time(9, 30), tzinfo=IST))
    equal_late = _evaluate(
        at_late_baseline,
        baseline=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )
    after_late_baseline = _long_pair(a_at=datetime.combine(TRADING_DATE, time(9, 45), tzinfo=IST))
    restarted = _evaluate(
        after_late_baseline,
        baseline=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 15), tzinfo=IST),
    )
    stale = _evaluate(
        pair,
        baseline=datetime.combine(TRADING_DATE - timedelta(days=1), time(9, 0), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )
    missing = _evaluate(pair, baseline=None)
    direct_eligibility = evaluate_pair_eligibility(
        auth_baseline_at=datetime.combine(TRADING_DATE, time(9, 40), tzinfo=IST),
        candle_a=pair[0],
        candle_b=pair[1],
        evaluated_at=b_close,
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
    )

    assert before.direction is Direction.LONG
    assert equal.rejection_reason is EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE
    assert before_baseline.rejection_reason is EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE
    assert late.rejection_reason is EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE
    assert equal_late.rejection_reason is EntryRejectionReason.OPPORTUNITY_NOT_AFTER_BASELINE
    assert restarted.direction is Direction.LONG
    assert stale.rejection_reason is EntryRejectionReason.AUTH_BASELINE_STALE
    assert missing.rejection_reason is EntryRejectionReason.AUTH_BASELINE_MISSING
    assert direct_eligibility.eligible is True


def test_cutoff_is_strict_and_auth_baseline_cannot_be_naive_or_future():
    cutoff_pair = _long_pair(a_at=datetime.combine(TRADING_DATE, time(14, 0), tzinfo=IST))
    at_cutoff = _evaluate(
        cutoff_pair,
        baseline=datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST),
        evaluated_at=CUTOFF,
    )
    future_baseline = _evaluate(
        _long_pair(),
        baseline=datetime.combine(TRADING_DATE, time(10, 15), tzinfo=IST),
        evaluated_at=datetime.combine(TRADING_DATE, time(10, 0), tzinfo=IST),
    )

    assert at_cutoff.rejection_reason is EntryRejectionReason.AT_OR_AFTER_CUTOFF
    assert future_baseline.rejection_reason is EntryRejectionReason.AUTH_BASELINE_IN_FUTURE
    with pytest.raises(ValueError, match="timezone-aware"):
        _evaluate(_long_pair(), evaluated_at=datetime(2032, 5, 4, 10, 0))
    with pytest.raises(ValueError, match="14:30"):
        _evaluate(_long_pair(), cutoff=datetime.combine(TRADING_DATE, time(14, 31), tzinfo=IST))


def test_invalid_futures_inputs_and_strategy_modules_are_isolated():
    futures = FuturesInstrument(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="NIFTY-MONTHLY",
        instrument_token=98765,
        underlying_identity="NIFTY",
        expiry=date(2032, 5, 27),
        lot_size=1,
        contract_cycle="MONTHLY",
    )
    with pytest.raises(StrategyDataError, match="normalized spot"):
        prepare_strategy_input((futures,), reference_at=CUTOFF)

    root = Path(__file__).resolve().parents[2]
    for filename in ("dwma_strategy.py", "entry_engine.py"):
        tree = ast.parse((root / "app" / "mission04" / filename).read_text(encoding="utf-8"))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        )
        assert not any(name.startswith(("kite_scanner", "app.acquisition", "app.auth")) for name in imported)
        assert not any(
            isinstance(node, ast.Attribute)
            and node.attr in {"place_order", "modify_order", "cancel_order", "run_scan"}
            for node in ast.walk(tree)
        )


def _armed_session(repository: Mission04Repository) -> TradingSession:
    baseline = datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST)
    created = datetime.combine(TRADING_DATE, time(8, 0), tzinfo=IST)
    repository.create_session(
        TradingSession(
            session_id="mission04-session",
            trading_date=TRADING_DATE,
            state=SessionState.CALENDAR_CHECK,
            calendar_version=None,
            auth_epoch=None,
            auth_baseline_at=None,
            last_entry_candle_close_at=None,
            strategy_version=STRATEGY_VERSION,
            started_at=None,
            finished_at=None,
            reason=None,
            version=0,
            created_at=created,
            updated_at=created,
        )
    )
    waiting = repository.update_session_state(
        "mission04-session",
        expected_version=0,
        new_state=SessionState.WAITING_AUTH,
        updated_at=created + timedelta(seconds=1),
        calendar_version="synthetic-calendar-v1",
    )
    return repository.update_session_state(
        "mission04-session",
        expected_version=waiting.version,
        new_state=SessionState.ARMED,
        updated_at=baseline,
        auth_epoch="synthetic-auth-epoch",
        auth_baseline_at=baseline,
    )


def _persistable_evaluation(*, version=STRATEGY_VERSION, evaluated_at=None):
    pair = _long_pair(
        a_at=datetime.combine(TRADING_DATE, time(13, 45), tzinfo=IST)
    )
    return evaluate_entry_pair(
        pair[0],
        pair[1],
        dwma_a=101.0,
        auth_baseline_at=datetime.combine(TRADING_DATE, time(13, 30), tzinfo=IST),
        evaluated_at=evaluated_at
        or datetime.combine(TRADING_DATE, time(14, 15), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=version,
    )


def test_successful_evaluation_and_signal_persistence_are_idempotent(tmp_path):
    database = Mission04Database(tmp_path / "strategy.sqlite3")
    repository = Mission04Repository(database)
    session = _armed_session(repository)
    evaluation = _persistable_evaluation()

    first = persist_strategy_evaluation(repository, session, evaluation)
    retry = persist_strategy_evaluation(
        repository,
        session,
        _persistable_evaluation(
            evaluated_at=datetime.combine(TRADING_DATE, time(14, 16), tzinfo=IST)
        ),
    )

    assert first.evaluation_inserted is True
    assert first.signal_inserted is True
    assert retry.evaluation_id == first.evaluation_id
    assert retry.signal_id == first.signal_id
    assert retry.evaluation_inserted is False
    assert retry.signal_inserted is False
    with database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM scan_evaluations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
        evaluation_row = connection.execute("SELECT * FROM scan_evaluations").fetchone()
        signal_row = connection.execute("SELECT * FROM signals").fetchone()
    assert evaluation_row["result"] == "LONG"
    assert evaluation_row["created_at"] == utc_iso(evaluation.evaluated_at)
    assert signal_row["direction"] == "LONG"
    assert evaluation_row["evaluation_json"].find("dwma_a") >= 0
    assert '"long_b_high_above_a_high":true' in evaluation_row["evaluation_json"]


def test_valid_no_setup_evaluation_persists_reason_without_creating_signal(tmp_path):
    database = Mission04Database(tmp_path / "no-signal.sqlite3")
    repository = Mission04Repository(database)
    session = _armed_session(repository)
    pair = _long_pair(
        a_at=datetime.combine(TRADING_DATE, time(13, 45), tzinfo=IST),
        a_open=99.0,
        a_close=100.0,
        a_high=101.0,
    )
    evaluation = evaluate_entry_pair(
        pair[0],
        pair[1],
        dwma_a=101.0,
        auth_baseline_at=session.auth_baseline_at,
        evaluated_at=datetime.combine(TRADING_DATE, time(14, 15), tzinfo=IST),
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )

    persisted = persist_strategy_evaluation(repository, session, evaluation)

    assert evaluation.result is EvaluationResult.NO_SIGNAL
    assert evaluation.rejection_reason is EntryRejectionReason.NO_SETUP
    assert persisted.evaluation_inserted is True
    assert persisted.signal_id is None
    assert persisted.signal_inserted is False
    with database.connection(read_only=True) as connection:
        evaluation_row = connection.execute("SELECT * FROM scan_evaluations").fetchone()
        assert connection.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 0
    assert '"rejection_reason":"NO_SETUP"' in evaluation_row["evaluation_json"]


def test_strategy_version_changes_and_conflicting_retries_are_explicit(tmp_path):
    database = Mission04Database(tmp_path / "versioned.sqlite3")
    repository = Mission04Repository(database)
    session = _armed_session(repository)

    first = persist_strategy_evaluation(
        repository, session, _persistable_evaluation(version=STRATEGY_VERSION)
    )
    second = persist_strategy_evaluation(
        repository,
        session,
        _persistable_evaluation(version="dwma10-mission04-v2"),
    )
    assert first.evaluation_id != second.evaluation_id
    assert first.signal_id != second.signal_id
    assert second.evaluation_inserted and second.signal_inserted

    conflicting = _persistable_evaluation(version=STRATEGY_VERSION)
    changed = evaluate_entry_pair(
        conflicting.candle_a,
        conflicting.candle_b,
        dwma_a=100.5,
        auth_baseline_at=conflicting.auth_baseline_at,
        evaluated_at=conflicting.evaluated_at,
        trading_cutoff_at=CUTOFF,
        session_window=SESSION_WINDOW,
        strategy_version=STRATEGY_VERSION,
    )
    with pytest.raises(IdempotencyConflictError):
        persist_strategy_evaluation(repository, session, changed)


def test_persistence_rolls_back_failed_evaluation_insert_and_recovers_failed_signal(tmp_path):
    database = Mission04Database(tmp_path / "rollback.sqlite3")
    repository = Mission04Repository(database)
    session = _armed_session(repository)
    evaluation = _persistable_evaluation()
    with database.connection() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_evaluation BEFORE INSERT ON scan_evaluations
            BEGIN SELECT RAISE(ABORT, 'injected evaluation failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected evaluation failure"):
        persist_strategy_evaluation(repository, session, evaluation)
    with database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM scan_evaluations").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 0

    with database.connection() as connection:
        connection.execute("DROP TRIGGER reject_evaluation")
        connection.execute(
            """
            CREATE TRIGGER reject_signal BEFORE INSERT ON signals
            BEGIN SELECT RAISE(ABORT, 'injected signal failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected signal failure"):
        persist_strategy_evaluation(repository, session, evaluation)
    with database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM scan_evaluations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 0

    with database.connection() as connection:
        connection.execute("DROP TRIGGER reject_signal")
    retry = persist_strategy_evaluation(
        repository,
        session,
        _persistable_evaluation(
            evaluated_at=datetime.combine(TRADING_DATE, time(14, 16), tzinfo=IST)
        ),
    )
    assert retry.evaluation_inserted is False
    assert retry.signal_inserted is True
    with database.connection(read_only=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM scan_evaluations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
