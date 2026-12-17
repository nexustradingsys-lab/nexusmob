from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.mission04.calendar import CalendarResult, CalendarStatus, SpecialSession
from app.mission04.candle_engine import (
    CandleEngineError,
    CandleRejectionCode,
    CoverageStatus,
    RecoveryStatus,
    TradingSessionWindow,
    detect_candle_gaps,
    expected_candle_openings,
    normalize_spot_candles,
    persist_normalized_candles,
    recover_historical_spot_candles,
    select_completed_candles,
    session_window_from_calendar,
)
from app.mission04.instrument_registry import FuturesInstrument, SpotInstrument
from app.mission04.market_data import HistoricalCandleBatch
from app.mission04.market_data import MarketDataMalformedError, MarketDataUnavailableError


UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
TRADING_DATE = date(2030, 1, 7)
SPOT = SpotInstrument(
    exchange="NSE",
    segment="INDICES",
    instrument_type="EQ",
    tradingsymbol="NIFTY 50",
    instrument_token=12345,
    underlying_identity="NIFTY 50",
)


def _window(
    *,
    trading_date=TRADING_DATE,
    open_time=time(9, 15),
    close_time=time(10, 15),
):
    return TradingSessionWindow(
        trading_date=trading_date,
        open_at=datetime.combine(trading_date, open_time, tzinfo=IST),
        close_at=datetime.combine(trading_date, close_time, tzinfo=IST),
        calendar_version="synthetic-calendar-v1",
        source_reference="synthetic://calendar/session-hours",
    )


def _row(
    open_time=time(9, 15),
    *,
    trading_date=TRADING_DATE,
    timestamp=None,
    open_=100.0,
    high=102.0,
    low=99.0,
    close=101.0,
    volume=12,
    **extra,
):
    return {
        "timestamp": timestamp
        if timestamp is not None
        else datetime.combine(trading_date, open_time, tzinfo=IST),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        **extra,
    }


def _normalize(
    records,
    *,
    received_at=datetime(2030, 1, 7, 10, 30, tzinfo=IST),
    requested_start_at=None,
    requested_end_at=None,
    **kwargs,
):
    return normalize_spot_candles(
        records,
        instrument=SPOT,
        received_at=received_at,
        data_source="synthetic-candles",
        requested_start_at=requested_start_at,
        requested_end_at=requested_end_at,
        **kwargs,
    )


def _all_window_rows(window=None):
    window = window or _window()
    return [
        _row(timestamp=timestamp.astimezone(IST))
        for timestamp in expected_candle_openings(window)
    ]


def _batch(records, *, window=None):
    window = window or _window(close_time=time(10, 0))
    timestamps = [record["timestamp"].astimezone(UTC) for record in records]
    return HistoricalCandleBatch(
        instrument=SPOT,
        interval="15minute",
        requested_start_at=min(timestamps),
        requested_end_at=max(timestamps),
        fetched_at=datetime.combine(
            window.trading_date, time(10, 5), tzinfo=IST
        ),
        source="synthetic-historical",
        candles=tuple(records),
    )


def _recovery_window():
    return _window(close_time=time(10, 0))


def test_normalizes_utc_and_asia_kolkata_timestamps_to_utc_and_preserves_identity():
    utc_record = _row(timestamp="2030-01-07T03:45:00Z")
    ist_record = _row(timestamp="2030-01-07T09:30:00+05:30")
    result = _normalize([utc_record, ist_record])

    assert len(result.accepted) == 2
    assert result.accepted[0].candle_open_at == datetime(2030, 1, 7, 3, 45, tzinfo=UTC)
    assert result.accepted[1].candle_open_at == datetime(2030, 1, 7, 4, 0, tzinfo=UTC)
    assert result.accepted[1].candle_close_at == datetime(2030, 1, 7, 4, 15, tzinfo=UTC)
    assert result.accepted[0].tradingsymbol == "NIFTY 50"
    assert result.accepted[0].exchange == "NSE"
    assert result.accepted[0].segment == "INDICES"
    assert result.accepted[0].interval == "15minute"


def test_offset_timestamp_source_time_and_payload_fingerprint_are_preserved():
    source_timestamp = "2030-01-07T09:30:02+05:30"
    result = _normalize(
        [_row(timestamp="2030-01-07T03:45:00+00:00", source_timestamp=source_timestamp)]
    )
    candle = result.accepted[0]

    assert candle.source_timestamp == datetime(2030, 1, 7, 4, 0, 2, tzinfo=UTC)
    assert candle.received_at == datetime(2030, 1, 7, 5, 0, tzinfo=UTC)
    assert len(candle.payload_fingerprint) == 64


def test_day_and_year_boundary_timestamps_normalize_without_host_timezone():
    result = _normalize(
        [
            _row(timestamp="2030-01-07T00:05:00+05:30"),
            _row(timestamp="2029-12-31T23:45:00+05:30"),
        ]
    )

    assert result.accepted[0].candle_open_at == datetime(2029, 12, 31, 18, 15, tzinfo=UTC)
    assert result.accepted[1].candle_open_at == datetime(2030, 1, 6, 18, 35, tzinfo=UTC)
    assert result.out_of_order_timestamps


def test_naive_timestamp_is_rejected_unless_adapter_timezone_is_explicit():
    naive = _row(timestamp=datetime(2030, 1, 7, 9, 15))
    rejected = _normalize([naive])
    adapted = _normalize([naive], naive_timezone=IST)

    assert rejected.accepted == ()
    assert rejected.rejected[0].code is CandleRejectionCode.NAIVE_TIMESTAMP
    assert adapted.accepted[0].candle_open_at == datetime(2030, 1, 7, 3, 45, tzinfo=UTC)


@pytest.mark.parametrize(
    "timestamp",
    [
        "not-a-timestamp",
        "2030-01-07T09:15:00 Mars/Olympus",
        123,
    ],
)
def test_invalid_or_unknown_timezone_timestamp_is_rejected(timestamp):
    result = _normalize([_row(timestamp=timestamp)])

    assert result.accepted == ()
    assert result.rejected[0].code in {
        CandleRejectionCode.INVALID_TIMESTAMP,
        CandleRejectionCode.MISSING_TIMESTAMP,
    }


def test_missing_candle_timestamp_is_reported():
    record = _row()
    record.pop("timestamp")
    result = _normalize([record])

    assert result.accepted == ()
    assert result.rejected[0].code is CandleRejectionCode.MISSING_TIMESTAMP


def test_explicit_request_range_rejects_candles_outside_its_bounds():
    result = _normalize(
        [_row(open_time=time(9, 15)), _row(open_time=time(9, 30))],
        requested_start_at=datetime(2030, 1, 7, 4, 0, tzinfo=UTC),
        requested_end_at=datetime(2030, 1, 7, 4, 0, tzinfo=UTC),
    )

    assert len(result.accepted) == 1
    assert result.rejected[0].code is CandleRejectionCode.OUTSIDE_REQUEST_RANGE


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"high": 99}, CandleRejectionCode.INVALID_OHLC),
        ({"high": 100.5}, CandleRejectionCode.INVALID_OHLC),
        ({"low": 101}, CandleRejectionCode.INVALID_OHLC),
        ({"low": 102}, CandleRejectionCode.INVALID_OHLC),
        ({"high": 98, "low": 99}, CandleRejectionCode.INVALID_OHLC),
        ({"open_": 0}, CandleRejectionCode.INVALID_PRICE),
        ({"close": -1}, CandleRejectionCode.INVALID_PRICE),
        ({"high": float("nan")}, CandleRejectionCode.INVALID_PRICE),
        ({"low": float("inf")}, CandleRejectionCode.INVALID_PRICE),
        ({"volume": -1}, CandleRejectionCode.INVALID_VOLUME),
        ({"volume": float("inf")}, CandleRejectionCode.INVALID_VOLUME),
        ({"open_": None}, CandleRejectionCode.MISSING_OHLC_FIELD),
    ],
)
def test_invalid_ohlc_and_volume_are_rejected_without_repair(overrides, expected_code):
    result = _normalize([_row(**overrides)])

    assert result.accepted == ()
    assert result.rejected[0].code is expected_code


@pytest.mark.parametrize("missing", ["open", "high", "low", "close"])
def test_missing_required_ohlc_fields_are_reported(missing):
    record = _row()
    record.pop(missing)
    result = _normalize([record])

    assert result.accepted == ()
    assert result.rejected[0].code is CandleRejectionCode.MISSING_OHLC_FIELD


def test_zero_volume_is_valid_and_missing_volume_is_preserved_as_none():
    result = _normalize([_row(volume=0), {**_row(open_time=time(9, 30)), "volume": None}])

    assert [item.volume for item in result.accepted] == [0.0, None]


def test_candle_open_and_close_are_a_fixed_fifteen_minutes_apart():
    candle = _normalize([_row()]).accepted[0]

    assert candle.candle_close_at - candle.candle_open_at == timedelta(minutes=15)
    assert candle.to_persistence_model().interval == "15minute"


def test_completed_filter_accepts_exact_close_and_rejects_incomplete_one_second_early():
    result = _normalize(
        [_row(open_time=time(9, 15)), _row(open_time=time(9, 30))],
        received_at=datetime(2030, 1, 7, 9, 44, 59, tzinfo=IST),
    )
    selected = select_completed_candles(
        result,
        reference_at=datetime(2030, 1, 7, 9, 44, 59, tzinfo=IST),
        session_windows=_window(),
    )

    assert len(selected.accepted) == 1
    assert selected.accepted[0].candle_open_at == datetime(2030, 1, 7, 3, 45, tzinfo=UTC)
    assert selected.rejected[-1].code is CandleRejectionCode.INCOMPLETE_CANDLE


def test_completed_filter_accepts_candle_at_exact_close_time():
    result = _normalize(
        [_row()],
        received_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
    )
    selected = select_completed_candles(
        result,
        reference_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
        session_windows=_window(),
    )

    assert len(selected.accepted) == 1


def test_future_candle_and_future_source_timestamp_are_rejected():
    future_open = _normalize(
        [_row(open_time=time(9, 45))],
        received_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
    )
    result = select_completed_candles(
        future_open,
        reference_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
        session_windows=_window(),
    )
    future_source = _normalize(
        [_row(source_timestamp="2030-01-07T09:31:00+05:30")],
        received_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
    )
    source_result = select_completed_candles(
        future_source,
        reference_at=datetime(2030, 1, 7, 9, 30, tzinfo=IST),
        session_windows=_window(),
    )

    assert result.rejected[0].code is CandleRejectionCode.FUTURE_CANDLE
    assert source_result.rejected[0].code is CandleRejectionCode.FUTURE_DATA_TIMESTAMP


def test_wrong_timezone_instant_is_not_reinterpreted_as_ist():
    result = _normalize(
        [_row(timestamp="2030-01-07T09:15:00+00:00")],
        received_at=datetime(2030, 1, 7, 15, 0, tzinfo=IST),
    )
    selected = select_completed_candles(
        result,
        reference_at=datetime(2030, 1, 7, 15, 0, tzinfo=IST),
        session_windows=_window(),
    )

    assert selected.accepted == ()
    assert selected.rejected[0].code is CandleRejectionCode.OUTSIDE_SESSION


def test_session_window_requires_verified_calendar_and_explicit_regular_hours():
    opened = CalendarResult(
        CalendarStatus.OPEN, TRADING_DATE, "verified open", "synthetic-v1"
    )
    with pytest.raises(CandleEngineError, match="hours"):
        session_window_from_calendar(opened)

    window = session_window_from_calendar(
        opened,
        regular_open_time=time(9, 15),
        regular_close_time=time(10, 15),
        regular_source_reference="synthetic://regular-session",
    )
    assert expected_candle_openings(window) == tuple(
        datetime.combine(TRADING_DATE, value, tzinfo=IST).astimezone(UTC)
        for value in (time(9, 15), time(9, 30), time(9, 45), time(10, 0))
    )


@pytest.mark.parametrize("status", [CalendarStatus.CLOSED, CalendarStatus.UNVERIFIED])
def test_closed_or_unverified_calendar_cannot_create_candle_session(status):
    result = CalendarResult(status, TRADING_DATE, "not verified", "synthetic-v1")
    with pytest.raises(CandleEngineError, match="OPEN"):
        session_window_from_calendar(result)


def test_special_session_window_uses_explicit_ist_open_and_close():
    special = SpecialSession(
        session_date=date(2030, 1, 5),
        open_time=time(9, 0),
        close_time=time(10, 0),
        timezone_name="Asia/Kolkata",
        description="Synthetic special session",
        source_reference="synthetic://special-session",
    )
    result = CalendarResult(
        CalendarStatus.OPEN, date(2030, 1, 5), "verified special", "synthetic-v1", special
    )

    window = session_window_from_calendar(result)

    assert window.open_at.astimezone(IST).time() == time(9, 0)
    assert window.close_at.astimezone(IST).time() == time(10, 0)
    assert len(expected_candle_openings(window)) == 4


def test_identical_duplicates_are_deduplicated_and_conflicting_duplicates_are_rejected():
    duplicate = _row()
    same = _normalize([duplicate, dict(duplicate)])
    different = _normalize([duplicate, _row(close=100.5)])

    assert len(same.accepted) == 1
    assert same.deduplicated_timestamps == (same.accepted[0].candle_open_at,)
    assert different.accepted == ()
    assert different.conflicting_timestamps
    assert different.integrity_events[0].code == "CONFLICTING_DUPLICATE"


def test_different_instrument_token_for_same_timestamp_invalidates_both_rows():
    result = _normalize([_row(), _row(instrument_token=99999)])

    assert result.accepted == ()
    assert result.conflicting_timestamps
    assert all(
        item.code is CandleRejectionCode.CONFLICTING_DUPLICATE
        for item in result.rejected
    )


def test_wrong_interval_is_rejected():
    result = _normalize([_row(interval="5minute")])

    assert result.accepted == ()
    assert result.rejected[0].code is CandleRejectionCode.INTERVAL_MISMATCH


def test_different_source_timestamps_make_duplicate_payloads_conflicting():
    result = _normalize(
        [
            _row(source_timestamp="2030-01-07T09:30:01+05:30"),
            _row(source_timestamp="2030-01-07T09:30:02+05:30"),
        ]
    )

    assert result.accepted == ()
    assert result.conflicting_timestamps


def test_records_are_sorted_and_input_order_anomaly_is_reported():
    result = _normalize([_row(open_time=time(9, 30)), _row(open_time=time(9, 15))])

    assert [item.candle_open_at for item in result.accepted] == sorted(
        item.candle_open_at for item in result.accepted
    )
    assert result.out_of_order_timestamps


def test_futures_identity_and_wrong_spot_identity_are_rejected():
    result = _normalize(
        [
            _row(instrument_token=98765),
            _row(tradingsymbol="NIFTY30JANFUT"),
        ]
    )

    assert result.accepted == ()
    assert all(item.code is CandleRejectionCode.INSTRUMENT_MISMATCH for item in result.rejected)


def test_futures_instrument_cannot_enter_the_spot_candle_engine_or_persistence(repo):
    futures = FuturesInstrument(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="SYNTHETIC-FUT",
        instrument_token=98765,
        underlying_identity="NIFTY",
        expiry=date(2030, 1, 31),
        lot_size=1,
        contract_cycle="MONTHLY",
    )

    with pytest.raises(MarketDataMalformedError, match="SpotInstrument"):
        normalize_spot_candles(
            [_row()],
            instrument=futures,
            received_at=datetime(2030, 1, 7, 10, 30, tzinfo=IST),
            data_source="synthetic-futures",
        )
    assert repo.spot_candles_between(
        SPOT.instrument_token,
        start_at=datetime(2030, 1, 7, 3, 45, tzinfo=UTC),
        end_at=datetime(2030, 1, 7, 4, 0, tzinfo=UTC),
    ) == ()


def test_complete_sequence_has_no_gaps():
    window = _window()
    candles = _normalize(_all_window_rows(window)).accepted
    report = detect_candle_gaps(
        candles,
        instrument=SPOT,
        session_window=window,
        reference_at=window.close_at,
    )

    assert report.status is CoverageStatus.COMPLETE
    assert report.missing_timestamps == ()
    assert report.expected_timestamps == tuple(
        candle.candle_open_at for candle in candles
    )


@pytest.mark.parametrize(
    "omitted",
    [
        (time(9, 30),),
        (time(9, 15), time(10, 0)),
    ],
)
def test_missing_intervals_include_single_multiple_first_and_last_gaps(omitted):
    window = _window()
    rows = [
        row
        for row in _all_window_rows(window)
        if row["timestamp"].astimezone(IST).time() not in omitted
    ]
    candles = _normalize(rows).accepted
    report = detect_candle_gaps(
        candles,
        instrument=SPOT,
        session_window=window,
        reference_at=window.close_at,
    )

    assert report.status is CoverageStatus.INCOMPLETE
    assert len(report.missing_timestamps) == len(omitted)


def test_gap_report_detects_duplicate_conflicting_out_of_order_and_unexpected_intervals():
    window = _window()
    bars = _normalize(_all_window_rows(window)).accepted
    conflict = replace(
        bars[0],
        close=100.5,
        payload_fingerprint="different-synthetic-payload",
    )
    outside = _normalize([_row(open_time=time(10, 15))]).accepted[0]
    report = detect_candle_gaps(
        [bars[1], bars[0], bars[0], conflict, outside],
        instrument=SPOT,
        session_window=window,
        reference_at=window.close_at + timedelta(minutes=15),
    )

    assert report.status is CoverageStatus.CONFLICTING
    assert bars[0].candle_open_at in report.duplicate_timestamps
    assert bars[0].candle_open_at in report.conflicting_timestamps
    assert bars[0].candle_open_at in report.out_of_order_timestamps
    assert outside.candle_open_at in report.unexpected_timestamps


def test_conflicting_normalization_result_is_visible_in_gap_report():
    window = _window()
    normalized = _normalize([_row(), _row(close=100.5)])
    report = detect_candle_gaps(
        normalized.accepted,
        instrument=SPOT,
        session_window=window,
        reference_at=window.close_at,
        conflicting_timestamps=normalized.conflicting_timestamps,
    )

    assert report.status is CoverageStatus.CONFLICTING
    assert normalized.conflicting_timestamps[0] in report.missing_timestamps


def test_weekend_and_holiday_are_not_expanded_into_expected_intervals():
    friday = date(2030, 1, 4)
    monday = date(2030, 1, 7)
    friday_result = CalendarResult(CalendarStatus.OPEN, friday, "open", "calendar-v1")
    closed_result = CalendarResult(CalendarStatus.CLOSED, date(2030, 1, 5), "holiday", "calendar-v1")
    monday_result = CalendarResult(CalendarStatus.OPEN, monday, "open", "calendar-v1")
    friday_window = session_window_from_calendar(
        friday_result,
        regular_open_time=time(9, 15),
        regular_close_time=time(10, 0),
        regular_source_reference="synthetic://hours",
    )
    monday_window = session_window_from_calendar(
        monday_result,
        regular_open_time=time(9, 15),
        regular_close_time=time(10, 0),
        regular_source_reference="synthetic://hours",
    )

    with pytest.raises(CandleEngineError):
        session_window_from_calendar(closed_result)

    assert {friday_window.trading_date, monday_window.trading_date} == {
        date(2030, 1, 4),
        date(2030, 1, 7),
    }
    assert all(
        timestamp.astimezone(IST).date() not in {date(2030, 1, 5), date(2030, 1, 6)}
        for window in (friday_window, monday_window)
        for timestamp in expected_candle_openings(window)
    )


def test_special_session_gap_detection_uses_only_its_verified_window():
    special = SpecialSession(
        session_date=date(2030, 1, 5),
        open_time=time(9, 0),
        close_time=time(9, 45),
        timezone_name="Asia/Kolkata",
        description="Synthetic",
        source_reference="synthetic://special",
    )
    window = session_window_from_calendar(
        CalendarResult(CalendarStatus.OPEN, special.session_date, "open", "cal-v1", special)
    )
    rows = [
        _row(trading_date=special.session_date, open_time=value)
        for value in (time(9, 0), time(9, 15), time(9, 30))
    ]
    report = detect_candle_gaps(
        _normalize(rows).accepted,
        instrument=SPOT,
        session_window=window,
        reference_at=window.close_at,
    )

    assert report.status is CoverageStatus.COMPLETE
    assert len(report.expected_timestamps) == 3


def test_persistence_uses_existing_repository_and_is_idempotent(repo):
    candles = _normalize([_row(), _row(open_time=time(9, 30))]).accepted

    first = persist_normalized_candles(repo, candles)
    second = persist_normalized_candles(repo, candles)

    assert first == (2, 0)
    assert second == (0, 2)
    assert len(
        repo.spot_candles_between(
            SPOT.instrument_token,
            start_at=datetime(2030, 1, 7, 3, 45, tzinfo=UTC),
            end_at=datetime(2030, 1, 7, 4, 0, tzinfo=UTC),
        )
    ) == 2


def test_complete_historical_recovery_persists_all_expected_rows(repo):
    window = _recovery_window()
    rows = _all_window_rows(window)
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[_batch(rows, window=window)],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.COMPLETE
    assert result.persisted_count == 3
    assert result.reports[0].status is CoverageStatus.COMPLETE
    assert len(
        repo.spot_candles_between(
            SPOT.instrument_token,
            start_at=window.open_at,
            end_at=window.close_at,
        )
    ) == 3


def test_partial_recovery_reports_gap_and_never_fabricates_rows(repo):
    window = _recovery_window()
    rows = _all_window_rows(window)[:2]
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[_batch(rows, window=window)],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.PARTIAL
    assert result.persisted_count == 2
    assert len(result.reports[0].missing_timestamps) == 1
    assert len(
        repo.spot_candles_between(
            SPOT.instrument_token,
            start_at=window.open_at,
            end_at=window.close_at,
        )
    ) == 2


def test_recovery_with_no_returned_data_is_unavailable(repo):
    window = _recovery_window()
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.UNAVAILABLE
    assert result.persisted_count == 0


def test_recovery_with_explicit_provider_unavailable_error_is_unavailable(repo):
    window = _recovery_window()
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[MarketDataUnavailableError("synthetic provider unavailable")],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.UNAVAILABLE
    assert "synthetic provider unavailable" in result.errors[0]


def test_recovery_rejects_batch_with_a_different_spot_instrument(repo):
    window = _recovery_window()
    other_spot = replace(SPOT, instrument_token=54321)
    rows = _all_window_rows(window)
    batch = HistoricalCandleBatch(
        instrument=other_spot,
        interval="15minute",
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        fetched_at=window.close_at + timedelta(minutes=5),
        source="synthetic-historical",
        candles=tuple(rows),
    )
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[batch],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.INVALID_INSTRUMENT
    assert repo.spot_candles_between(
        SPOT.instrument_token,
        start_at=window.open_at,
        end_at=window.close_at,
    ) == ()


def test_recovery_conflicting_batch_is_not_persisted(repo):
    window = _recovery_window()
    rows = _all_window_rows(window)
    rows.extend([_row(open_time=time(9, 15), close=100.5)])
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[_batch(rows, window=window)],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )

    assert result.status is RecoveryStatus.CONFLICTING
    assert result.persisted_count == 2
    assert result.reports[0].conflicting_timestamps
    assert len(
        repo.spot_candles_between(
            SPOT.instrument_token,
            start_at=window.open_at,
            end_at=window.close_at,
        )
    ) == 2


def test_existing_verified_candle_is_preserved_when_recovery_conflicts(repo):
    window = _recovery_window()
    first = _normalize([_row(open_time=time(9, 15))]).accepted[0]
    repo.persist_candle(first.to_persistence_model())
    changed = _row(open_time=time(9, 15), close=100.5)
    result = recover_historical_spot_candles(
        repo,
        SPOT,
        requested_start_at=window.open_at,
        requested_end_at=expected_candle_openings(window)[-1],
        batches=[_batch([changed, *_all_window_rows(window)[1:]], window=window)],
        session_windows=[window],
        reference_at=window.close_at + timedelta(minutes=5),
    )
    stored = repo.spot_candles_between(
        SPOT.instrument_token, start_at=window.open_at, end_at=window.close_at
    )

    assert result.status is RecoveryStatus.CONFLICTING
    assert stored[0].close == first.close


def test_repeated_recovery_is_idempotent_and_does_not_change_session_state(repo):
    window = _recovery_window()
    batch = _batch(_all_window_rows(window), window=window)
    arguments = {
        "requested_start_at": window.open_at,
        "requested_end_at": expected_candle_openings(window)[-1],
        "batches": [batch],
        "session_windows": [window],
        "reference_at": window.close_at + timedelta(minutes=5),
    }

    first = recover_historical_spot_candles(repo, SPOT, **arguments)
    second = recover_historical_spot_candles(repo, SPOT, **arguments)

    assert first.status is RecoveryStatus.COMPLETE
    assert second.status is RecoveryStatus.COMPLETE
    assert second.persisted_count == 0
    assert second.already_present_count == 3
    assert repo.status(date(2030, 1, 7)).session is None


def test_wrong_futures_instrument_is_rejected_before_repository_access(repo):
    futures = FuturesInstrument(
        exchange="NFO",
        segment="NFO-FUT",
        instrument_type="FUT",
        tradingsymbol="SYNTHETIC-FUT",
        instrument_token=98765,
        underlying_identity="NIFTY",
        expiry=date(2030, 1, 31),
        lot_size=1,
        contract_cycle="MONTHLY",
    )
    result = recover_historical_spot_candles(
        repo,
        futures,
        requested_start_at=datetime(2030, 1, 7, 3, 45, tzinfo=UTC),
        requested_end_at=datetime(2030, 1, 7, 4, 30, tzinfo=UTC),
        batches=[],
        session_windows=[],
        reference_at=datetime(2030, 1, 7, 5, 0, tzinfo=UTC),
    )

    assert result.status is RecoveryStatus.INVALID_INSTRUMENT
