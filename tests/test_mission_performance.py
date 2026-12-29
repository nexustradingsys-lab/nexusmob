from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mission04.database import Mission04Database
from app.mission04.models import Direction
from app.mission04.repository import Mission04Repository
from app.mission05.database import Mission05Database
from app.mission05.repository import Mission05Repository
from app.routes import mission_performance
from app.mission06.core import Mission06Store
from app.routes.mobile import router as mobile_router
from tests.mission04.conftest import make_trade


NOW = datetime(2026, 12, 28, 4, tzinfo=timezone.utc)
BEFORE_MIDNIGHT = "2026-12-27T18:29:59.999999Z"
MIDNIGHT = "2026-12-27T18:30:00.000000Z"


def _insert_future(connection, number, trading_date, direction, quantity, exit_price=None, exit_at=None):
    trade = replace(
        make_trade(
            trade_id=f"trade-{number}", session_id=f"session-{number}",
            signal_id=f"signal-{number}", trading_date=trading_date, direction=direction,
        ),
        quantity=quantity,
    )
    Mission04Repository._insert_trade(connection, trade)
    if exit_price is not None:
        connection.execute(
            "UPDATE paper_trades SET status='CLOSED_TARGET', exit_price=?, exit_at=?, "
            "exit_reason='TARGET' WHERE trade_id=?",
            (exit_price, exit_at, trade.trade_id),
        )
    return trade.trade_id


def _insert_lot(connection, trade_id, number, price, timestamp):
    connection.execute(
        "INSERT INTO mission04_lot_exits "
        "(trade_id, lot_number, quantity, exit_price, exit_at, reason) "
        "VALUES (?, ?, 65, ?, ?, 'TARGET_50')",
        (trade_id, number, price, timestamp),
    )


def _insert_option(connection, number, trading_date, direction, prices):
    trade_id = f"option-{number}"
    connection.execute(
        """
        INSERT INTO mission05_option_trades (
            trade_id, session_id, trading_date, signal_id, direction, status, symbol,
            instrument_token, expiry, strike, option_type, lot_size, tick_size,
            entry_price, entry_spot, entry_at
        ) VALUES (?, ?, ?, ?, ?, 'OPEN', 'TEST', 1, '2027-01-05', 25000, ?,
                  65, '0.05', '100', '25000', '2026-12-20T05:00:00.000000Z')
        """,
        (trade_id, f"option-session-{number}", trading_date.isoformat(),
         f"option-signal-{number}", direction, "CE" if direction == "LONG" else "PE"),
    )
    for lot, (price, timestamp) in enumerate(prices, 1):
        connection.execute(
            "INSERT INTO mission05_option_lots "
            "(trade_id, lot_number, exit_price, exit_at, exit_reason) VALUES (?, ?, ?, ?, ?)",
            (trade_id, lot, price, timestamp, "TARGET_50" if price is not None else None),
        )


def test_historical_totals_include_closed_lots_and_legacy_trades_but_exclude_today(tmp_path):
    repo04 = Mission04Repository(Mission04Database(tmp_path / "04.sqlite3"))
    repo05 = Mission05Repository(Mission05Database(tmp_path / "05.sqlite3"))
    with repo04.database.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        _insert_future(connection, 1, date(2026, 12, 20), Direction.SHORT, 65, 24950, BEFORE_MIDNIGHT)
        trade = _insert_future(
            connection, 2, date(2026, 12, 21), Direction.LONG, 130, 25100, MIDNIGHT
        )
        _insert_lot(connection, trade, 1, 25020, BEFORE_MIDNIGHT)
        _insert_lot(connection, trade, 2, 25100, MIDNIGHT)
        partial = _insert_future(connection, 3, date(2026, 12, 22), Direction.LONG, 130)
        _insert_lot(connection, partial, 1, 25010, BEFORE_MIDNIGHT)
        _insert_future(connection, 4, date(2026, 12, 28), Direction.LONG, 65, 25100, BEFORE_MIDNIGHT)
        _insert_future(connection, 5, date(2026, 12, 29), Direction.LONG, 65, 25100, MIDNIGHT)
        connection.commit()
    with repo05.database.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        _insert_future(connection, 1, date(2026, 12, 20), Direction.LONG, 65, 25020, BEFORE_MIDNIGHT)
        _insert_option(connection, 1, date(2026, 12, 21), "LONG", [
            ("120.05", BEFORE_MIDNIGHT), ("200", MIDNIGHT),
        ])
        _insert_option(connection, 2, date(2026, 12, 22), "SHORT", [
            ("90", BEFORE_MIDNIGHT), (None, None),
        ])
        _insert_option(connection, 3, date(2026, 12, 28), "LONG", [
            ("200", BEFORE_MIDNIGHT), (None, None),
        ])
        connection.commit()

    result04 = mission_performance._historical_performance(repo04, "04", NOW)
    result05 = mission_performance._historical_performance(repo05, "05", NOW)
    assert result04 == {"gross_pnl": "5200.0", "closed_lots": 3, "before_date": "2026-12-28"}
    assert Decimal(result05["gross_pnl"]) == Decimal("1953.25")
    assert result05["closed_lots"] == 3
    before_ist_midnight = datetime(2026, 12, 27, 18, 29, tzinfo=timezone.utc)
    assert mission_performance._historical_performance(repo04, "04", before_ist_midnight) == {
        "gross_pnl": "0", "closed_lots": 0, "before_date": "2026-12-27",
    }


def test_historical_totals_are_not_limited_to_a_page(tmp_path):
    repo = Mission04Repository(Mission04Database(tmp_path / "04.sqlite3"))
    with repo.database.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        for index in range(125):
            trading_date = date(2026, 12, 27) - timedelta(days=index)
            _insert_future(
                connection, index, trading_date, Direction.LONG, 65, 25001, BEFORE_MIDNIGHT,
            )
        connection.commit()
    result = mission_performance._historical_performance(repo, "04", NOW)
    assert Decimal(result["gross_pnl"]) == Decimal(125 * 65)
    assert result["closed_lots"] == 125


def test_endpoint_is_private_and_reports_unavailable_ledgers(tmp_path, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(mission_performance, "datetime", FixedDatetime)
    app = FastAPI()
    app.include_router(mobile_router)
    app.state.mission04_repository = Mission04Repository(Mission04Database(tmp_path / "04.sqlite3"))
    app.state.mission05_repository = None
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/mission-performance/04").json() == {
            "gross_pnl": "0", "closed_lots": 0, "before_date": "2026-12-28",
        }
        assert client.get("/api/mission-performance/05").status_code == 503
    with TestClient(app, client=("8.8.8.8", 50000)) as client:
        assert client.get("/api/mission-performance/04").status_code == 403


def test_incomplete_closed_lots_are_not_reported_as_zero(tmp_path, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(mission_performance, "datetime", FixedDatetime)
    repo = Mission04Repository(Mission04Database(tmp_path / "04.sqlite3"))
    with repo.database.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        trade = _insert_future(
            connection, 1, date(2026, 12, 21), Direction.LONG, 130, 25100, BEFORE_MIDNIGHT
        )
        _insert_lot(connection, trade, 1, 25020, BEFORE_MIDNIGHT)
        connection.commit()
    app = FastAPI()
    app.include_router(mission_performance.router)
    app.state.mission04_repository = repo
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/mission-performance/04").status_code == 503


def test_incomplete_option_trade_is_unavailable(tmp_path, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(mission_performance, "datetime", FixedDatetime)
    repo = Mission05Repository(Mission05Database(tmp_path / "05.sqlite3"))
    with repo.database.connection() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        _insert_option(connection, 1, date(2026, 12, 21), "LONG", [
            ("120", BEFORE_MIDNIGHT), (None, None),
        ])
        connection.execute("DELETE FROM mission05_option_lots WHERE lot_number=2")
        connection.commit()
    app = FastAPI()
    app.include_router(mission_performance.router)
    app.state.mission05_repository = repo
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/mission-performance/05").status_code == 503


def test_mission06_historical_gross_excludes_today_and_open_positions(tmp_path):
    store = Mission06Store(tmp_path / "mission06.sqlite3")
    now = datetime(2026, 12, 29, 4, tzinfo=timezone.utc)
    from app.mission06.core import Position, Setup
    setup = Setup(
        symbol="TCS", direction="LONG", setup_at=now,
        setup_open=100, setup_high=101, setup_low=99, setup_close=100,
        ha_open=100, ha_high=101, ha_low=99, ha_close=100,
        dwma=99, trigger=101, instrument_token=123,
    )
    for index, (entry, closed, gross) in enumerate((
        (datetime(2026, 12, 27, 4, tzinfo=timezone.utc), datetime(2026, 12, 27, 9, tzinfo=timezone.utc), Decimal("500")),
        (datetime(2026, 12, 28, 4, tzinfo=timezone.utc), datetime(2026, 12, 28, 9, tzinfo=timezone.utc), Decimal("-200")),
        (datetime(2026, 12, 29, 4, tzinfo=timezone.utc), datetime(2026, 12, 29, 9, tzinfo=timezone.utc), Decimal("999")),
    ), 1):
        position = Position(
            symbol=f"TCS-{index}", direction="LONG", setup=setup,
            entry_spot=Decimal("100"), execution_price=Decimal("100"),
            slippage_pct=Decimal("0"), quantity=1, remaining=0,
            multiplier=Decimal("5"), target1=Decimal("100"), target2=Decimal("101"),
            entry_at=entry, closed_at=closed, gross_pnl=gross,
            lifecycle_id=f"test-{index}",
        )
        store.save_position(position)
    assert mission_performance._mission06_historical_performance(store, now) == {
        "gross_pnl": "300", "closed_lots": 2, "before_date": "2026-12-29",
    }
