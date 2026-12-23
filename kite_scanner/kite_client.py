import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from kiteconnect import KiteConnect

from .config import (
    BASE_DIR,
    CANDLE_COUNT,
    EXCHANGE,
    HISTORY_DAYS,
    MAX_RETRIES,
    RETRY_DELAY_SECONDS,
)


def build_token_map(
    kite: KiteConnect,
    instruments: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    instruments = pd.DataFrame(
        instruments if instruments is not None else kite.instruments(EXCHANGE)
    )
    if instruments.empty:
        return {}
    instruments = instruments[
        (instruments["exchange"] == "NSE")
        & (instruments["instrument_type"] == "EQ")
    ]
    return dict(zip(instruments["tradingsymbol"], instruments["instrument_token"]))


def build_instrument_maps(
    kite: KiteConnect,
    instruments: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, int], dict[str, str]]:
    cached_instruments = instruments is not None
    instruments = pd.DataFrame(
        instruments if cached_instruments else kite.instruments(EXCHANGE)
    )
    if instruments.empty:
        return {}, {}
    instruments = instruments[
        (instruments["exchange"] == "NSE")
        & (instruments["instrument_type"] == "EQ")
    ].copy()
    if "segment" in instruments.columns:
        instruments = instruments[instruments["segment"] == "NSE"].copy()
    token_map = dict(zip(instruments["tradingsymbol"], instruments["instrument_token"]))
    name_map = {}
    if "name" in instruments.columns:
        name_map = {
            str(symbol).strip().upper(): str(name).strip()
            for symbol, name in zip(instruments["tradingsymbol"], instruments["name"])
            if str(symbol).strip() and str(name).strip()
        }
    if not cached_instruments:
        cache_path = BASE_DIR / "data" / "nse_instrument_master.csv"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache = instruments[["tradingsymbol", "name"]].copy() if "name" in instruments.columns else pd.DataFrame(
            {"tradingsymbol": instruments["tradingsymbol"], "name": pd.NA}
        )
        cache.columns = ["tradingsymbol", "name"]
        cache.to_csv(cache_path, index=False)
    return token_map, name_map


def fetch_daily(kite: KiteConnect, instrument_token: int) -> pd.DataFrame:
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    from_date = now - timedelta(days=HISTORY_DAYS)

    last_error: Exception | None = None
    candles: list[dict[str, Any]] = []
    for attempt in range(MAX_RETRIES):
        try:
            candles = kite.historical_data(
                instrument_token,
                from_date,
                now,
                "day",
            )
            break
        except Exception as exc:
            last_error = exc
            if attempt + 1 < MAX_RETRIES:
                time.sleep(RETRY_DELAY_SECONDS)

    if not candles:
        if last_error is not None:
            raise last_error
        return pd.DataFrame()

    data = pd.DataFrame(candles)
    dates = pd.to_datetime(data["date"])
    if dates.dt.tz is not None:
        dates = dates.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    data["date"] = dates.dt.normalize()
    data = data.sort_values("date").drop_duplicates("date", keep="last")
    return data.tail(CANDLE_COUNT).reset_index(drop=True)
