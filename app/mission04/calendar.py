from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
import json
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class CalendarStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    UNVERIFIED = "UNVERIFIED"


_EXPECTED_MARKET_SEGMENT = "NSE_EQUITY_DERIVATIVES"
_ROVER_START = time(9, 45)
_ROVER_SQUARE_OFF = time(15, 0)


@dataclass(frozen=True)
class SpecialSession:
    session_date: date
    open_time: time
    close_time: time
    timezone_name: str
    description: str
    source_reference: str


@dataclass(frozen=True)
class CalendarResult:
    status: CalendarStatus
    trading_date: date
    reason: str
    calendar_version: str | None = None
    special_session: SpecialSession | None = None
    provisional: bool = False
    verification_classification: str | None = None
    verification_reason: str | None = None


@dataclass(frozen=True)
class _SimpleCalendar:
    year: int
    calendar_type: str
    timezone_name: str
    holidays: frozenset[date]


@dataclass(frozen=True)
class _CalendarArtifact:
    version: str
    year: int
    market_segment: str
    verified_at: datetime
    effective_from: date
    effective_to: date
    open_dates: frozenset[date]
    closed_dates: frozenset[date]
    special_sessions: Mapping[date, SpecialSession]
    operator_confirmations: Mapping[date, tuple[str, str]]


class TradingCalendar:
    """Evaluate dates against an explicitly verified, locally supplied NSE artifact."""

    def __init__(
        self,
        artifact: object | None,
        *,
        max_age: timedelta,
        load_error: str | None = None,
    ) -> None:
        if max_age <= timedelta(0):
            raise ValueError("max_age must be a positive timedelta.")
        self._artifact = artifact
        self._max_age = max_age
        self._load_error = load_error

    @classmethod
    def from_file(cls, path: str | Path, *, max_age: timedelta) -> TradingCalendar:
        try:
            with Path(path).open("r", encoding="utf-8") as artifact_file:
                artifact = json.load(artifact_file)
        except FileNotFoundError:
            return cls(None, max_age=max_age, load_error="calendar artifact is missing")
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return cls(None, max_age=max_age, load_error=f"calendar artifact cannot be read: {exc}")
        return cls(artifact, max_age=max_age)

    def evaluate(self, trading_date: date, *, checked_at: datetime) -> CalendarResult:
        if not isinstance(trading_date, date) or isinstance(trading_date, datetime):
            raise TypeError("trading_date must be a date.")
        if not _is_aware(checked_at):
            return self._unverified(trading_date, "calendar check timestamp must be timezone-aware")
        if self._load_error:
            return self._unverified(trading_date, self._load_error)
        if self._artifact is None:
            return self._unverified(trading_date, "calendar artifact is missing")

        if isinstance(self._artifact, Mapping) and (
            "holidays" in self._artifact or "calendar_type" in self._artifact
        ):
            return self._evaluate_simple(trading_date)

        try:
            artifact = _parse_artifact(self._artifact)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            return self._unverified(trading_date, f"calendar artifact is malformed: {exc}")

        checked_utc = checked_at.astimezone(timezone.utc)
        verified_utc = artifact.verified_at.astimezone(timezone.utc)
        age = checked_utc - verified_utc
        if age < timedelta(0):
            return self._unverified(
                trading_date, "calendar verification timestamp is in the future", artifact.version
            )
        if age > self._max_age:
            return self._unverified(trading_date, "calendar artifact is stale", artifact.version)
        if artifact.market_segment != _EXPECTED_MARKET_SEGMENT:
            return self._unverified(
                trading_date, "calendar artifact is for the wrong market segment", artifact.version
            )
        if trading_date.year != artifact.year:
            return self._unverified(
                trading_date, "trading date is outside the artifact calendar year", artifact.version
            )
        if not artifact.effective_from <= trading_date <= artifact.effective_to:
            return self._unverified(
                trading_date, "trading date is outside the artifact effective range", artifact.version
            )

        special = artifact.special_sessions.get(trading_date)
        if special is not None:
            if special.open_time > _ROVER_START or special.close_time < _ROVER_SQUARE_OFF:
                return CalendarResult(
                    CalendarStatus.CLOSED,
                    trading_date,
                    "special session conflicts with Mission 04's fixed 09:45-15:00 IST schedule",
                    artifact.version,
                    special,
                )
            return CalendarResult(
                CalendarStatus.OPEN,
                trading_date,
                "verified special session covers Mission 04's fixed operating window",
                artifact.version,
                special,
            )

        if trading_date in artifact.closed_dates:
            return CalendarResult(
                CalendarStatus.CLOSED, trading_date, "date is explicitly listed as a market closure",
                artifact.version,
            )
        if trading_date.weekday() >= 5:
            return CalendarResult(
                CalendarStatus.CLOSED, trading_date, "weekend with no verified special session",
                artifact.version,
            )
        if trading_date in artifact.open_dates:
            confirmation = artifact.operator_confirmations.get(trading_date)
            return CalendarResult(
                CalendarStatus.OPEN, trading_date, "date is explicitly listed as an open trading day",
                artifact.version,
                verification_classification=confirmation[0] if confirmation else None,
                verification_reason=confirmation[1] if confirmation else None,
            )
        return self._unverified(
            trading_date,
            "weekday has no explicit open, closure, or special-session classification",
            artifact.version,
        )

    @staticmethod
    def _unverified(
        trading_date: date, reason: str, version: str | None = None
    ) -> CalendarResult:
        return CalendarResult(CalendarStatus.UNVERIFIED, trading_date, reason, version)

    def _evaluate_simple(self, trading_date: date) -> CalendarResult:
        try:
            artifact = _parse_simple_artifact(self._artifact)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            return CalendarResult(
                CalendarStatus.UNVERIFIED,
                trading_date,
                f"calendar artifact is malformed: {exc}",
                None,
                None,
                True,
            )
        version = f"{artifact.calendar_type}:{artifact.year}"
        if trading_date.year != artifact.year:
            return CalendarResult(
                CalendarStatus.UNVERIFIED,
                trading_date,
                "trading date is outside the annual calendar year",
                version,
                None,
                True,
            )
        if trading_date in artifact.holidays:
            return CalendarResult(
                CalendarStatus.CLOSED,
                trading_date,
                "date is listed as a provisional operator-provided holiday",
                version,
                None,
                True,
            )
        if trading_date.weekday() >= 5:
            return CalendarResult(
                CalendarStatus.CLOSED,
                trading_date,
                "weekend",
                version,
                None,
                True,
            )
        return CalendarResult(
            CalendarStatus.OPEN,
            trading_date,
            "Monday-Friday by the provisional annual default rule",
            version,
            None,
            True,
        )


def _parse_artifact(raw: object) -> _CalendarArtifact:
    if not isinstance(raw, Mapping):
        raise ValueError("top-level artifact must be an object")

    version = _required_string(raw, "calendar_version")
    if raw.get("schema_version") != 1:
        raise ValueError("unsupported or missing schema_version")
    year = raw.get("calendar_year")
    if isinstance(year, bool) or not isinstance(year, int) or year < 1:
        raise ValueError("calendar_year must be a positive integer")
    market_segment = _required_string(raw, "market_segment")
    _required_string(raw, "source_description")
    _required_string(raw, "source_reference")
    verified_at = _parse_aware_datetime(raw.get("verified_at"), "verified_at")
    effective_from = _parse_date(raw.get("effective_from"), "effective_from")
    effective_to = _parse_date(raw.get("effective_to"), "effective_to")
    if effective_from > effective_to:
        raise ValueError("effective_from must not be after effective_to")
    if effective_from.year != year or effective_to.year != year:
        raise ValueError("effective range must be within calendar_year")

    open_dates = _parse_date_list(raw.get("open_dates"), "open_dates", year)
    closed_dates = _parse_date_list(raw.get("closed_dates"), "closed_dates", year)
    operator_confirmations = _parse_operator_confirmations(
        raw.get("operator_confirmations", []),
        year,
        open_dates,
    )
    special_sessions = _parse_special_sessions(raw.get("special_sessions"), year)
    if open_dates & closed_dates:
        raise ValueError("a date cannot be both explicitly open and closed")
    if (open_dates | closed_dates) & special_sessions.keys():
        raise ValueError("special-session dates cannot also be ordinary open or closed dates")
    if any(
        not effective_from <= day <= effective_to
        for day in open_dates | closed_dates | special_sessions.keys()
    ):
        raise ValueError("classified dates must be within the effective date range")
    if any(day.weekday() >= 5 for day in open_dates):
        raise ValueError("weekend dates must be represented as special sessions")
    return _CalendarArtifact(
        version=version,
        year=year,
        market_segment=market_segment,
        verified_at=verified_at,
        effective_from=effective_from,
        effective_to=effective_to,
        open_dates=frozenset(open_dates),
        closed_dates=frozenset(closed_dates),
        special_sessions=special_sessions,
        operator_confirmations=operator_confirmations,
    )


def _parse_date_list(raw: object, field: str, year: int) -> set[date]:
    if not isinstance(raw, list):
        raise ValueError(f"{field} must be a list")
    values = [_parse_date(item, f"{field} entry") for item in raw]
    if len(set(values)) != len(values):
        raise ValueError(f"{field} contains duplicate dates")
    if any(item.year != year for item in values):
        raise ValueError(f"{field} contains a date outside calendar_year")
    return set(values)


def _parse_operator_confirmations(
    raw: object,
    year: int,
    open_dates: set[date],
) -> dict[date, tuple[str, str]]:
    if not isinstance(raw, list):
        raise ValueError("operator_confirmations must be a list")
    confirmations: dict[date, tuple[str, str]] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("operator confirmation entries must be objects")
        confirmed_date = _parse_date(item.get("date"), "operator confirmation date")
        if confirmed_date.year != year:
            raise ValueError("operator confirmation is outside calendar_year")
        if confirmed_date not in open_dates:
            raise ValueError("operator confirmations must refer to an explicitly open date")
        if confirmed_date in confirmations:
            raise ValueError("operator_confirmations contains duplicate dates")
        classification = _required_string(item, "classification")
        if classification != "OPERATOR_CONFIRMED":
            raise ValueError("operator confirmation classification is invalid")
        reason = _required_string(item, "reason")
        confirmations[confirmed_date] = (classification, reason)
    return confirmations


def _parse_special_sessions(raw: object, year: int) -> dict[date, SpecialSession]:
    if not isinstance(raw, list):
        raise ValueError("special_sessions must be a list")
    result: dict[date, SpecialSession] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("special session entries must be objects")
        session_date = _parse_date(item.get("date"), "special session date")
        if session_date.year != year:
            raise ValueError("special session is outside calendar_year")
        if session_date in result:
            raise ValueError("special_sessions contains duplicate dates")
        timezone_name = _required_string(item, "timezone")
        ZoneInfo(timezone_name)
        if timezone_name != "Asia/Kolkata":
            raise ValueError("special-session timezone must be Asia/Kolkata")
        open_time = _parse_time(item.get("open_time"), "open_time")
        close_time = _parse_time(item.get("close_time"), "close_time")
        if open_time >= close_time:
            raise ValueError("special-session close_time must be after open_time")
        result[session_date] = SpecialSession(
            session_date=session_date,
            open_time=open_time,
            close_time=close_time,
            timezone_name=timezone_name,
            description=_required_string(item, "description"),
            source_reference=_required_string(item, "source_reference"),
        )
    return result


def _parse_date(value: object, field: str) -> date:
    if isinstance(value, datetime):
        raise ValueError(f"{field} must be a date, not a datetime")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO-8601 date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 date") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _parse_aware_datetime(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO-8601 timestamp") from exc
    else:
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    if not _is_aware(parsed):
        raise ValueError(f"{field} must be timezone-aware")
    return parsed


def _parse_time(value: object, field: str) -> time:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an HH:MM time")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an HH:MM time") from exc
    if parsed.tzinfo is not None or parsed.isoformat(timespec="minutes") != value:
        raise ValueError(f"{field} must be a local Asia/Kolkata wall-clock time")
    return parsed


def _required_string(raw: Mapping[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _parse_simple_artifact(raw: object) -> _SimpleCalendar:
    if not isinstance(raw, Mapping):
        raise ValueError("top-level artifact must be an object")
    year = raw.get("year")
    if isinstance(year, bool) or not isinstance(year, int) or year < 1:
        raise ValueError("year must be a positive integer")
    calendar_type = _required_string(raw, "calendar_type")
    if calendar_type != "PROVISIONAL_OPERATOR_PROVIDED":
        raise ValueError("calendar_type must be PROVISIONAL_OPERATOR_PROVIDED")
    timezone_name = _required_string(raw, "timezone")
    ZoneInfo(timezone_name)
    if timezone_name != "Asia/Kolkata":
        raise ValueError("timezone must be Asia/Kolkata")
    if raw.get("default_weekday_rule") != "MONDAY_FRIDAY":
        raise ValueError("default_weekday_rule must be MONDAY_FRIDAY")
    holidays_raw = raw.get("holidays")
    if not isinstance(holidays_raw, list):
        raise ValueError("holidays must be a list")
    holidays: set[date] = set()
    for index, entry in enumerate(holidays_raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f"holiday entry {index} must be an object")
        holiday = _parse_date(entry.get("date"), f"holiday entry {index} date")
        if holiday.year != year:
            raise ValueError(f"holiday entry {index} is outside the calendar year")
        if holiday in holidays:
            raise ValueError("holidays contains duplicate dates")
        _required_string(entry, "name")
        holidays.add(holiday)
    return _SimpleCalendar(
        year=year,
        calendar_type=calendar_type,
        timezone_name=timezone_name,
        holidays=frozenset(holidays),
    )


def is_trading_day(
    value: date | datetime | str,
    *,
    calendar_dir: str | Path | None = None,
    checked_at: datetime | None = None,
) -> bool:
    """Return whether a local IST date is a trading day; invalid/missing input fails closed."""
    try:
        if isinstance(value, datetime):
            local = (
                value.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
                if value.tzinfo is None or value.utcoffset() is None
                else value.astimezone(ZoneInfo("Asia/Kolkata"))
            )
            trading_date = local.date()
        elif isinstance(value, date):
            trading_date = value
        elif isinstance(value, str):
            trading_date = date.fromisoformat(value)
        else:
            return False
    except (TypeError, ValueError, OverflowError):
        return False

    base = (
        Path(calendar_dir)
        if calendar_dir is not None
        else Path(__file__).resolve().parents[2] / "data" / "mission04"
    )
    path = base / f"nse_trading_calendar_{trading_date.year}.json"
    uses_legacy_2026_calendar = False
    if not path.is_file() and trading_date.year == 2026:
        path = base / "nse_equity_derivatives_calendar_2026.json"
        uses_legacy_2026_calendar = True
    try:
        artifact = json.loads(path.read_text(encoding="utf-8"))
        if uses_legacy_2026_calendar:
            reference_at = checked_at or datetime.now(timezone.utc)
            if not isinstance(reference_at, datetime) or not _is_aware(reference_at):
                return False
            result = TradingCalendar(
                artifact,
                max_age=timedelta(days=7),
            ).evaluate(trading_date, checked_at=reference_at)
            return result.status is CalendarStatus.OPEN
        calendar = _parse_simple_artifact(artifact)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, ZoneInfoNotFoundError):
        return False
    if calendar.year != trading_date.year:
        return False
    if trading_date.weekday() >= 5:
        return False
    return trading_date not in calendar.holidays
