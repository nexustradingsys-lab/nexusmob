from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import os
from pathlib import Path

from app.config import Settings, settings
from app.mission04.calendar import TradingCalendar
from app.mission04.instrument_registry import MasterFreshnessPolicy
from app.mission04.kite_market_data import KiteMarketDataPolicy
from app.mission04.paper_execution import PaperExecutionPolicy


_MAX_KITE_REQUEST_TIMEOUT_SECONDS = 15


class Mission04ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class Mission04RuntimeConfiguration:
    calendar: TradingCalendar
    previous_calendar: TradingCalendar | None
    policy: KiteMarketDataPolicy
    freshness_policy: MasterFreshnessPolicy
    regular_session_source_reference: str
    contract_metadata_path: Path


def load_runtime_configuration(
    config: Settings | None = None,
    *,
    require_contract_metadata: bool = True,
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
    contract_metadata_value = (
        _required("MISSION04_CONTRACT_METADATA_PATH") if require_contract_metadata
        else os.getenv("MISSION04_CONTRACT_METADATA_PATH", "").strip()
    )
    contract_metadata_path = Path(contract_metadata_value or ".")
    if require_contract_metadata and not contract_metadata_path.is_file():
        raise Mission04ConfigurationError(
            "The configured Mission 04 contract metadata file is unavailable."
        )

    quote_max_age = timedelta(seconds=_positive_seconds("MISSION04_QUOTE_MAX_AGE_SECONDS"))
    quote_clock_skew = timedelta(
        seconds=_nonnegative_seconds("MISSION04_QUOTE_CLOCK_SKEW_SECONDS")
    )

    regular_session_source_reference = _required(
        "MISSION04_REGULAR_SESSION_SOURCE_REFERENCE"
    )
    freshness_policy = MasterFreshnessPolicy(max_age=None)
    execution_policy = PaperExecutionPolicy(
        quote_max_age=quote_max_age,
        instrument_master_max_age=None,
        quote_clock_skew=quote_clock_skew,
    )
    policy = KiteMarketDataPolicy(
        expected_spot_instrument_type="EQ",
        master_freshness=freshness_policy,
        execution=execution_policy,
    )
    calendar = TradingCalendar.from_file(calendar_path)
    previous_calendar_value = os.getenv("MISSION04_PREVIOUS_CALENDAR_PATH", "").strip()
    previous_calendar = None
    if previous_calendar_value:
        previous_calendar_path = Path(previous_calendar_value)
        if not previous_calendar_path.is_file():
            raise Mission04ConfigurationError(
                "The configured previous-year Mission 04 calendar is unavailable."
            )
        previous_calendar = TradingCalendar.from_file(previous_calendar_path)
    return Mission04RuntimeConfiguration(
        calendar=calendar,
        previous_calendar=previous_calendar,
        policy=policy,
        freshness_policy=freshness_policy,
        regular_session_source_reference=regular_session_source_reference,
        contract_metadata_path=contract_metadata_path,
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
