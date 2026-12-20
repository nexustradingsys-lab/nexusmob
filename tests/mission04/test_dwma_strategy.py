from datetime import datetime, timedelta, timezone
import importlib
import os
from pathlib import Path

import pandas as pd
import pytest

from app.mission04.candle_engine import NormalizedSpotCandle
from app.mission04.dwma_strategy import (
    DWMA_LENGTH,
    StrategyDataError,
    dwma,
    prepare_strategy_input,
    to_heikin_ashi,
    wma,
)


UTC = timezone.utc
TRADING_DATE_UTC = datetime(2032, 5, 4, 3, 45, tzinfo=UTC)


def _candle(
    index: int,
    *,
    open_: float = 100.0,
    high: float = 103.0,
    low: float = 98.0,
    close: float = 101.0,
) -> NormalizedSpotCandle:
    opened = TRADING_DATE_UTC + timedelta(minutes=15 * index)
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
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=1.0,
        source_timestamp=None,
        received_at=closed,
        data_source="synthetic",
        payload_fingerprint=f"synthetic-{index}",
    )


@pytest.fixture
def canonical_indicators(monkeypatch):
    configured_root = os.getenv("KITE_SCANNER_SOURCE_PATH")
    source_root = (
        Path(configured_root).expanduser().resolve()
        if configured_root
        else Path(__file__).resolve().parents[2].parent / "kite-scanner"
    )
    module_path = source_root / "kite_scanner" / "indicators.py"
    assert module_path.is_file(), "Canonical scanner checkout is required for parity tests."
    monkeypatch.syspath_prepend(str(source_root))
    monkeypatch.setenv("KITE_SCANNER_LOAD_DOTENV", "0")
    return importlib.import_module("kite_scanner.indicators")


def _assert_series_parity(actual, expected):
    assert len(actual) == len(expected)
    for actual_value, expected_value in zip(actual, expected, strict=True):
        if pd.isna(expected_value):
            assert actual_value is None
        else:
            assert actual_value == pytest.approx(float(expected_value), rel=1e-12, abs=1e-12)


def test_wma_uses_increasing_linear_weights_and_full_window_warmup():
    assert wma([1.0, 2.0, 3.0, 4.0], 4) == (None, None, None, 3.0)
    assert wma([1.0, 2.0, 3.0, 4.0], 4)[-1] == pytest.approx(
        (1 * 1 + 2 * 2 + 3 * 3 + 4 * 4) / 10
    )


def test_dwma_uses_nested_wma_and_first_valid_dwma10_is_source_value_19():
    values = tuple(float(value) for value in range(1, 25))
    first_wma = wma(values, DWMA_LENGTH)
    expected = wma(first_wma, DWMA_LENGTH)
    actual = dwma(values)

    assert actual == expected
    assert actual[:18] == (None,) * 18
    assert actual[18] is not None
    assert all(value is None for value in dwma(values[:18]))


def test_wma_and_dwma_match_canonical_rolling_implementations(canonical_indicators):
    values = [float(index * 3 + 2) for index in range(35)]
    values[13] = float("nan")
    values[27] = float("nan")
    series = pd.Series(values, dtype="float64")

    _assert_series_parity(wma(values, 10), canonical_indicators.wma(series, 10).tolist())
    _assert_series_parity(dwma(values, 10), canonical_indicators.dwma(series, 10).tolist())


def test_dwma_handles_constant_increasing_decreasing_and_missing_values():
    constant = dwma([42.0] * 30)
    increasing = dwma([float(value) for value in range(1, 40)])
    decreasing = dwma([float(value) for value in range(40, 1, -1)])
    missing_input = [float(value) for value in range(50)]
    missing_input[20] = float("nan")
    missing = dwma(missing_input)

    assert all(value == pytest.approx(42.0) for value in constant[18:])
    assert increasing[18] < increasing[-1]
    assert decreasing[18] > decreasing[-1]
    assert all(value is None for value in missing[20:39])
    assert missing[39] is not None
    assert dwma([float(value) for value in range(1, 25)]) == dwma(
        [float(value) for value in range(1, 25)]
    )


def test_wma_rejects_invalid_lengths_and_infinite_values():
    with pytest.raises(ValueError, match="positive integer"):
        wma([1.0, 2.0], 0)
    with pytest.raises(StrategyDataError, match="not finite"):
        wma([1.0, float("inf")], 2)


def test_heikin_ashi_first_and_subsequent_candles_preserve_regular_ohlc():
    regular = (
        _candle(0, open_=100.0, high=104.0, low=98.0, close=101.0),
        _candle(1, open_=101.0, high=106.0, low=100.0, close=103.0),
    )
    before = tuple((item.open, item.high, item.low, item.close) for item in regular)

    result = to_heikin_ashi(regular)

    assert result[0].open == pytest.approx((100.0 + 101.0) / 2)
    assert result[0].close == pytest.approx((100.0 + 104.0 + 98.0 + 101.0) / 4)
    assert result[1].open == pytest.approx((result[0].open + result[0].close) / 2)
    assert result[1].close == pytest.approx((101.0 + 106.0 + 100.0 + 103.0) / 4)
    assert result[1].high == 106.0
    assert result[1].low == 100.0
    assert tuple((item.open, item.high, item.low, item.close) for item in regular) == before
    assert [item.candle_open_at for item in result] == [
        item.candle_open_at for item in regular
    ]
    assert all(item.instrument_token == 256265 for item in result)


def test_heikin_ashi_matches_canonical_implementation(canonical_indicators):
    regular = (
        _candle(0, open_=100.0, high=104.0, low=98.0, close=101.0),
        _candle(1, open_=101.0, high=106.0, low=100.0, close=103.0),
        _candle(2, open_=103.0, high=105.0, low=99.0, close=100.0),
    )
    raw = pd.DataFrame(
        {
            "date": [item.candle_open_at for item in regular],
            "open": [item.open for item in regular],
            "high": [item.high for item in regular],
            "low": [item.low for item in regular],
            "close": [item.close for item in regular],
        }
    )

    actual = to_heikin_ashi(regular)
    expected = canonical_indicators.to_heikin_ashi(raw)

    for field in ("open", "high", "low", "close"):
        assert [getattr(item, field) for item in actual] == pytest.approx(
            expected[field].tolist(), rel=1e-12, abs=1e-12
        )


def test_strategy_preparation_uses_only_completed_normalized_spot_candles():
    regular = tuple(_candle(index) for index in range(20))
    prepared = prepare_strategy_input(
        regular,
        reference_at=regular[-1].candle_close_at,
    )

    assert prepared.regular_candles is regular
    assert len(prepared.heikin_ashi_candles) == len(regular)
    assert len(prepared.dwma_values) == len(regular)
    assert prepared.dwma_values[:18] == (None,) * 18
    assert prepared.dwma_values[18] is not None

    with pytest.raises(StrategyDataError, match="incomplete"):
        prepare_strategy_input(
            regular,
            reference_at=regular[-1].candle_open_at,
        )


def test_strategy_preparation_rejects_duplicate_out_of_order_and_naive_time():
    first, second = _candle(0), _candle(1)
    with pytest.raises(StrategyDataError, match="duplicate"):
        prepare_strategy_input((first, first), reference_at=second.candle_close_at)
    with pytest.raises(StrategyDataError, match="out-of-order"):
        prepare_strategy_input((second, first), reference_at=second.candle_close_at)
    with pytest.raises(StrategyDataError, match="timezone-aware"):
        prepare_strategy_input((first,), reference_at=datetime(2032, 5, 4, 4, 0))
