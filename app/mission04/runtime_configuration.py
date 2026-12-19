from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, tzinfo
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import Settings, settings
from app.mission04.calendar import TradingCalendar
from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.kite_market_data import (
    CandleTimestampSemantics,
    KiteMarketDataPolicy,
)
from app.mission04.paper_execution import PaperExecutionPolicy


_MAX_HISTORY_SECONDS = 6 * 60 * 60 + 15 * 60
_MAX_KITE_REQUEST_TIMEOUT_SECONDS = 15
_MAX_CALENDAR_AGE_SECONDS = 7 * 24 * 60 * 60


class Mission04ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class Mission04RuntimeConfiguration:
    calendar: TradingCalendar
    policy: KiteMarketDataPolicy
    freshness_policy: MasterFreshnessPolicy
    regular_session_source_reference: str


def load_runtime_configuration(
    config: Settings | None = None,
) -> Mission04RuntimeConfiguration:
    effective_config = config if config is not None else settings
    request_timeout = getattr(effective_config, "request_timeout_seconds", None)
    if (
        isinstance(request_timeout, bool)
        or not isinstance(request_timeout, int)
        or request_timeout <= 0
        or request_timeout > _MAX_KITE_REQUEST_TIMEOUT_SECONDS
    ):
        raise Mission04ConfigurationError(
            "REQUEST_TIMEOUT_SECONDS must be between 1 and 15 for bounded Mission 04 requests."
        )

    calendar_path = Path(_required("MISSION04_CALENDAR_PATH"))
    if not calendar_path.is_file():
        raise Mission04ConfigurationError(
            "The configured Mission 04 calendar artifact is unavailable."
        )

    calendar_max_age_seconds = _positive_seconds(
        "MISSION04_CALENDAR_MAX_AGE_SECONDS"
    )
    if calendar_max_age_seconds > _MAX_CALENDAR_AGE_SECONDS:
        raise Mission04ConfigurationError(
            "MISSION04_CALENDAR_MAX_AGE_SECONDS cannot exceed seven days."
        )
    calendar_max_age = timedelta(seconds=calendar_max_age_seconds)
    master_max_age = timedelta(
        seconds=_positive_seconds("MISSION04_MASTER_MAX_AGE_SECONDS")
    )
    quote_max_age = timedelta(
        seconds=_positive_seconds("MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS")
    )
    quote_clock_skew = timedelta(
        seconds=_nonnegative_seconds("MISSION04_QUOTE_CLOCK_SKEW_SECONDS")
    )
    max_history_seconds = _positive_seconds("MISSION04_MAX_HISTORY_RANGE_SECONDS")
    if max_history_seconds > _MAX_HISTORY_SECONDS:
        raise Mission04ConfigurationError(
            "MISSION04_MAX_HISTORY_RANGE_SECONDS exceeds one regular NSE session."
        )

    try:
        price_tick = Decimal(_required("MISSION04_PRICE_TICK"))
    except (InvalidOperation, ValueError) as exc:
        raise Mission04ConfigurationError(
            "MISSION04_PRICE_TICK must be a positive finite decimal."
        ) from exc
    if not price_tick.is_finite() or price_tick <= 0:
        raise Mission04ConfigurationError(
            "MISSION04_PRICE_TICK must be a positive finite decimal."
        )

    semantics_value = os.getenv(
        "MISSION04_CANDLE_TIMESTAMP_SEMANTICS",
        CandleTimestampSemantics.UNVERIFIED.value,
    ).strip().upper()
    try:
        semantics = CandleTimestampSemantics(semantics_value)
    except ValueError as exc:
        raise Mission04ConfigurationError(
            "MISSION04_CANDLE_TIMESTAMP_SEMANTICS is invalid."
        ) from exc

    naive_timezone: tzinfo | None = None
    timezone_name = os.getenv("MISSION04_NAIVE_TIMESTAMP_TIMEZONE", "").strip()
    if timezone_name:
        try:
            naive_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise Mission04ConfigurationError(
                "MISSION04_NAIVE_TIMESTAMP_TIMEZONE is unknown."
            ) from exc

    regular_session_source_reference = _required(
        "MISSION04_REGULAR_SESSION_SOURCE_REFERENCE"
    )
    freshness_policy = MasterFreshnessPolicy(max_age=master_max_age)
    execution_policy = PaperExecutionPolicy(
        futures_quote_max_age=quote_max_age,
        instrument_master_max_age=master_max_age,
        price_tick=price_tick,
        quote_clock_skew=quote_clock_skew,
    )
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        candle_timestamp_semantics=semantics,
        naive_timestamp_timezone=naive_timezone,
        master_freshness=freshness_policy,
        execution=execution_policy,
        spot_quote_max_age=quote_max_age,
        maximum_history_range=timedelta(seconds=max_history_seconds),
    )
    calendar = TradingCalendar.from_file(
        calendar_path,
        max_age=calendar_max_age,
    )
    return Mission04RuntimeConfiguration(
        calendar=calendar,
        policy=policy,
        freshness_policy=freshness_policy,
        regular_session_source_reference=regular_session_source_reference,
    )


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise Mission04ConfigurationError(f"{name} must be configured.")
    return value


def _positive_seconds(name: str) -> int:
    value = _integer_setting(name)
    if value <= 0:
        raise Mission04ConfigurationError(f"{name} must be positive.")
    return value


def _nonnegative_seconds(name: str) -> int:
    value = _integer_setting(name)
    if value < 0:
        raise Mission04ConfigurationError(f"{name} cannot be negative.")
    return value


def _integer_setting(name: str) -> int:
    raw = _required(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise Mission04ConfigurationError(f"{name} must be an integer.") from exc
