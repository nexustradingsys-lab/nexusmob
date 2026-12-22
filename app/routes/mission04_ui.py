from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.private_client import private_auth_client
from app.mission04.calendar import CalendarResult, CalendarStatus, TradingCalendar
from app.mission04.database import Mission04DatabaseError
from app.mission04.models import MarketRole, Direction
from app.mission04.repository import RepositoryError


router = APIRouter(prefix="/api/mission04", tags=["mission04 dashboard"])
IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)
_CALENDAR_DIR = Path(__file__).resolve().parents[2] / "data" / "mission04"
_CALENDAR_2026_SOURCE_CLASSIFICATION = (
    "HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER"
)
_CALENDAR_2026_OPERATOR_CONFIRMATION = {
    "date": "2026-12-21",
    "classification": "OPERATOR_CONFIRMED",
    "reason": "Operator explicitly confirmed December 21, 2026 as a market-open day.",
}


def _activity_repository(request: Request):
    repository = getattr(request.app.state, "mission04_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Mission 04 activity is unavailable.")
    return repository


@router.get("/activity/days", dependencies=[Depends(private_auth_client)])
def mission04_activity_days(
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=10, ge=1, le=99),
):
    return activity_days(_activity_repository(request), offset=offset, limit=limit)


def activity_days(repository, *, offset: int, limit: int, mission: str = "04"):
    try:
        days = repository.activity_dates(limit=limit + 1, offset=offset)
    except (Mission04DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("mission%s_activity_days_unavailable category=%s", mission, type(exc).__name__)
        raise HTTPException(status_code=503, detail=f"Mission {mission} activity is unavailable.") from exc
    return {
        "days": [day.isoformat() for day in days[:limit]],
        "has_more": len(days) > limit,
        "next_offset": offset + min(len(days), limit),
    }


@router.get("/activity/{activity_date}", dependencies=[Depends(private_auth_client)])
def mission04_activity_day(
    activity_date: date,
    request: Request,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=99),
):
    return activity_day(_activity_repository(request), activity_date, offset=offset, limit=limit)


def activity_day(repository, activity_date: date, *, offset: int, limit: int, mission: str = "04"):
    try:
        if mission == "05":
            events, trade_ids = repository.activity_for_day(
                activity_date, limit=limit + 1, offset=offset, include_payload=True
            )
        else:
            events, trade_ids = repository.activity_for_day(
                activity_date, limit=limit + 1, offset=offset
            )
        trades = []
        for trade_id in trade_ids:
            trade = repository.get_trade(trade_id)
            if trade is None:
                raise RepositoryError("Activity references a missing trade.")
            gross_pnl = None
            if trade.exit_price is not None:
                points = Decimal(str(trade.exit_price)) - Decimal(str(trade.entry_price))
                if trade.direction is Direction.SHORT:
                    points = -points
                gross_pnl = float(points * trade.quantity)
            trades.append({
                "trading_date": trade.trading_date.isoformat(),
                "direction": trade.direction.value,
                "state": trade.state.value,
                "contract": trade.contract.tradingsymbol,
                "quantity": trade.quantity,
                "entry_price": trade.entry_price,
                "entry_at": trade.entry_at.isoformat(),
                "spot_entry_price": trade.spot_entry_price,
                "target_price": trade.target_price,
                "target_basis": trade.target_basis,
                "exit_price": trade.exit_price,
                "exit_at": trade.exit_at.isoformat() if trade.exit_at is not None else None,
                "exit_reason": trade.exit_reason.value if trade.exit_reason is not None else None,
                "gross_pnl": gross_pnl,
                "monitoring_gap_unverified": repository.trade_has_unverified_monitoring_gap(
                    trade.trade_id
                ),
            })
    except OverflowError as exc:
        raise HTTPException(status_code=422, detail="Activity date is out of range.") from exc
    except (Mission04DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.warning("mission%s_activity_day_unavailable category=%s", mission, type(exc).__name__)
        raise HTTPException(status_code=503, detail=f"Mission {mission} activity is unavailable.") from exc
    return {
        "date": activity_date.isoformat(),
        "trades": trades,
        "events": events[:limit],
        "has_more": len(events) > limit,
        "next_offset": offset + min(len(events), limit),
    }


def _calendar_result(
    trading_date: date,
    checked_at: datetime,
) -> CalendarResult | None:
    if trading_date.year == 2026:
        path = _CALENDAR_DIR / "nse_equity_derivatives_calendar_2026.json"
    else:
        path = _CALENDAR_DIR / f"nse_trading_calendar_{trading_date.year}.json"
    if not path.is_file():
        return None
    calendar = TradingCalendar.from_file(path)
    return calendar.evaluate(trading_date, checked_at=checked_at)


@router.get(
    "/status",
    dependencies=[Depends(private_auth_client)],
)
def mission04_status(request: Request):
    return mission_status(request, getattr(request.app.state, "mission04_repository", None))


def mission_status(request: Request, repository, *, reminder_repository=None):
    now = datetime.now(timezone.utc).astimezone(IST)
    today = now.date()
    kite_auth = getattr(request.app.state, "kite_auth", None)

    kite_status = (
        kite_auth.status()
        if kite_auth is not None
        else {
            "configured": False,
            "authenticated": False,
            "session_valid": False,
            "action_required": "UNAVAILABLE",
        }
    )

    dashboard = None
    recent_signals = ()
    recent_events = []
    reminder_status = None
    last_trading_evaluation = None
    last_successful_reminder_evaluation = None
    active_trade = None
    today_signal_count = None
    scan_evaluation_status = "UNAVAILABLE"
    stop_loss = None
    pnl = None
    worker_lease_active = None
    monitoring_gap_unverified = None

    if repository is not None:
        try:
            worker_lease_active = repository.worker_lease_is_active()
        except (Mission04DatabaseError, RepositoryError, sqlite3.Error, OSError, ValueError) as exc:
            logger.warning(
                "mission04_worker_lease_status_unavailable category=%s",
                type(exc).__name__,
            )
        try:
            dashboard = repository.dashboard(today)
            active_trade = dashboard.active_trade
            today_trade = repository.get_trade_by_date(today)
            if today_trade is not None:
                monitoring_gap_unverified = repository.trade_has_unverified_monitoring_gap(
                    today_trade.trade_id
                )
            recent_signals = repository.recent_signals(limit=20)
            (
                last_trading_evaluation,
                today_signal_count,
            ) = repository.evaluation_summary_for_date(today)
            scan_evaluation_status = (
                "AVAILABLE"
                if last_trading_evaluation is not None
                else "NO_SCAN"
            )
            if active_trade is not None:
                snapshot = repository.latest_trade_snapshot(
                    active_trade.trade_id,
                    role=MarketRole.FUTURES,
                )
                if snapshot is not None:
                    pnl = (
                        snapshot.last_price - active_trade.entry_price
                        if active_trade.direction is Direction.LONG
                        else active_trade.entry_price - snapshot.last_price
                    )
            for trade in repository.trade_history(limit=10).trades:
                for event in repository.trade_events(trade.trade_id)[-5:]:
                    recent_events.append(
                        {
                            "timestamp": event.occurred_at.isoformat(),
                            "type": event.event_type.value,
                            "direction": trade.direction.value,
                        }
                    )
            for system_event in repository.system_events(limit=20):
                recent_events.append(
                    {
                        "timestamp": system_event.occurred_at.isoformat(),
                        "type": system_event.event_type,
                        "severity": system_event.severity.value,
                    }
                )
            reminder_source = reminder_repository or repository
            reminder = reminder_source.scheduler_task(today, "POWER_UP_REMINDER")
            if reminder is not None:
                reminder_status = reminder.status.value
                if reminder_status == "SUCCEEDED":
                    last_successful_reminder_evaluation = reminder.completed_at
        except Exception as exc:
            logger.warning(
                "mission04_dashboard_status_unavailable category=%s",
                type(exc).__name__,
            )
            dashboard = None
            recent_signals = ()
            recent_events = []
            reminder_status = None
            last_trading_evaluation = None
            last_successful_reminder_evaluation = None
            active_trade = None
            today_signal_count = None
            scan_evaluation_status = "UNAVAILABLE"
            stop_loss = None
            pnl = None
            monitoring_gap_unverified = None

    recent_events.sort(key=lambda item: item["timestamp"], reverse=True)

    current_year_result = _calendar_result(today, now)
    future_year_probe = _calendar_result(date(2027, 1, 4), now)
    eligibility_status = "UNAVAILABLE"
    if current_year_result is not None:
        if current_year_result.status is CalendarStatus.OPEN:
            eligibility_status = "TRADING_DAY"
        elif current_year_result.status is CalendarStatus.CLOSED:
            eligibility_status = "CLOSED"
    if current_year_result is not None:
        year_2026_status = current_year_result.status.value
    elif today.year == 2026:
        year_2026_status = "UNAVAILABLE"
    else:
        year_2026_status = "NOT_CURRENT_YEAR"
    if (
        future_year_probe is None
        or not future_year_probe.provisional
        or future_year_probe.status is CalendarStatus.UNVERIFIED
    ):
        year_2027_status = "UNAVAILABLE"
    elif today.year < 2027:
        year_2027_status = "PROVISIONAL - READY FOR FUTURE-YEAR USE"
    elif today.year == 2027:
        year_2027_status = "PROVISIONAL - CURRENT YEAR"
    else:
        year_2027_status = "PROVISIONAL - REFERENCE YEAR"

    if worker_lease_active is None:
        engine_status = "UNAVAILABLE"
    elif worker_lease_active:
        engine_status = "ACTIVE WORKER LEASE"
    else:
        engine_status = "NO ACTIVE WORKER LEASE"
    if dashboard is not None and dashboard.session is not None:
        engine_status += f" · LAST SESSION: {dashboard.session.state.value.replace('_', ' ')}"

    return {
        "engine_status": engine_status,
        "paper_mode": "PAPER TRADING ONLY",
        "kite": {
            "configured": bool(kite_status.get("configured")),
            "authenticated": bool(kite_status.get("authenticated")),
            "session_valid": bool(kite_status.get("session_valid")),
        },
        "calendar": {
            "year_2026": {
                "status": year_2026_status,
                "source_classification": _CALENDAR_2026_SOURCE_CLASSIFICATION,
                "operator_confirmation": _CALENDAR_2026_OPERATOR_CONFIRMATION,
                "designation": (
                    "CURRENT YEAR"
                    if today.year == 2026
                    else "REFERENCE YEAR"
                ),
            },
            "year_2027": {
                "status": year_2027_status,
                "type": "PROVISIONAL_OPERATOR_PROVIDED",
            },
            "trading_eligibility": {
                "date": today.isoformat(),
                "status": eligibility_status,
                "calendar_year": today.year,
                "verification_classification": (
                    current_year_result.verification_classification
                    if current_year_result is not None
                    else None
                ),
                "verification_reason": (
                    current_year_result.verification_reason
                    if current_year_result is not None
                    else None
                ),
            },
            "status": eligibility_status,
            "type": (
                "PROVISIONAL_OPERATOR_PROVIDED"
                if today.year == 2027
                else (
                    _CALENDAR_2026_SOURCE_CLASSIFICATION
                    if today.year == 2026
                    else "UNAVAILABLE"
                )
            ),
            "year": today.year,
        },
        "last_trading_evaluation": (
            last_trading_evaluation.isoformat()
            if last_trading_evaluation is not None
            else None
        ),
        "last_evaluation": (
            last_trading_evaluation.isoformat()
            if last_trading_evaluation is not None
            else None
        ),
        "last_successful_reminder_evaluation": (
            last_successful_reminder_evaluation.isoformat()
            if last_successful_reminder_evaluation is not None
            else None
        ),
        "position": {
            "state": active_trade.state.value if active_trade is not None else None,
            "direction": active_trade.direction.value if active_trade is not None else None,
            "entry_price": active_trade.entry_price if active_trade is not None else None,
            "stop_loss": stop_loss,
            "target": active_trade.target_price if active_trade is not None else None,
            "pnl": pnl,
        },
        "today_signal_count": today_signal_count,
        "scan_evaluation_status": scan_evaluation_status,
        "monitoring_gap_unverified": monitoring_gap_unverified,
        "recent_signals": [
            {
                "timestamp": signal.opportunity_at.isoformat(),
                "direction": signal.direction.value,
                "strategy_version": signal.strategy_version,
            }
            for signal in recent_signals[:10]
        ],
        "recent_events": recent_events[:20],
        "reminder_status": reminder_status,
        "safety": {
            "paper_only": True,
            "live_orders": False,
            "provisional_calendar": True,
            "worker_started": worker_lease_active,
        },
    }


MISSION04_UI_HTML = """
<main id="mission04-rover-screen" class="workspace" hidden>
  <div class="workspace-top">
    <button class="nexus-button" type="button" data-home aria-label="Back to Nexus home">← HOME</button>
    <div>
      <h1 class="workspace-title">MISSION 04 — NIFTY 50 DWMA ROVER</h1>
      <p class="workspace-description">NIFTY 50 spot-based DWMA Heikin-Ashi paper-trading engine.</p>
    </div>
  </div>
  <div class="workspace-content mission04-screen">
    <section class="panel" aria-labelledby="mission04-status-title">
      <h2 id="mission04-status-title">Status</h2>
      <div class="mission04-grid">
        <article class="mission04-card"><span>Engine status</span><strong id="mission04-engine-status">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Paper mode</span><strong id="mission04-paper-mode">PAPER TRADING ONLY</strong></article>
        <article class="mission04-card"><span>Kite authentication</span><strong id="mission04-kite-status">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>2026 calendar</span><strong id="mission04-calendar-2026">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>2027 calendar</span><strong id="mission04-calendar-2027">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Trading eligibility</span><strong id="mission04-trading-eligibility">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Last trading evaluation</span><strong id="mission04-last-trading-evaluation">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Last successful reminder evaluation</span><strong id="mission04-last-reminder-evaluation">UNAVAILABLE</strong></article>
      </div>
    </section>
    <section class="panel" aria-labelledby="mission04-trading-title">
      <h2 id="mission04-trading-title">Trading</h2>
      <div class="mission04-grid">
        <article class="mission04-card"><span>Current paper position</span><strong id="mission04-position">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Entry price</span><strong id="mission04-entry-price">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Stop-loss</span><strong id="mission04-stop-loss">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Target</span><strong id="mission04-target">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Current P&amp;L</span><strong id="mission04-pnl">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Today&apos;s signal count</span><strong id="mission04-signal-count">UNAVAILABLE</strong></article>
        <article class="mission04-card"><span>Quote history</span><strong id="mission04-monitoring-gap">UNAVAILABLE</strong></article>
      </div>
    </section>
    <section class="panel" aria-labelledby="mission04-activity-title">
      <h2 id="mission04-activity-title">Activity</h2>
      <h3>Recent paper-trading events</h3>
      <div id="mission04-recent-events" class="mission04-list" aria-live="polite"><p class="scanner-muted">UNAVAILABLE</p></div>
      <button id="mission04-older-days" type="button" hidden>Load older dates</button>
      <h3>Recent signals</h3>
      <div id="mission04-recent-signals" class="mission04-list"><p class="scanner-muted">UNAVAILABLE</p></div>
      <p class="mission04-muted">Last reminder status: <strong id="mission04-reminder-status">UNAVAILABLE</strong></p>
    </section>
    <section class="panel mission04-safety" aria-labelledby="mission04-safety-title">
      <h2 id="mission04-safety-title">Safety</h2>
      <ul>
        <li>PAPER TRADING ONLY</li>
        <li>No live broker orders</li>
        <li>Provisional 2027 calendar</li>
        <li>Worker lease status may remain active until expiry after an unexpected stop</li>
      </ul>
    </section>
  </div>
</main>
"""


MISSION04_STYLES = """
.mission04-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.mission04-card{min-height:82px;padding:14px;border:1px solid var(--line);border-radius:10px;background:rgba(7,21,33,.88)}
.mission04-card span{display:block;color:var(--muted);font-size:.68rem;letter-spacing:.12em;text-transform:uppercase}
.mission04-card strong{display:block;margin-top:8px;font-size:.88rem}
.mission04-list{min-height:48px}
.mission04-list p{margin:6px 0}
.mission04-activity-day{margin:10px 0;border:1px solid var(--line);border-radius:10px;background:rgba(7,21,33,.88)}
.mission04-activity-day summary{padding:14px;cursor:pointer;font-weight:600}
.mission04-activity-day summary:focus-visible{outline:2px solid var(--cyan);outline-offset:3px}
.mission04-activity-content{padding:0 14px 14px}
.mission04-activity-content h4{margin:12px 0 8px}
.mission04-trade-details{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin:0}
.mission04-trade-details div{min-width:0}
.mission04-trade-details dt{color:var(--muted);font-size:.75rem}
.mission04-trade-details dd{margin:4px 0 0;overflow-wrap:anywhere}
.mission04-activity-events{padding-left:22px}
.mission04-activity-events li{margin:7px 0;overflow-wrap:anywhere}
.mission04-activity-warning{color:#ffd4a3}
.mission04-muted{color:var(--muted)}
.mission04-safety{border-color:#62e5ff55}
@media(max-width:720px){.mission04-grid{grid-template-columns:1fr}.mission04-card{min-height:72px}}
"""


MISSION04_UI_SCRIPT = """
(() => {
  const byId = id => document.getElementById(id);
  const formatIst = value => {
    if(typeof value !== 'string' || !/(?:Z|[+-][0-9]{2}:[0-9]{2})$/i.test(value)) return 'UNAVAILABLE';
    const date = new Date(value);
    if(Number.isNaN(date.getTime())) return 'UNAVAILABLE';
    return new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'medium'}).format(date)+' IST';
  };
  const element = (tag,text,className) => {
    const node=document.createElement(tag);
    if(text !== undefined) node.textContent=text;
    if(className) node.className=className;
    return node;
  };
  const displayValue = value => value == null ? 'UNAVAILABLE' : String(value);
  const formatActivityDate = value => new Intl.DateTimeFormat('en-IN',{
    timeZone:'Asia/Kolkata',dateStyle:'full'
  }).format(new Date(value+'T00:00:00+05:30'))+' IST';
  let activityOffset=0;
  let activityLoading=false;

  function renderActivityTrade(content,trade) {
    content.appendChild(element('h4','Paper trade · '+displayValue(trade.trading_date)));
    const fields=[
      ['Direction',trade.direction],['State',trade.state],
      ['Futures contract',trade.contract],['Quantity (one lot)',trade.quantity],
      ['Entry futures price',trade.entry_price],['Entry time',formatIst(trade.entry_at)],
      ['Spot entry reference',trade.spot_entry_price],
      ['Target ('+displayValue(trade.target_basis)+')',trade.target_price],
      ['Exit futures price',trade.exit_price],['Exit time',formatIst(trade.exit_at)],
      ['Exit reason',trade.exit_reason],
      ['Gross paper P&L (before costs)',trade.gross_pnl == null ? null
        : new Intl.NumberFormat('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2}).format(trade.gross_pnl)]
    ];
    const list=element('dl',undefined,'mission04-trade-details');
    fields.forEach(([label,value])=>{
      const item=element('div');
      item.appendChild(element('dt',label));
      item.appendChild(element('dd',displayValue(value)));
      list.appendChild(item);
    });
    content.appendChild(list);
    if(trade.monitoring_gap_unverified) {
      content.appendChild(element('p','UNVERIFIED MONITORING GAP · A past target may have been missed.','mission04-activity-warning'));
    }
  }

  async function loadActivityDay(details,day,offset=0) {
    if(details.dataset.loading === 'true') return;
    details.dataset.loading='true';
    const content=details.querySelector('.mission04-activity-content');
    const tail=details.querySelector('.mission04-activity-tail');
    tail.replaceChildren(element('p','Loading activity…','mission04-muted'));
    try {
      const response=await fetch('/api/mission04/activity/'+encodeURIComponent(day)+'?offset='+offset,{cache:'no-store'});
      if(!response.ok) throw new Error('Activity is unavailable.');
      const data=await response.json();
      if(offset === 0) {
        content.replaceChildren();
        if(data.trades.length) data.trades.forEach(trade=>renderActivityTrade(content,trade));
        else content.appendChild(element('p','No paper trade associated with this day.','mission04-muted'));
        content.appendChild(element('h4','Events'));
        content.appendChild(element('ol',undefined,'mission04-activity-events'));
        content.appendChild(tail);
        details.dataset.loaded='true';
      }
      const list=content.querySelector('.mission04-activity-events');
      data.events.forEach(event=>{
        list.appendChild(element('li',[
          formatIst(event.timestamp),event.type || 'UNAVAILABLE',
          event.direction ? '· '+event.direction : '',
          event.severity ? '· '+event.severity : ''
        ].filter(Boolean).join(' ')));
      });
      tail.replaceChildren();
      if(offset === 0 && !data.events.length) tail.appendChild(element('p','No events recorded for this day.','mission04-muted'));
      if(data.has_more) {
        const more=element('button','Load older events');
        more.type='button';
        more.addEventListener('click',()=>loadActivityDay(details,day,data.next_offset));
        tail.appendChild(more);
      }
    } catch(error) {
      tail.replaceChildren(element('p','Activity could not be loaded.','mission04-activity-warning'));
      const retry=element('button','Retry');
      retry.type='button';
      retry.addEventListener('click',()=>loadActivityDay(details,day,offset));
      tail.appendChild(retry);
    } finally {
      details.dataset.loading='false';
    }
  }

  function activityDayTile(day) {
    const details=element('details',undefined,'mission04-activity-day');
    details.appendChild(element('summary',formatActivityDate(day)));
    const content=element('div',undefined,'mission04-activity-content');
    content.appendChild(element('div',undefined,'mission04-activity-tail'));
    details.appendChild(content);
    details.addEventListener('toggle',()=>{
      if(details.open && details.dataset.loaded !== 'true') loadActivityDay(details,day);
    });
    return details;
  }

  async function loadActivityDays(reset=false) {
    if(activityLoading) return;
    activityLoading=true;
    const container=byId('mission04-recent-events');
    const more=byId('mission04-older-days');
    if(reset) {
      activityOffset=0;
      container.replaceChildren(element('p','Loading activity…','mission04-muted'));
    }
    more.hidden=true;
    try {
      const response=await fetch('/api/mission04/activity/days?offset='+activityOffset,{cache:'no-store'});
      if(!response.ok) throw new Error('Activity dates are unavailable.');
      const data=await response.json();
      if(activityOffset === 0) container.replaceChildren();
      data.days.forEach(day=>container.appendChild(activityDayTile(day)));
      if(activityOffset === 0 && !data.days.length) container.appendChild(element('p','No activity recorded yet.','mission04-muted'));
      activityOffset=data.next_offset;
      more.textContent='Load older dates';
      more.hidden=!data.has_more;
    } catch(error) {
      if(activityOffset === 0) container.replaceChildren(element('p','Activity dates could not be loaded.','mission04-activity-warning'));
      more.textContent='Retry loading dates';
      more.hidden=false;
    } finally {
      activityLoading=false;
    }
  }
  byId('mission04-older-days').addEventListener('click',()=>loadActivityDays());
  async function refreshMission04Status() {
    const fields = [
      'mission04-engine-status','mission04-paper-mode','mission04-kite-status',
      'mission04-calendar-2026','mission04-calendar-2027','mission04-trading-eligibility',
      'mission04-last-trading-evaluation','mission04-last-reminder-evaluation','mission04-position',
      'mission04-entry-price','mission04-stop-loss','mission04-target',
      'mission04-pnl','mission04-signal-count','mission04-monitoring-gap','mission04-reminder-status'
    ];
    try {
      const response = await fetch('/api/mission04/status',{cache:'no-store'});
      if(!response.ok) throw new Error('Mission 04 status is unavailable.');
      const data = await response.json();
      byId('mission04-engine-status').textContent=data.engine_status || 'UNAVAILABLE';
      byId('mission04-paper-mode').textContent=data.paper_mode || 'PAPER TRADING ONLY';
      byId('mission04-kite-status').textContent=data.kite && data.kite.session_valid?'CONNECTED':'UNAVAILABLE';
      const calendar=data.calendar || {};
      const calendar2026=calendar.year_2026 || {};
      const calendar2027=calendar.year_2027 || {};
      const eligibility=calendar.trading_eligibility || {};
      const source2026=calendar2026.source_classification
        ? ' · '+calendar2026.source_classification.replace(/_/g,' ')
        : '';
      const operatorConfirmation=calendar2026.operator_confirmation;
      const confirmationLabel=operatorConfirmation
        ? ' · '+operatorConfirmation.classification.replace(/_/g,' ')+' ('+operatorConfirmation.date+')'
        : '';
      byId('mission04-calendar-2026').textContent=calendar2026.designation
        ? calendar2026.designation+' · '+(calendar2026.status || 'UNAVAILABLE')+source2026+confirmationLabel
        : 'UNAVAILABLE';
      byId('mission04-calendar-2027').textContent=calendar2027.status || 'UNAVAILABLE';
      byId('mission04-trading-eligibility').textContent=eligibility.date
        ? eligibility.date+' · '+(eligibility.status || 'UNAVAILABLE')
          +(eligibility.verification_classification
            ? ' · '+eligibility.verification_classification.replace(/_/g,' ')+': '
              +eligibility.verification_reason
            : '')
        : 'UNAVAILABLE';
      byId('mission04-last-trading-evaluation').textContent=formatIst(data.last_trading_evaluation);
      byId('mission04-last-reminder-evaluation').textContent=formatIst(data.last_successful_reminder_evaluation);
      const position=data.position || {};
      byId('mission04-position').textContent=position.state ? (position.direction+' · '+position.state) : 'NO OPEN PAPER POSITION';
      byId('mission04-entry-price').textContent=position.entry_price != null ? String(position.entry_price) : 'UNAVAILABLE';
      byId('mission04-stop-loss').textContent=position.stop_loss != null ? String(position.stop_loss) : 'UNAVAILABLE';
      byId('mission04-target').textContent=position.target != null ? String(position.target) : 'UNAVAILABLE';
      byId('mission04-pnl').textContent=position.pnl != null ? String(position.pnl) : 'UNAVAILABLE';
      byId('mission04-monitoring-gap').textContent=data.monitoring_gap_unverified === true
        ? 'UNVERIFIED GAP · A PAST TARGET MAY HAVE BEEN MISSED'
        : data.monitoring_gap_unverified === false ? 'NO GAP RECORDED' : 'UNAVAILABLE';
      byId('mission04-signal-count').textContent=data.scan_evaluation_status === 'NO_SCAN'
        ? 'NO SCAN YET'
        : data.today_signal_count != null ? String(data.today_signal_count) : 'UNAVAILABLE';
      byId('mission04-reminder-status').textContent=data.reminder_status || 'UNAVAILABLE';
      const signals=Array.isArray(data.recent_signals)?data.recent_signals:[];
      byId('mission04-recent-signals').innerHTML=signals.length ? signals.map(signal=>'<p>'+[
        formatIst(signal.timestamp),
        signal.direction || 'UNAVAILABLE',
        signal.strategy_version ? '· '+signal.strategy_version : ''
      ].join(' ').replace(/  +/g,' ')+'</p>').join('') : '<p class=\"scanner-muted\">UNAVAILABLE</p>';
    } catch(error) {
      fields.forEach(id=>{ const el=byId(id); if(el) el.textContent='UNAVAILABLE'; });
      byId('mission04-recent-signals').innerHTML='<p class="scanner-muted">UNAVAILABLE</p>';
    }
  }
  window.addEventListener('nexus:mission04-open',()=>Promise.all([
    refreshMission04Status(),loadActivityDays(true)
  ]));
})();
"""
