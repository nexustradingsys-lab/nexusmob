from datetime import datetime
import json
from pathlib import Path
import threading
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.zerodha import KiteAuthenticationError
from app.daily_scanner.adapter import (
    DAILY_STOCK_FILE,
    DailyScannerAuthenticationError,
    daily_market_status,
    classify_daily_setup,
    load_daily_symbols,
    qualify_daily_confirmation,
    run_authenticated_daily_scan,
    select_completed_daily_candles,
)
from app.daily_scanner.service import (
    DailyScannerService,
    DailyScannerRunNotFoundError,
)
from app.intraday_scanner.settings import ScannerPaths
from app.routes.daily_scanner import router


IST = ZoneInfo("Asia/Kolkata")
OPEN_TIME = datetime(2026, 11, 26, 16, 0, tzinfo=IST)


class FakeAuth:
    def __init__(self, *, expired=False):
        self.expired = expired
        self.client = object()

    def create_kite_client(self, *, verify_profile):
        assert verify_profile is True
        if self.expired:
            raise KiteAuthenticationError("secret-token must not be returned")
        return self.client


def _wait_for(service, run_id):
    import time
    for _ in range(100):
        try:
            record = service.get_run(run_id)
            if record["status"] != "RUNNING":
                return record
        except DailyScannerRunNotFoundError:
            pass
        time.sleep(0.01)
    pytest.fail("Daily scanner worker did not finish.")


def test_daily_scanner_uses_its_separate_stock_universe():
    from app.daily_scanner.adapter import _load_daily_scanner_package

    raw_symbols = json.loads(DAILY_STOCK_FILE.read_text(encoding="utf-8"))
    daily_symbols = load_daily_symbols()
    _, implementation, _ = _load_daily_scanner_package()
    canonical = implementation.load_symbols()

    assert len(raw_symbols) == 2186
    assert len(daily_symbols) == 2185
    assert len(set(daily_symbols)) == 2185
    assert daily_symbols.count("NZDUSD") == 1
    assert len(canonical) == 210
    assert len(set(canonical)) == 210


def test_daily_scanner_rejects_missing_or_invalid_separate_stock_universe(
    monkeypatch,
    tmp_path,
):
    from app.daily_scanner import adapter

    stock_file = tmp_path / "stocks.json"
    monkeypatch.setattr(adapter, "DAILY_STOCK_FILE", stock_file)
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()

    stock_file.write_text('{"symbols":["AAA"]}', encoding="utf-8")
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()

    stock_file.write_text('["AAA", " "]', encoding="utf-8")
    with pytest.raises(adapter.DailyScannerIntegrationError):
        load_daily_symbols()


def test_daily_market_status_is_informational_and_reflects_exchange_hours():
    during = daily_market_status(datetime(2026, 11, 26, 10, 0, tzinfo=IST))
    before = daily_market_status(datetime(2026, 11, 26, 9, 14, tzinfo=IST))
    after = daily_market_status(OPEN_TIME)
    weekend = daily_market_status(datetime(2026, 11, 29, 16, 0, tzinfo=IST))
    assert during["open"] is True
    assert before["open"] is False
    assert after["open"] is False
    assert weekend["open"] is False


def _daily_candles(dates):
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates),
            "open": [100.0] * len(dates),
            "high": [102.0] * len(dates),
            "low": [98.0] * len(dates),
            "close": [101.0] * len(dates),
        }
    )


@pytest.mark.parametrize(
    ("now", "dates", "expected"),
    [
        (
            datetime(2026, 11, 24, 10, 0, tzinfo=IST),
            ["2026-11-20", "2026-11-23", "2026-11-24"],
            ["2026-11-20", "2026-11-23"],
        ),
        (
            datetime(2026, 11, 24, 16, 0, tzinfo=IST),
            ["2026-11-20", "2026-11-23", "2026-11-24"],
            ["2026-11-23", "2026-11-24"],
        ),
        (
            datetime(2026, 11, 28, 12, 0, tzinfo=IST),
            ["2026-11-26", "2026-11-27"],
            ["2026-11-26", "2026-11-27"],
        ),
        (
            datetime(2026, 11, 30, 8, 0, tzinfo=IST),
            ["2026-11-26", "2026-11-27"],
            ["2026-11-26", "2026-11-27"],
        ),
        (
            datetime(2026, 11, 25, 16, 0, tzinfo=IST),
            ["2026-11-23", "2026-11-24"],
            ["2026-11-23", "2026-11-24"],
        ),
    ],
)
def test_completed_daily_candle_selection_uses_latest_sessions(now, dates, expected):
    candles = _daily_candles(dates)

    selected = select_completed_daily_candles(candles, now)

    assert selected["date"].dt.strftime("%Y-%m-%d").tail(2).tolist() == expected


def test_completed_daily_candle_selection_excludes_unconfirmed_and_future_rows():
    candles = _daily_candles([
        "2026-11-20",
        "2026-11-24",
        "2026-11-25",
    ])
    now = datetime(2026, 11, 24, 15, 29, tzinfo=IST)

    selected = select_completed_daily_candles(candles, now)

    assert selected["date"].dt.strftime("%Y-%m-%d").tolist() == ["2026-11-20"]


def test_completed_daily_candle_selection_excludes_future_timestamp_on_current_date():
    candles = _daily_candles(["2026-11-24"])
    candles["date"] = pd.Series(
        [pd.Timestamp("2026-11-24 17:00", tz=IST)],
        dtype="object",
    )

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )

    assert selected.empty


def test_completed_daily_candle_selection_normalizes_timestamps_to_ist():
    candles = _daily_candles(["2026-11-24"])
    candles["date"] = pd.Series(
        [pd.Timestamp("2026-11-23 19:00", tz="UTC")],
        dtype="object",
    )

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
    )

    assert selected.empty


def test_completed_daily_candle_selection_handles_empty_and_invalid_history():
    empty = select_completed_daily_candles(
        pd.DataFrame(),
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )
    invalid = _daily_candles(["2026-11-23"])
    invalid.loc[0, "close"] = float("nan")

    selected = select_completed_daily_candles(
        invalid,
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
    )

    assert empty.empty
    assert selected.empty


def test_completed_daily_candles_are_sorted_before_heikin_ashi_calculation():
    candles = _daily_candles(["2026-11-24", "2026-11-23", "2026-11-20"])
    candles["open"] = [30.0, 20.0, 10.0]
    candles["close"] = [31.0, 21.0, 11.0]

    selected = select_completed_daily_candles(
        candles,
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
    )
    from importlib import import_module
    from app.daily_scanner.adapter import _load_daily_scanner_package

    _, implementation, _ = _load_daily_scanner_package()
    indicators = import_module("kite_scanner.indicators")
    ha = indicators.to_heikin_ashi(selected)

    assert selected["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2026-11-20",
        "2026-11-23",
    ]
    assert ha["open"].iloc[1] == (ha["open"].iloc[0] + ha["close"].iloc[0]) / 2
    assert implementation.classify_setup(selected) == (None, None)


def test_daily_adapter_filters_current_candle_and_preserves_strategy_history(
    monkeypatch,
    tmp_path,
):
    from importlib import import_module
    from app.daily_scanner.adapter import _load_daily_scanner_package

    package, implementation, _ = _load_daily_scanner_package()
    kite_client_module = import_module("kite_scanner.kite_client")
    dates = pd.bdate_range(end="2026-11-24", periods=51)
    source = _daily_candles(dates)
    calls = {}
    progress_updates = []

    monkeypatch.setattr(implementation, "fetch_daily", lambda kite, token: source.copy())

    def fake_run_daily_scan(kite, *, output_dir, symbols, instruments):
        calls["candle_count"] = kite_client_module.CANDLE_COUNT
        calls["classifier"] = implementation.classify_setup
        calls["candles"] = implementation.fetch_daily(kite, instruments[0]["instrument_token"])
        latest = output_dir / "latest"
        latest.mkdir(parents=True, exist_ok=True)
        (latest / "scan_summary.json").write_text(json.dumps({
            "run_id": "2026-11-24_run_001",
            "scan_date": "2026-11-24",
            "total_universe": len(symbols),
            "successfully_scanned": len(symbols),
            "failed_stocks": 0,
            "total_signals": 1,
        }), encoding="utf-8")
        (output_dir / "history" / "2026-11-24" / "run_001").mkdir(parents=True)
        return [{
            "Symbol": "AAA",
            "Bucket": None,
            "Downtrend candles": 0,
            "Fall percentage": 0.0,
            "Signal date": "2026-11-24",
            "HA Open": 100.0,
            "HA Close": 102.0,
            "DWMA": 101.0,
            "Percentage above MA": 0.99,
            "Body crossover": True,
            "Breakout candle date": "2026-11-23",
            "Breakout HA Open": 99.0,
            "Breakout HA Close": 101.0,
            "Breakout DWMA": 100.0,
            "Confirmation candle date": "2026-11-24",
            "Confirmation candle timestamp": "2026-11-24T00:00:00",
            "Confirmation HA Close": 102.0,
            "Previous breakout candle HA close": 101.0,
            "Confirmation result": True,
        }], [], len(symbols)

    monkeypatch.setattr(package, "run_daily_scan", fake_run_daily_scan)
    provider = type("Provider", (), {"instrument_master": [
        {
            "tradingsymbol": "AAA",
            "exchange": "NSE",
            "segment": "NSE",
            "instrument_type": "EQ",
            "instrument_token": 123,
        },
    ]})()
    original_count = kite_client_module.CANDLE_COUNT
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    result = run_authenticated_daily_scan(
        None,
        provider,
        now=datetime(2026, 11, 24, 10, 0, tzinfo=IST),
        symbols=["AAA"],
        paths=paths,
        kite_client=object(),
        progress_callback=progress_updates.append,
    )

    assert calls["candle_count"] >= original_count + 1
    assert calls["classifier"] is classify_daily_setup
    assert implementation.classify_setup is not classify_daily_setup
    assert len(calls["candles"]) == original_count
    assert calls["candles"]["date"].max() == pd.Timestamp("2026-11-23")
    assert result["summary"]["successfully_scanned"] == 1
    assert kite_client_module.CANDLE_COUNT == original_count
    latest_confirmed = pd.read_csv(
        paths.daily_archives / "latest" / "scan_results_confirmed.csv"
    )
    archived_confirmed = pd.read_csv(
        paths.daily_archives
        / "history"
        / "2026-11-24"
        / "run_001"
        / "scan_results_confirmed.csv"
    )
    assert latest_confirmed.loc[0, "Confirmation candle date"] == "2026-11-24"
    assert latest_confirmed.loc[0, "Previous breakout candle HA close"] == 101.0
    assert archived_confirmed.loc[0, "Confirmation result"]
    assert progress_updates == [
        {"completed_stocks": 0, "total_stocks": 1, "active_symbol": "AAA"},
        {"completed_stocks": 1, "total_stocks": 1, "active_symbol": None},
    ]


def _daily_indicator_pair(
    *,
    setup_open=99.0,
    setup_high=102.0,
    setup_close=101.0,
    setup_ma=100.0,
    confirmation_close=103.0,
    confirmation_ma=101.0,
):
    return pd.DataFrame([
        {
            "date": pd.Timestamp("2026-11-26"),
            "open": setup_open,
            "high": setup_high,
            "low": 98.0,
            "close": setup_close,
            "ma": setup_ma,
        },
        {
            "date": pd.Timestamp("2026-11-27"),
            "open": 101.0,
            "high": max(confirmation_close, 104.0),
            "low": 100.0,
            "close": confirmation_close,
            "ma": confirmation_ma,
        },
    ])


def test_daily_two_candle_confirmation_accepts_strict_close_above_breakout_high():
    signal = qualify_daily_confirmation(_daily_indicator_pair())

    assert signal is not None
    assert signal["Breakout candle date"] == "2026-11-26"
    assert signal["Confirmation candle date"] == "2026-11-27"
    assert signal["Confirmation HA Close"] == 103.0
    assert signal["Previous breakout candle HA close"] == 101.0
    assert signal["Confirmation result"] is True


@pytest.mark.parametrize("confirmation_close", [101.0, 102.0])
def test_daily_two_candle_confirmation_rejects_close_at_or_below_breakout_high(
    confirmation_close,
):
    signal = qualify_daily_confirmation(
        _daily_indicator_pair(confirmation_close=confirmation_close)
    )

    assert signal is None


def test_daily_confirmation_compares_to_breakout_high_not_only_breakout_close():
    signal = qualify_daily_confirmation(
        _daily_indicator_pair(confirmation_close=101.5)
    )

    assert signal is None


def test_daily_confirmation_needs_valid_dwma_but_no_second_crossover():
    signal = qualify_daily_confirmation(
        _daily_indicator_pair(confirmation_ma=105.0)
    )

    assert signal is not None


def test_daily_two_candle_pattern_requires_breakout_body_crossover():
    no_body_cross = _daily_indicator_pair(setup_open=100.0)
    wick_only_cross = _daily_indicator_pair(setup_open=101.0, setup_close=99.0)

    assert qualify_daily_confirmation(no_body_cross) is None
    assert qualify_daily_confirmation(wick_only_cross) is None


def test_daily_confirmation_must_follow_the_breakout_chronologically():
    frame = _daily_indicator_pair()
    frame.loc[0, ["open", "high", "close", "ma"]] = [101.0, 104.0, 103.0, 100.0]
    frame.loc[1, ["open", "high", "close", "ma"]] = [99.0, 102.0, 101.0, 100.0]

    assert qualify_daily_confirmation(frame) is None


def test_daily_confirmation_requires_adjacent_candles_to_form_the_pattern():
    frame = pd.concat(
        [
            _daily_indicator_pair().iloc[[0]],
            pd.DataFrame([{
                "date": pd.Timestamp("2026-11-27"),
                "open": 101.0,
                "high": 103.0,
                "low": 100.0,
                "close": 101.0,
                "ma": 100.0,
            }]),
            pd.DataFrame([{
                "date": pd.Timestamp("2026-11-30"),
                "open": 101.0,
                "high": 104.0,
                "low": 100.0,
                "close": 103.0,
                "ma": 101.0,
            }]),
        ],
        ignore_index=True,
    )

    assert qualify_daily_confirmation(frame) is None


def test_incomplete_daily_confirmation_is_excluded_before_qualification():
    raw = _daily_candles(["2026-11-26", "2026-11-27"])
    selected = select_completed_daily_candles(
        raw,
        datetime(2026, 11, 27, 12, 0, tzinfo=IST),
    )
    import importlib
    indicators = importlib.import_module("kite_scanner.indicators")
    ha = indicators.to_heikin_ashi(selected)
    ha["ma"] = pd.Series([100.0] * len(ha))

    assert len(selected) == 1
    assert qualify_daily_confirmation(ha) is None


def test_latest_completed_pair_must_qualify_even_if_earlier_pair_did():
    earlier_valid = _daily_indicator_pair()
    latest_neutral = pd.DataFrame([
        {
            "date": pd.Timestamp("2026-11-28"),
            "open": 101.0,
            "high": 104.0,
            "low": 100.0,
            "close": 103.0,
            "ma": 100.0,
        },
        {
            "date": pd.Timestamp("2026-11-30"),
            "open": 102.0,
            "high": 105.0,
            "low": 101.0,
            "close": 104.0,
            "ma": 100.0,
        },
    ])

    assert qualify_daily_confirmation(earlier_valid) is not None
    assert qualify_daily_confirmation(latest_neutral) is None


def test_daily_signal_uses_full_historical_dwma_context_without_streak_gate(monkeypatch):
    import importlib

    indicators = importlib.import_module("kite_scanner.indicators")
    raw = _daily_candles(pd.bdate_range(end="2026-11-27", periods=50))
    ha = pd.DataFrame({
        "date": raw["date"],
        "open": [101.0] * len(raw),
        "high": [104.0] * len(raw),
        "low": [98.0] * len(raw),
        "close": [101.0] * 48 + [101.0, 103.0],
    })
    ha.loc[len(ha) - 2, ["open", "high", "close"]] = [99.0, 102.0, 101.0]
    ha.loc[len(ha) - 1, ["open", "high", "close"]] = [101.0, 104.0, 103.0]
    dwma_input_lengths = []

    monkeypatch.setattr(indicators, "to_heikin_ashi", lambda _: ha.copy())

    def fake_dwma(values, length):
        dwma_input_lengths.append(len(values))
        return pd.Series([100.0] * len(values), index=values.index)

    monkeypatch.setattr(indicators, "dwma", fake_dwma)

    signal, near_miss = classify_daily_setup(raw)

    assert signal is not None
    assert near_miss is None
    assert dwma_input_lengths == [50]
    assert signal["Breakout candle date"] == raw["date"].iloc[-2].date().isoformat()
    assert signal["Confirmation candle date"] == raw["date"].iloc[-1].date().isoformat()
    assert signal["Downtrend candles"] == 0
    assert signal["Bucket"] is None


@pytest.mark.parametrize(
    ("confirmation_close", "setup_open", "daily_expected", "intraday_expected"),
    [
        (103.0, 99.0, True, True),
        (102.0, 99.0, False, True),
        (103.0, 100.0, False, False),
    ],
)
def test_daily_close_and_intraday_wick_qualification_are_independent(
    monkeypatch,
    confirmation_close,
    setup_open,
    daily_expected,
    intraday_expected,
):
    import importlib

    intraday = importlib.import_module("kite_scanner.intraday_scanner")
    daily = _daily_indicator_pair(
        setup_open=setup_open,
        confirmation_close=confirmation_close,
    )
    intraday_ha = daily.copy()
    intraday_ha["date"] = pd.to_datetime([
        "2026-11-27 09:30:00+05:30",
        "2026-11-27 09:45:00+05:30",
    ])
    monkeypatch.setattr(intraday, "to_heikin_ashi", lambda _: intraday_ha.copy())
    monkeypatch.setattr(
        intraday,
        "dwma",
        lambda values, _: intraday_ha["ma"].reset_index(drop=True),
    )

    daily_qualifies = qualify_daily_confirmation(daily) is not None
    intraday_raw = _daily_candles(intraday_ha["date"])
    intraday_signals, _ = intraday.calculate_intraday_signals(
        intraday_raw,
        "2026-11-27",
    )

    assert daily_qualifies is daily_expected
    assert bool(intraday_signals) is intraday_expected


def test_daily_confirmation_report_includes_all_confirmed_pairs_and_details(tmp_path):
    from app.daily_scanner.adapter import _write_confirmed_signal_report

    report = {
        "Symbol": "AAA",
        "Bucket": None,
        "Downtrend candles": 0,
        "Fall percentage": 0.0,
        "Signal date": "2026-11-27",
        "HA Open": 101.0,
        "HA Close": 103.0,
        "DWMA": 101.0,
        "Percentage above MA": 1.98,
        "Body crossover": True,
        "Breakout candle date": "2026-11-26",
        "Breakout HA Open": 99.0,
        "Breakout HA Close": 101.0,
        "Breakout DWMA": 100.0,
        "Confirmation candle date": "2026-11-27",
        "Confirmation candle timestamp": "2026-11-27T00:00:00",
        "Confirmation HA Close": 103.0,
        "Previous breakout candle HA close": 101.0,
        "Confirmation result": True,
    }
    archive_run = tmp_path / "history" / "2026-11-27" / "run_001"
    archive_run.mkdir(parents=True)

    _write_confirmed_signal_report(
        tmp_path,
        [report],
        {"run_id": "2026-11-27_run_001"},
    )

    latest = pd.read_csv(tmp_path / "latest" / "scan_results_confirmed.csv")
    archived = pd.read_csv(archive_run / "scan_results_confirmed.csv")
    assert latest.loc[0, "Symbol"] == "AAA"
    assert latest.loc[0, "Breakout candle date"] == "2026-11-26"
    assert latest.loc[0, "Confirmation candle date"] == "2026-11-27"
    assert latest.loc[0, "Confirmation candle timestamp"] == "2026-11-27T00:00:00+05:30"
    assert latest.loc[0, "Confirmation HA Close"] == 103.0
    assert latest.loc[0, "Previous breakout candle HA close"] == 101.0
    assert archived.loc[0, "Confirmation result"]


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2026-11-27T00:00:00", "2026-11-27T00:00:00+05:30"),
        ("2026-11-26T18:30:00Z", "2026-11-27T00:00:00+05:30"),
        ("2026-11-27T00:00:00+05:30", "2026-11-27T00:00:00+05:30"),
    ],
)
def test_daily_report_formats_confirmation_timestamp_in_ist(tmp_path, timestamp, expected):
    from app.daily_scanner.adapter import _write_confirmed_signal_report

    source = {"Symbol": "AAA", "Confirmation candle timestamp": timestamp}
    _write_confirmed_signal_report(tmp_path, [source], {})

    report = pd.read_csv(tmp_path / "scan_results_confirmed.csv")
    assert report.loc[0, "Confirmation candle timestamp"] == expected
    assert source["Confirmation candle timestamp"] == timestamp


def test_daily_service_executes_separately_and_archives_expected_fields(tmp_path):
    seen = {}

    def fake_runner(
        auth,
        provider,
        *,
        now,
        symbols,
        paths,
        output_dir,
        kite_client,
        progress_callback,
    ):
        seen["symbols"] = symbols
        seen["output_dir"] = output_dir
        seen["progress_callback"] = callable(progress_callback)
        progress_callback({
            "completed_stocks": 1,
            "total_stocks": len(symbols),
            "active_symbol": "AAA",
        })
        latest = output_dir / "latest"
        latest.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{
            "Symbol": "AAA",
            "Bucket": "short_7_9",
            "Downtrend candles": 3,
            "Fall percentage": 12.5,
            "Signal date": "2026-11-26",
            "HA Open": 98.0,
            "HA Close": 101.0,
            "DWMA": 100.0,
            "Percentage above MA": 1.0,
            "Body crossover": True,
        }]).to_csv(latest / "scan_results_short_7_9.csv", index=False)
        pd.DataFrame(columns=["Symbol"]).to_csv(latest / "scan_results_medium_10_15.csv", index=False)
        pd.DataFrame(columns=["Symbol"]).to_csv(latest / "scan_results_long_16_plus.csv", index=False)
        pd.DataFrame([{
            "Symbol": "AAA",
            "Bucket": "short_7_9",
            "Signal date": "2026-11-27",
            "Breakout candle date": "2026-11-26",
            "Breakout HA Open": 99.0,
            "Breakout HA Close": 101.0,
            "Breakout DWMA": 100.0,
            "Confirmation candle date": "2026-11-27",
            "Confirmation HA Close": 103.0,
            "Previous breakout candle HA close": 101.0,
            "Confirmation result": True,
        }]).to_csv(latest / "scan_results_confirmed.csv", index=False)
        pd.DataFrame([{
            "symbol": "BBB",
            "company_name": "Beta Company",
            "downtrend_candles": 2,
            "fall_pct": 8.1,
            "signal_date": "2026-11-26",
            "ha_open": 49.0,
            "ha_close": 50.0,
            "dwma": 51.0,
            "pct_above_ma": -2.0,
        }]).to_csv(latest / "scan_near_misses.csv", index=False)
        pd.DataFrame(columns=["Symbol", "Failure reason"]).to_csv(latest / "scan_failures.csv", index=False)
        summary = {
            "run_id": "2026-11-26_run_001",
            "scan_date": "2026-11-26",
            "scan_completed_at": "2026-11-26T16:05:00+05:30",
            "total_universe": len(symbols),
            "successfully_scanned": len(symbols),
            "failed_stocks": 0,
            "total_signals": 1,
            "near_miss_count": 1,
        }
        (latest / "scan_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        return {"executed": True, "summary": summary, "status": {"open": True}}

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: OPEN_TIME)
    provider = type("Provider", (), {"instrument_master": [
        {"tradingsymbol": "AAA", "exchange": "NSE", "segment": "NSE", "instrument_type": "EQ"},
    ]})()
    started = service.start(FakeAuth(), provider, now=OPEN_TIME)
    record = _wait_for(service, started["run_id"])

    assert record["status"] == "COMPLETED"
    assert record["archive_run_id"] == "2026-11-26_run_001"
    assert record["signals"][0]["Symbol"] == "AAA"
    assert record["signals"][0]["Breakout candle date"] == "2026-11-26"
    assert record["signals"][0]["Confirmation result"] is True
    assert record["near_misses"][0]["symbol"] == "BBB"
    assert seen["symbols"] == load_daily_symbols()
    assert len(seen["symbols"]) == 2185
    assert seen["output_dir"] == paths.daily_archives
    assert seen["progress_callback"] is True
    assert paths.daily_archives != paths.intraday_archives
    assert service.lock_path != paths.run_state / "scanner.lock"
    assert service.history(limit=20, offset=0)["total"] == 1


def test_daily_service_persists_progress_while_a_run_is_active(tmp_path):
    progress_published = threading.Event()
    allow_completion = threading.Event()

    def fake_runner(
        auth,
        provider,
        *,
        now,
        symbols,
        paths,
        output_dir,
        kite_client,
        progress_callback,
    ):
        progress_callback({
            "completed_stocks": 27,
            "total_stocks": len(symbols),
            "active_symbol": "TCS",
        })
        progress_published.set()
        if not allow_completion.wait(timeout=5):
            raise RuntimeError("test did not release the daily scan worker")
        return {
            "summary": {
                "run_id": "daily-progress-run",
                "scan_completed_at": now.isoformat(),
                "total_universe": len(symbols),
                "successfully_scanned": len(symbols),
                "failed_stocks": 0,
                "total_signals": 0,
                "near_miss_count": 0,
            }
        }

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: OPEN_TIME)
    provider = type("Provider", (), {"instrument_master": []})()
    started = service.start(FakeAuth(), provider, now=OPEN_TIME)
    try:
        assert progress_published.wait(timeout=2)
        status = service.status()
        assert status["progress"] == {
            "completed_stocks": 27,
            "total_stocks": 2185,
            "active_symbol": "TCS",
        }
    finally:
        allow_completion.set()
    assert _wait_for(service, started["run_id"])["status"] == "COMPLETED"


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 11, 24, 10, 0, tzinfo=IST),
        datetime(2026, 11, 24, 16, 0, tzinfo=IST),
        datetime(2026, 11, 28, 12, 0, tzinfo=IST),
    ],
)
def test_daily_service_allows_scans_during_and_outside_market_hours(tmp_path, now):
    calls = []

    def fake_runner(*args, **kwargs):
        calls.append(kwargs["now"])
        return {
            "summary": {
                "run_id": "daily-run",
                "scan_completed_at": now.isoformat(),
                "total_universe": 0,
                "successfully_scanned": 0,
                "failed_stocks": 0,
                "total_signals": 0,
                "near_miss_count": 0,
            }
        }

    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    provider = type("Provider", (), {"instrument_master": []})()
    service = DailyScannerService(paths, scan_runner=fake_runner, clock=lambda: now)
    started = service.start(FakeAuth(), provider, now=now)
    record = _wait_for(service, started["run_id"])

    assert started["status"] == "RUNNING"
    assert record["status"] == "COMPLETED"
    assert len(calls) == 1


def test_daily_service_still_requires_a_valid_kite_session(tmp_path):
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    provider = type("Provider", (), {"instrument_master": []})()
    service = DailyScannerService(paths, scan_runner=lambda *args, **kwargs: {}, clock=lambda: OPEN_TIME)
    with pytest.raises(DailyScannerAuthenticationError):
        service.start(FakeAuth(expired=True), provider, now=OPEN_TIME)


def test_daily_routes_require_private_client_and_support_status(monkeypatch, tmp_path):
    monkeypatch.setenv("TAILSCALE_SERVE_PROXY_IPS", "100.77.238.66")
    app = FastAPI()
    app.include_router(router)
    paths = ScannerPaths.from_env(tmp_path / "analysis", {})
    app.state.daily_scanner_service = DailyScannerService(
        paths,
        scan_runner=lambda *args, **kwargs: {},
        clock=lambda: OPEN_TIME,
    )

    with TestClient(app, client=("100.77.238.66", 50000)) as trusted:
        status = trusted.get("/api/daily-scanner/status")
        history = trusted.get("/api/daily-scanner/history")
        analytics = trusted.get("/api/daily-scanner/analytics")
    assert status.status_code == 200
    assert history.status_code == 200
    assert analytics.status_code == 200

    with TestClient(app, client=("100.77.238.67", 50000)) as unlisted:
        response = unlisted.get(
            "/api/daily-scanner/status",
            headers={
                "X-Forwarded-For": "127.0.0.1",
                "X-Real-IP": "127.0.0.1",
                "Forwarded": "for=127.0.0.1",
            },
        )
    assert response.status_code == 403


def test_mobile_page_contains_daily_mission_and_explicit_scan_ui():
    from app.routes.mobile import MOBILE_HTML

    assert "MISSION 03" in MOBILE_HTML
    assert "DAILY SCANNER" in MOBILE_HTML
    assert 'id="daily-screen"' in MOBILE_HTML
    assert 'id="daily-scanner-run" type="button">RUN DAILY SCAN</button>' in MOBILE_HTML
    assert "Daily scans use completed candles and can run during or outside NSE market hours." in MOBILE_HTML
    assert "nexus:daily-open" in MOBILE_HTML
