from datetime import datetime, time, timezone
from decimal import Decimal, InvalidOperation
import logging
import sqlite3
import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth.private_client import private_auth_client
from app.mission04.database import Mission04DatabaseError
from app.mission04.models import utc_iso
from app.mission04.repository import RepositoryError
from app.mission06.core import Mission06Store


router = APIRouter(prefix="/api/mission-performance", tags=["mission performance"])
logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def _historical_performance(repository, mission: Literal["04", "05"], now: datetime):
    today = now.astimezone(IST).date()
    cutoff = utc_iso(datetime.combine(today, time.min, tzinfo=IST))
    total = Decimal("0")
    closed_lots = 0

    def add(entry, exit_price, quantity, direction):
        nonlocal total, closed_lots
        entry_value, exit_value = Decimal(str(entry)), Decimal(str(exit_price))
        if (
            not entry_value.is_finite() or not exit_value.is_finite()
            or entry_value <= 0 or exit_value <= 0 or quantity <= 0
            or direction not in ("LONG", "SHORT")
        ):
            raise RepositoryError("Invalid historical trade values.")
        sign = 1 if direction == "LONG" else -1
        total += sign * (exit_value - entry_value) * quantity
        closed_lots += 1

    with repository.database.connection(read_only=True) as connection:
        connection.execute("BEGIN")
        for row in connection.execute(
            """
            SELECT entry_price, exit_price, quantity, direction
            FROM paper_trades
            WHERE trading_date < ? AND exit_at < ? AND quantity = lot_size
            """,
            (today.isoformat(), cutoff),
        ):
            add(row["entry_price"], row["exit_price"], row["quantity"], row["direction"])

        if mission == "04":
            invalid = connection.execute(
                """
                SELECT 1 FROM paper_trades AS t
                LEFT JOIN mission04_lot_exits AS l ON t.trade_id = l.trade_id
                WHERE t.trading_date < ? AND t.quantity = 2 * t.lot_size
                GROUP BY t.trade_id
                HAVING (t.status LIKE 'CLOSED_%' AND COUNT(l.lot_number) != 2)
                    OR SUM(CASE WHEN l.quantity != t.lot_size THEN 1 ELSE 0 END) > 0
                LIMIT 1
                """,
                (today.isoformat(),),
            ).fetchone()
            if invalid:
                raise RepositoryError("Historical futures lot exits are incomplete or invalid.")
            rows = connection.execute(
                """
                SELECT t.entry_price, l.exit_price, l.quantity, t.direction
                FROM mission04_lot_exits AS l
                JOIN paper_trades AS t ON t.trade_id = l.trade_id
                WHERE t.trading_date < ? AND l.exit_at < ?
                  AND t.quantity = 2 * t.lot_size
                """,
                (today.isoformat(), cutoff),
            )
            for row in rows:
                add(row["entry_price"], row["exit_price"], row["quantity"], row["direction"])
        else:
            invalid = connection.execute(
                """
                SELECT 1 FROM mission05_option_trades AS t
                LEFT JOIN mission05_option_lots AS l ON t.trade_id = l.trade_id
                WHERE t.trading_date < ?
                GROUP BY t.trade_id
                HAVING COUNT(l.lot_number) != 2
                    OR (t.status = 'CLOSED' AND COUNT(l.exit_at) != 2)
                LIMIT 1
                """,
                (today.isoformat(),),
            ).fetchone()
            if invalid:
                raise RepositoryError("Historical option lots are incomplete.")
            rows = connection.execute(
                """
                SELECT t.entry_price, l.exit_price, t.lot_size
                FROM mission05_option_lots AS l
                JOIN mission05_option_trades AS t ON t.trade_id = l.trade_id
                WHERE t.trading_date < ? AND l.exit_at < ?
                """,
                (today.isoformat(), cutoff),
            )
            for row in rows:
                add(row["entry_price"], row["exit_price"], row["lot_size"], "LONG")

    return {"gross_pnl": str(total), "closed_lots": closed_lots, "before_date": today.isoformat()}


def _mission06_historical_performance(store: Mission06Store, now: datetime):
    today = now.astimezone(IST).date()
    cutoff = datetime.combine(today, time.min, tzinfo=IST)
    total = Decimal("0")
    closed_lifecycles = 0
    for position in store.load_positions():
        if position.closed_at is None or position.closed_at >= cutoff:
            continue
        if position.entry_at.astimezone(IST).date() >= today:
            continue
        total += position.gross_pnl
        closed_lifecycles += 1
    return {
        "gross_pnl": str(total),
        "closed_lots": closed_lifecycles,
        "before_date": today.isoformat(),
    }


@router.get("/{mission}", dependencies=[Depends(private_auth_client)])
def historical_performance(mission: Literal["04", "05", "06"], request: Request):
    if mission == "06":
        path = Path(os.getenv(
            "MISSION06_DATABASE_PATH",
            "/var/lib/nexus-mobile/analysis/runs/mission06/mission06.sqlite3",
        ))
        try:
            return _mission06_historical_performance(Mission06Store(path), datetime.now(timezone.utc))
        except (sqlite3.Error, OSError, ValueError, TypeError, InvalidOperation) as exc:
            logger.warning("mission06_historical_pnl_unavailable category=%s", type(exc).__name__)
            raise HTTPException(
                status_code=503, detail="Mission 06 historical P&L is unavailable."
            ) from exc
    repository = getattr(request.app.state, f"mission{mission}_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail=f"Mission {mission} historical P&L is unavailable.")
    try:
        return _historical_performance(repository, mission, datetime.now(timezone.utc))
    except (Mission04DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError, TypeError, InvalidOperation) as exc:
        logger.warning("mission%s_historical_pnl_unavailable category=%s", mission, type(exc).__name__)
        raise HTTPException(
            status_code=503, detail=f"Mission {mission} historical P&L is unavailable."
        ) from exc
