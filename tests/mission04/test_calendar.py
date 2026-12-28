from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path

import pytest

from app.mission04.calendar import (
    CalendarStatus,
    TradingCalendar,
    is_trading_day,
)


def _artifact(**overrides):
    value = {
        "schema_version": 1,
        "calendar_version": "synthetic-2030-v1",
        "calendar_year": 2030,
        "market_segment": "NSE_EQUITY_DERIVATIVES",
        "source_description": "Synthetic test calendar; not an NSE holiday list",
        "source_reference": "synthetic://mission04/calendar-test",
        "verified_at": "2030-01-01T10:00:00+05:30",
        "effective_from": "2030-01-01",
        "effective_to": "2030-12-31",
        "open_dates": ["2030-01-07", "2030-01-10"],
        "closed_dates": ["2030-01-09"],
        "special_sessions": [
            {
                "date": "2030-01-05",
                "open_time": "09:00",
                "close_time": "15:30",
                "timezone": "Asia/Kolkata",
                "description": "Synthetic weekend special session",
                "source_reference": "synthetic://mission04/special-session",
            }
        ],
    }
    value.update(overrides)
    return value


def _calendar(artifact=None):
    return TradingCalendar(_artifact() if artifact is None else artifact)


def _checked_at(day=7):
    return datetime(2030, 1, day, 8, 0, tzinfo=timezone.utc)


def test_explicitly_verified_open_weekday_is_open():
    result = _calendar().evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.OPEN
    assert result.calendar_version == "synthetic-2030-v1"


def test_weekend_without_special_session_is_closed():
    result = _calendar().evaluate(date(2030, 1, 6), checked_at=_checked_at())

    assert result.status is CalendarStatus.CLOSED
    assert "weekend" in result.reason


def test_officially_listed_closure_is_closed():
    result = _calendar().evaluate(date(2030, 1, 9), checked_at=_checked_at())

    assert result.status is CalendarStatus.CLOSED
    assert "market closure" in result.reason


def test_verified_special_session_exposes_ist_hours():
    result = _calendar().evaluate(date(2030, 1, 5), checked_at=_checked_at())

    assert result.status is CalendarStatus.OPEN
    assert result.special_session is not None
    assert result.special_session.open_time == time(9, 0)
    assert result.special_session.close_time == time(15, 30)
    assert result.special_session.timezone_name == "Asia/Kolkata"


def test_missing_calendar_artifact_is_unverified(tmp_path):
    calendar = TradingCalendar.from_file(tmp_path / "not-present.json")

    result = calendar.evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "missing" in result.reason


@pytest.mark.parametrize(
    "artifact",
    [
        "not-an-object",
        _artifact(schema_version=2),
        _artifact(effective_from="bad-date"),
    ],
)
def test_malformed_calendar_artifact_is_unverified(artifact):
    result = _calendar(artifact).evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "malformed" in result.reason


def test_malformed_calendar_file_is_unverified(tmp_path):
    path = tmp_path / "calendar.json"
    path.write_text("{bad json", encoding="utf-8")
    calendar = TradingCalendar.from_file(path)

    result = calendar.evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "cannot be read" in result.reason


@pytest.mark.parametrize("field", ["verified_at", "source_description", "source_reference"])
def test_missing_required_verification_metadata_is_unverified(field):
    artifact = _artifact()
    artifact.pop(field)

    result = _calendar(artifact).evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "malformed" in result.reason


def test_older_calendar_artifact_remains_valid_without_periodic_review():
    artifact = _artifact(verified_at="2029-01-01T00:00:00+00:00")
    result = _calendar(artifact).evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.OPEN


def test_future_calendar_verification_timestamp_remains_unverified():
    artifact = _artifact(verified_at="2030-01-08T00:00:00+00:00")
    result = _calendar(artifact).evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "future" in result.reason


def test_date_outside_effective_range_is_unverified():
    artifact = _artifact(effective_to="2030-01-31")
    result = _calendar(artifact).evaluate(date(2030, 2, 1), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "effective range" in result.reason


def test_wrong_market_segment_is_unverified():
    result = _calendar(_artifact(market_segment="NSE_CURRENCY")).evaluate(
        date(2030, 1, 7), checked_at=_checked_at()
    )

    assert result.status is CalendarStatus.UNVERIFIED
    assert "wrong market segment" in result.reason


def test_special_session_conflicting_with_fixed_schedule_is_closed():
    artifact = _artifact()
    artifact["special_sessions"][0]["open_time"] = "10:00"
    artifact["special_sessions"][0]["close_time"] = "14:00"

    result = _calendar(artifact).evaluate(date(2030, 1, 5), checked_at=_checked_at())

    assert result.status is CalendarStatus.CLOSED
    assert "conflicts" in result.reason


@pytest.mark.parametrize("timezone_name", ["Mars/Olympus", "UTC"])
def test_invalid_or_non_ist_special_session_timezone_is_unverified(timezone_name):
    artifact = _artifact()
    artifact["special_sessions"][0]["timezone"] = timezone_name

    result = _calendar(artifact).evaluate(date(2030, 1, 5), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "malformed" in result.reason


def test_calendar_check_timestamp_must_be_timezone_aware():
    result = _calendar().evaluate(date(2030, 1, 7), checked_at=datetime(2030, 1, 7, 8))

    assert result.status is CalendarStatus.UNVERIFIED
    assert "timezone-aware" in result.reason


def test_empty_holiday_list_does_not_prove_an_unlisted_weekday_is_open():
    artifact = _artifact(closed_dates=[], open_dates=["2030-01-07"])
    result = _calendar(artifact).evaluate(date(2030, 1, 8), checked_at=_checked_at())

    assert result.status is CalendarStatus.UNVERIFIED
    assert "no explicit" in result.reason


def test_caller_artifact_is_not_mutated():
    artifact = _artifact()
    original = deepcopy(artifact)
    _calendar(artifact).evaluate(date(2030, 1, 7), checked_at=_checked_at())

    assert artifact == original


@pytest.mark.parametrize(
    ("trading_date", "expected"),
    [
        (date(2027, 1, 25), True),
        (date(2027, 1, 26), False),
        (date(2027, 1, 27), True),
        (date(2027, 3, 9), True),
        (date(2027, 3, 10), False),
        (date(2027, 3, 11), True),
        (date(2027, 1, 29), True),
        (date(2027, 1, 30), False),
        (date(2027, 1, 31), False),
    ],
)
def test_2027_operator_calendar_trading_days(trading_date, expected):
    assert is_trading_day(trading_date) is expected


def test_2026_legacy_calendar_file_identifies_open_day(tmp_path):
    checked_at = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    artifact["verified_at"] = checked_at.isoformat()
    (tmp_path / "nse_equity_derivatives_calendar_2026.json").write_text(
        json.dumps(artifact),
        encoding="utf-8",
    )

    assert is_trading_day(
        date(2026, 12, 17),
        calendar_dir=tmp_path,
        checked_at=checked_at,
    ) is True
    holiday = date.fromisoformat(artifact["closed_dates"][0])
    assert is_trading_day(
        holiday,
        calendar_dir=tmp_path,
        checked_at=checked_at,
    ) is False


def test_operator_confirmed_2027_calendar_is_used_by_trading_day_lookup(tmp_path):
    source = Path("deploy/calendars/mission04-2027-operator-confirmed.json")
    (tmp_path / "nse_trading_calendar_2027.json").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8",
    )
    checked_at = datetime(2027, 1, 25, 4, 0, tzinfo=timezone.utc)
    calendar = TradingCalendar.from_file(tmp_path / "nse_trading_calendar_2027.json")
    result = calendar.evaluate(date(2027, 1, 25), checked_at=checked_at)
    assert result.source_classification == "OPERATOR_CONFIRMED_NOT_NSE_VERIFIED"
    assert is_trading_day(date(2027, 1, 25), calendar_dir=tmp_path, checked_at=checked_at)
    assert not is_trading_day(date(2027, 1, 26), calendar_dir=tmp_path, checked_at=checked_at)
    assert not is_trading_day(
        date(2027, 1, 25), calendar_dir=tmp_path,
        checked_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )


def test_2026_operator_confirmed_open_day_preserves_calendar_dates_and_provenance():
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    checked_at = datetime.fromisoformat(artifact["verified_at"]) + timedelta(minutes=1)
    calendar = TradingCalendar(artifact)

    assert artifact["source_classification"] == (
        "HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER"
    )
    assert "not independently verified NSE data" in artifact["source_description"]
    confirmation = artifact["operator_confirmations"][0]
    assert confirmation == {
        "date": "2026-12-21",
        "classification": "OPERATOR_CONFIRMED",
        "reason": "Operator explicitly confirmed December 21, 2026 as a market-open day.",
    }
    expected = {
        date(2026, 12, 21): CalendarStatus.OPEN,
        date(2026, 12, 24): CalendarStatus.OPEN,
        date(2026, 12, 25): CalendarStatus.CLOSED,
        date(2026, 12, 28): CalendarStatus.OPEN,
        date(2026, 12, 19): CalendarStatus.CLOSED,
        date(2026, 12, 20): CalendarStatus.CLOSED,
        date(2026, 12, 26): CalendarStatus.CLOSED,
        date(2026, 12, 27): CalendarStatus.CLOSED,
    }

    for trading_date, expected_status in expected.items():
        result = calendar.evaluate(trading_date, checked_at=checked_at)
        assert result.status is expected_status
        assert result.calendar_version == artifact["calendar_version"]
    confirmed = calendar.evaluate(date(2026, 12, 21), checked_at=checked_at)
    assert confirmed.provisional is False
    assert confirmed.verification_classification == "OPERATOR_CONFIRMED"
    assert confirmed.verification_reason == confirmation["reason"]
    assert artifact["open_dates"].count("2026-12-21") == 1
    assert artifact["closed_dates"].count("2026-12-21") == 0
    assert artifact["closed_dates"].count("2026-12-25") == 1


@pytest.mark.parametrize(
    "confirmation",
    [
        {
            "date": "2026-12-21",
            "classification": "UNVERIFIED",
            "reason": "Not an operator confirmation.",
        },
        {
            "date": "2026-12-25",
            "classification": "OPERATOR_CONFIRMED",
            "reason": "A closed date cannot be operator-confirmed open.",
        },
        {
            "date": "2027-01-04",
            "classification": "OPERATOR_CONFIRMED",
            "reason": "A confirmation must be in the calendar year.",
        },
    ],
)
def test_invalid_operator_confirmation_fails_calendar_closed(tmp_path, confirmation):
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    checked_at = datetime.fromisoformat(artifact["verified_at"]) + timedelta(minutes=1)
    artifact["operator_confirmations"] = [confirmation]
    calendar = TradingCalendar(artifact)

    result = calendar.evaluate(date(2026, 12, 21), checked_at=checked_at)

    assert result.status is CalendarStatus.UNVERIFIED


def test_2026_legacy_calendar_does_not_expire_after_seven_days(tmp_path):
    checked_at = datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)
    artifact = json.loads(
        Path("data/mission04/nse_equity_derivatives_calendar_2026.json").read_text(
            encoding="utf-8"
        )
    )
    (tmp_path / "nse_equity_derivatives_calendar_2026.json").write_text(
        json.dumps(artifact),
        encoding="utf-8",
    )

    assert is_trading_day(
        date(2026, 12, 17),
        calendar_dir=tmp_path,
        checked_at=checked_at,
    ) is True


@pytest.mark.parametrize(
    "holiday",
    [
        "2027-01-26",
        "2027-03-10",
        "2027-03-22",
        "2027-03-26",
        "2027-04-14",
        "2027-04-15",
        "2027-04-19",
        "2027-05-17",
        "2027-06-16",
        "2027-10-29",
    ],
)
def test_each_2027_supplied_holiday_is_closed(holiday):
    assert is_trading_day(date.fromisoformat(holiday)) is False


@pytest.mark.parametrize("invalid", ["not-a-date", "2027-02-30", None, 20270101])
def test_invalid_2027_calendar_dates_fail_closed(invalid):
    assert is_trading_day(invalid) is False


def test_missing_or_malformed_2027_calendar_coverage_fails_closed(tmp_path):
    assert is_trading_day(date(2027, 1, 1), calendar_dir=tmp_path) is False
    (tmp_path / "nse_trading_calendar_2027.json").write_text(
        "{bad json",
        encoding="utf-8",
    )
    assert is_trading_day(date(2027, 1, 1), calendar_dir=tmp_path) is False


def test_missing_2027_year_coverage_fails_closed(tmp_path):
    assert is_trading_day(date(2028, 1, 3), calendar_dir=tmp_path) is False


def test_2027_simple_calendar_is_loaded_by_trading_calendar():
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_trading_calendar_2027.json",
    )
    checked_at = datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc)

    open_result = calendar.evaluate(date(2027, 1, 25), checked_at=checked_at)
    holiday_result = calendar.evaluate(date(2027, 1, 26), checked_at=checked_at)
    weekend_result = calendar.evaluate(date(2027, 1, 30), checked_at=checked_at)

    assert open_result.status is CalendarStatus.OPEN
    assert open_result.provisional is True
    assert holiday_result.status is CalendarStatus.CLOSED
    assert weekend_result.status is CalendarStatus.CLOSED


def test_confirmed_2027_artifact_matches_operator_calendar_without_age_expiry():
    artifact = json.loads(
        Path("deploy/calendars/mission04-2027-operator-confirmed.json").read_text(
            encoding="utf-8"
        )
    )
    original = json.loads(
        Path("data/mission04/nse_trading_calendar_2027.json").read_text(
            encoding="utf-8"
        )
    )
    holidays = {date.fromisoformat(item["date"]) for item in original["holidays"]}
    dates = [date(2027, 1, 1) + timedelta(days=index) for index in range(365)]
    expected_open = {
        day.isoformat() for day in dates if day.weekday() < 5 and day not in holidays
    }

    assert artifact["source_classification"] == "OPERATOR_CONFIRMED_NOT_NSE_VERIFIED"
    assert set(artifact["open_dates"]) == expected_open
    assert set(artifact["closed_dates"]) == {day.isoformat() for day in holidays}
    assert artifact["special_sessions"] == []

    verified_at = datetime.fromisoformat(artifact["verified_at"])
    calendar = TradingCalendar(artifact)
    confirmed = calendar.evaluate(date(2027, 1, 25), checked_at=verified_at)
    assert confirmed.status is CalendarStatus.OPEN
    assert confirmed.provisional is False
    assert calendar.evaluate(date(2027, 1, 26), checked_at=verified_at).status is CalendarStatus.CLOSED
    assert calendar.evaluate(date(2027, 1, 30), checked_at=verified_at).status is CalendarStatus.CLOSED
    later = calendar.evaluate(
        date(2027, 1, 25), checked_at=verified_at + timedelta(days=7, seconds=1)
    )
    assert later.status is CalendarStatus.OPEN


def test_2027_calendar_has_exactly_the_ten_operator_holidays_and_requested_dates():
    artifact = json.loads(
        Path("data/mission04/nse_trading_calendar_2027.json").read_text(
            encoding="utf-8"
        )
    )
    holiday_dates = {item["date"] for item in artifact["holidays"]}
    expected_holidays = {
        "2027-01-26",
        "2027-03-10",
        "2027-03-22",
        "2027-03-26",
        "2027-04-14",
        "2027-04-15",
        "2027-04-19",
        "2027-05-17",
        "2027-06-16",
        "2027-10-29",
    }
    calendar = TradingCalendar.from_file(
        "data/mission04/nse_trading_calendar_2027.json",
    )
    checked_at = datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc)

    assert artifact["calendar_type"] == "PROVISIONAL_OPERATOR_PROVIDED"
    assert holiday_dates == expected_holidays
    holiday = calendar.evaluate(date(2027, 1, 26), checked_at=checked_at)
    open_day = calendar.evaluate(date(2027, 1, 27), checked_at=checked_at)
    assert holiday.status is CalendarStatus.CLOSED
    assert holiday.provisional is True
    assert open_day.status is CalendarStatus.OPEN
    assert open_day.provisional is True


@pytest.mark.parametrize(
    "payload",
    [
        {"year": 2027, "calendar_type": "OFFICIAL", "timezone": "Asia/Kolkata", "default_weekday_rule": "MONDAY_FRIDAY", "holidays": []},
        {"year": 2027, "calendar_type": "PROVISIONAL_OPERATOR_PROVIDED", "timezone": "UTC", "default_weekday_rule": "MONDAY_FRIDAY", "holidays": []},
        {"year": 2027, "calendar_type": "PROVISIONAL_OPERATOR_PROVIDED", "timezone": "Asia/Kolkata", "default_weekday_rule": "MONDAY_FRIDAY", "holidays": [{"date": "2027-01-26", "name": "Republic"}, {"date": "2027-01-26", "name": "Duplicate"}]},
        {"year": 2028, "calendar_type": "PROVISIONAL_OPERATOR_PROVIDED", "timezone": "Asia/Kolkata", "default_weekday_rule": "MONDAY_FRIDAY", "holidays": [{"date": "2027-01-26", "name": "Wrong year"}]},
    ],
)
def test_malformed_simple_calendar_fails_closed(tmp_path, payload):
    path = tmp_path / "nse_trading_calendar_2027.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    calendar = TradingCalendar.from_file(path)

    result = calendar.evaluate(
        date(2027, 1, 25),
        checked_at=datetime(2027, 1, 25, 8, 0, tzinfo=timezone.utc),
    )

    assert result.status is CalendarStatus.UNVERIFIED
