from typing import Optional

import numpy as np
import pandas as pd

from .config import BUCKETS, CANDLE_COUNT, MA_LENGTH


def wma(series: pd.Series, length: int) -> pd.Series:
    weights = np.arange(1, length + 1)
    return series.rolling(length).apply(
        lambda values: np.dot(values, weights) / weights.sum(),
        raw=True,
    )


def dwma(series: pd.Series, length: int) -> pd.Series:
    return wma(wma(series, length), length)


def to_heikin_ashi(raw: pd.DataFrame) -> pd.DataFrame:
    ha = pd.DataFrame({"date": raw["date"].values})
    ha_close = (raw["open"] + raw["high"] + raw["low"] + raw["close"]) / 4
    ha_open = np.empty(len(raw))
    ha_open[0] = (raw["open"].iloc[0] + raw["close"].iloc[0]) / 2
    close_values = ha_close.values
    for index in range(1, len(raw)):
        ha_open[index] = (ha_open[index - 1] + close_values[index - 1]) / 2

    ha["open"] = ha_open
    ha["close"] = ha_close
    ha["high"] = np.maximum.reduce([raw["high"].values, ha_open, close_values])
    ha["low"] = np.minimum.reduce([raw["low"].values, ha_open, close_values])
    return ha


def bucket_for(streak: int) -> Optional[str]:
    for name, (minimum, maximum) in BUCKETS.items():
        if streak >= minimum and (maximum is None or streak <= maximum):
            return name
    return None


def is_strict_body_crossover(open_value: float, close_value: float, ma_value: float) -> bool:
    return open_value < ma_value and close_value > ma_value


def _check_body_crossover(raw: pd.DataFrame) -> Optional[dict]:
    if len(raw) < CANDLE_COUNT:
        return None

    df = to_heikin_ashi(raw)
    df["ma"] = dwma(df["close"], MA_LENGTH)
    df = df.dropna(subset=["ma"]).reset_index(drop=True)
    if len(df) < 10:
        return None

    last = df.iloc[-1]
    body_cross = is_strict_body_crossover(
        float(last["open"]),
        float(last["close"]),
        float(last["ma"]),
    )
    if not body_cross:
        return None

    below = (df["close"] <= df["ma"]).values
    streak = 0
    for index in range(len(df) - 2, -1, -1):
        if below[index]:
            streak += 1
        else:
            break

    bucket = bucket_for(streak)
    if bucket is None and not 1 <= streak <= 6:
        return None

    last_index = len(df) - 1
    window = df.iloc[max(0, last_index - streak - 1):last_index]
    peak = window["high"].max()
    trough = window["low"].min()
    fall_pct = round((peak - trough) / peak * 100, 2)

    return {
        "Bucket": bucket,
        "Downtrend candles": streak,
        "Fall percentage": fall_pct,
        "Signal date": last["date"],
        "HA Open": round(last["open"], 2),
        "HA Close": round(last["close"], 2),
        "DWMA": round(last["ma"], 2),
        "Percentage above MA": round((last["close"] / last["ma"] - 1) * 100, 2),
        "Body crossover": True,
    }


def check_long(raw: pd.DataFrame) -> Optional[dict]:
    result = _check_body_crossover(raw)
    if result is None or result["Bucket"] is None:
        return None
    return result


def check_near_miss(raw: pd.DataFrame) -> Optional[dict]:
    result = _check_body_crossover(raw)
    if result is None or not 1 <= result["Downtrend candles"] <= 6:
        return None
    return result


def classify_setup(raw: pd.DataFrame) -> tuple[Optional[dict], Optional[dict]]:
    result = _check_body_crossover(raw)
    if result is None:
        return None, None
    if result["Bucket"] is not None:
        return result, None
    if 1 <= result["Downtrend candles"] <= 6:
        return None, result
    return None, None
