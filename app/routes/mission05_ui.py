from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.private_client import private_auth_client
from app.mission04.repository import RepositoryError
from app.mission04.models import Direction
from app.mission05.database import Mission05DatabaseError
from app.mission05.option_ledger import OptionLedger
from app.routes.mission04_ui import (
    MISSION04_DESCRIPTION,
    MISSION04_STYLES,
    MISSION04_UI_HTML,
    MISSION04_UI_SCRIPT,
    IST,
    activity_day,
    activity_days,
    mission_status,
)


router = APIRouter(prefix="/api/mission05", tags=["mission05 dashboard"])
logger = logging.getLogger(__name__)


def _repository(request: Request):
    repository = getattr(request.app.state, "mission05_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Mission 05 activity is unavailable.")
    return repository


@router.get("/status", dependencies=[Depends(private_auth_client)])
def status(request: Request):
    repository = _repository(request)
    result = mission_status(
        request, repository,
        reminder_repository=getattr(request.app.state, "mission04_repository", None),
    )
    try:
        latest = repository.latest_setup_for_date(datetime.now(timezone.utc).astimezone(IST).date())
    except (Mission05DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("mission05_setup_status_unavailable category=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Mission 05 status is unavailable.") from exc
    if latest is not None:
        timestamp = latest.isoformat()
        previous = result["last_trading_evaluation"]
        if previous is None or latest > datetime.fromisoformat(previous):
            result["last_trading_evaluation"] = timestamp
            result["last_evaluation"] = timestamp
        if result["today_signal_count"] is None:
            result["today_signal_count"] = 0
        result["scan_evaluation_status"] = "AVAILABLE"
    try:
        trades = OptionLedger(repository).for_date(datetime.now(timezone.utc).astimezone(IST).date())
        active = next((trade for trade in reversed(trades)
                       if trade.status in ("OPEN", "RECOVERY_REQUIRED")), None)
        if active is not None:
            rendered = _option_trade(active)
            remaining = sum(lot.exit_at is None for lot in active.lots)
            latest_is_fresh = (
                active.latest_price_at is not None
                and timedelta(0) <= datetime.now(timezone.utc) - active.latest_price_at <= timedelta(seconds=30)
            )
            unrealized = (
                (active.latest_price - active.entry_price) * active.contract.lot_size * remaining
                if latest_is_fresh and active.latest_price is not None else None
            )
            realized = sum(
                (lot.exit_price - active.entry_price) * active.contract.lot_size
                for lot in active.lots if lot.exit_price is not None
            )
            result["position"] = {
                "state": active.status, "direction": active.direction.value,
                "contract": active.contract.symbol, "option_type": active.contract.option_type,
                "strike": active.contract.strike, "expiry": active.contract.expiry.isoformat(),
                "quantity": remaining * active.contract.lot_size,
                "entry_spot": float(active.entry_spot), "entry_price": float(active.entry_price),
                "latest_price": float(active.latest_price) if latest_is_fresh else None,
                "stop_loss": (
                    "Opposite HA/DWMA breakout; lot 2 trailing stop: "
                    f"{rendered['lots'][1]['trailing_floor']} spot"
                    if rendered["lots"][1]["trailing_floor"] is not None
                    else "Opposite HA/DWMA breakout; lot 2 trails 30 spot points after +50"
                ),
                "target": rendered["target_price"], "pnl": None,
                "gross_pnl": float(realized + unrealized) if unrealized is not None else None,
                "lot_status": {
                    "remaining_lots": remaining, "first_target": rendered["lots"][0]["target_price"],
                    "first_target_exited": active.lots[0].exit_at is not None,
                    "trailing_floor": rendered["lots"][1]["trailing_floor"],
                },
            }
            result["monitoring_gap_unverified"] = active.status == "RECOVERY_REQUIRED"
    except (Mission05DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("mission05_option_status_unavailable category=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Mission 05 option status is unavailable.") from exc
    return result


@router.get("/activity/days", dependencies=[Depends(private_auth_client)])
def days(request: Request, offset: int = Query(default=0, ge=0), limit: int = Query(default=10, ge=1, le=99)):
    return activity_days(_repository(request), offset=offset, limit=limit, mission="05")


@router.get("/activity/{activity_date}", dependencies=[Depends(private_auth_client)])
def day(
    activity_date: date, request: Request,
    offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=99),
):
    repository = _repository(request)
    result = activity_day(repository, activity_date, offset=offset, limit=limit, mission="05")
    try:
        result["trades"].extend(_option_trade(trade) for trade in OptionLedger(repository).for_date(activity_date))
    except (Mission05DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError) as exc:
        logger.warning("mission05_option_activity_unavailable category=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Mission 05 option activity is unavailable.") from exc
    return result


def _option_trade(trade):
    sign = 1 if trade.direction is Direction.LONG else -1
    lots = []
    for lot in trade.lots:
        target = trade.entry_spot + Decimal(sign * (50 if lot.number == 1 else 100))
        floor = (
            trade.peak_spot - Decimal(sign * 30)
            if lot.number == 2 and trade.peak_spot is not None else None
        )
        lots.append({
            "lot_number": lot.number, "quantity": trade.contract.lot_size,
            "state": "CLOSED" if lot.exit_at else trade.status,
            "entry_at": trade.entry_at.isoformat(), "entry_spot_price": float(trade.entry_spot),
            "entry_option_price": float(trade.entry_price), "target_price": float(target),
            "stop_loss": "Opposite HA/DWMA breakout",
            "trailing_floor": float(floor) if floor is not None else None,
            "exit_at": lot.exit_at.isoformat() if lot.exit_at else None,
            "exit_spot_price": float(lot.exit_spot) if lot.exit_spot is not None else None,
            "exit_option_price": float(lot.exit_price) if lot.exit_price is not None else None,
            "exit_reason": lot.reason,
            "gross_pnl": float((lot.exit_price - trade.entry_price) * trade.contract.lot_size)
            if lot.exit_price is not None else None,
        })
    realized = [lot["gross_pnl"] for lot in lots if lot["gross_pnl"] is not None]
    return {
        "instrument_kind": "OPTION", "trading_date": trade.trading_date.isoformat(),
        "direction": trade.direction.value, "state": trade.status, "contract": trade.contract.symbol,
        "option_type": trade.contract.option_type, "strike": trade.contract.strike,
        "expiry": trade.contract.expiry.isoformat(), "quantity": 2 * trade.contract.lot_size,
        "entry_price": float(trade.entry_price), "entry_at": trade.entry_at.isoformat(),
        "spot_entry_price": float(trade.entry_spot), "target_basis": "SPOT",
        "target_price": float(trade.entry_spot + Decimal(sign * 100)),
        "gross_pnl": sum(realized) if realized else None, "lots": lots,
        "monitoring_gap_unverified": trade.status == "RECOVERY_REQUIRED",
    }


MISSION05_STYLES = MISSION04_STYLES.replace("mission04", "mission05")
MISSION05_DESCRIPTION = (
    "A 15-minute NIFTY 50 spot HA/DWMA(10) crossover and live breakout trigger two paper option lots.<br>"
    "Buy CE for LONG at rounded spot +100, or PE for SHORT at rounded spot -100, using next week's expiry.<br>"
    "Lot 1 targets +50 spot points; lot 2 targets +100 and trails by 30 points after +50.<br>"
    "Opposite breakouts stop remaining lots; one reversal is allowed by 12:45 IST. Square off at 15:00 IST."
)
MISSION05_UI_HTML = (
    MISSION04_UI_HTML.replace("mission04", "mission05")
    .replace("MISSION 04", "MISSION 05")
    .replace("NIFTY 50 INTRABAR FUTURES ROVER", "NIFTY 50 INTRABAR OPTIONS PANTHER")
    .replace(MISSION04_DESCRIPTION, MISSION05_DESCRIPTION)
    .replace("Last reminder status:", "Shared login reminder status:")
    .replace("Entry price</span>", "Entry option premium</span>")
    .replace(
        '<article class="mission05-card"><span>Entry option premium',
        '<article class="mission05-card"><span>Option contract</span><strong id="mission05-contract">UNAVAILABLE</strong></article>'
        '<article class="mission05-card"><span>Entry spot reference</span><strong id="mission05-entry-spot">UNAVAILABLE</strong></article>'
        '<article class="mission05-card"><span>Current option premium</span><strong id="mission05-option-price">UNAVAILABLE</strong></article>'
        '<article class="mission05-card"><span>Open quantity</span><strong id="mission05-quantity">UNAVAILABLE</strong></article>'
        '<article class="mission05-card"><span>Entry option premium',
    )
)
MISSION05_UI_SCRIPT = (
    MISSION04_UI_SCRIPT.replace("mission04", "mission05")
    .replace("Mission 04", "Mission 05")
    .replace(
        "event.severity ? '· '+event.severity : ''",
        "event.severity ? '· '+event.severity : '',"
        "event.payload ? '· '+JSON.stringify(event.payload) : ''",
    )
    .replace(
        "['Futures contract',trade.contract],['Entry quantity',trade.quantity]",
        "[trade.instrument_kind === 'OPTION' ? 'Option contract' : 'Futures contract',trade.contract],"
        "...(trade.instrument_kind === 'OPTION' ? "
        "[['Option type',trade.option_type],['Strike',trade.strike],['Expiry',trade.expiry]] : []),"
        "['Entry quantity',trade.quantity]",
    )
    .replace(
        "['Entry spot reference',lot.entry_spot_price],['Entry futures price',lot.entry_futures_price]",
        "['Entry spot reference',lot.entry_spot_price],"
        "[trade.instrument_kind === 'OPTION' ? 'Entry option premium' : 'Entry futures price',"
        "trade.instrument_kind === 'OPTION' ? lot.entry_option_price : lot.entry_futures_price]",
    )
    .replace(
        "['Exit futures price',exitValue(lot.exit_futures_price)]",
        "[trade.instrument_kind === 'OPTION' ? 'Exit option premium' : 'Exit futures price',"
        "exitValue(trade.instrument_kind === 'OPTION' ? lot.exit_option_price : lot.exit_futures_price)]",
    )
    .replace(
        "const position=data.position || {};",
        "const position=data.position || {};"
        "byId('mission05-contract').textContent=position.contract ? "
        "position.contract+' · '+displayValue(position.option_type)+' · '+displayValue(position.strike)+' · '+displayValue(position.expiry) : 'UNAVAILABLE';"
        "byId('mission05-entry-spot').textContent=displayValue(position.entry_spot);"
        "byId('mission05-option-price').textContent=displayValue(position.latest_price);"
        "byId('mission05-quantity').textContent=displayValue(position.quantity);",
    )
)
