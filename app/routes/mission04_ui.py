from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import logging

from fastapi import APIRouter, Depends, Request

from app.auth.private_client import private_auth_client
from app.mission04.calendar import CalendarResult, CalendarStatus, TradingCalendar
from app.mission04.models import MarketRole, Direction


router = APIRouter(prefix="/api/mission04", tags=["mission04 dashboard"])
IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)
_CALENDAR_DIR = Path(__file__).resolve().parents[2] / "data" / "mission04"
_CALENDAR_MAX_AGE = timedelta(days=7)
_CALENDAR_2026_SOURCE_CLASSIFICATION = (
    "HISTORICAL_NSE_OFFICIAL_OPERATOR_INSTRUCTED_REMAINDER"
)
_CALENDAR_2026_OPERATOR_CONFIRMATION = {
    "date": "2026-12-21",
    "classification": "OPERATOR_CONFIRMED",
    "reason": "Operator explicitly confirmed December 21, 2026 as a market-open day.",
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
    calendar = TradingCalendar.from_file(path, max_age=_CALENDAR_MAX_AGE)
    return calendar.evaluate(trading_date, checked_at=checked_at)


@router.get(
    "/status",
    dependencies=[Depends(private_auth_client)],
)
def mission04_status(request: Request):
    now = datetime.now(timezone.utc).astimezone(IST)
    today = now.date()
    repository = getattr(request.app.state, "mission04_repository", None)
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

    if repository is not None:
        try:
            dashboard = repository.dashboard(today)
            active_trade = dashboard.active_trade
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
            reminder = repository.scheduler_task(today, "POWER_UP_REMINDER")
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

    return {
        "engine_status": "NOT STARTED",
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
            "worker_started": False,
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
      </div>
    </section>
    <section class="panel" aria-labelledby="mission04-activity-title">
      <h2 id="mission04-activity-title">Activity</h2>
      <h3>Recent paper-trading events</h3>
      <div id="mission04-recent-events" class="mission04-list"><p class="scanner-muted">UNAVAILABLE</p></div>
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
        <li>Engine not started unless explicitly started through an approved control</li>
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
.mission04-muted{color:var(--muted)}
.mission04-safety{border-color:#62e5ff55}
@media(max-width:720px){.mission04-grid{grid-template-columns:1fr}.mission04-card{min-height:72px}}
"""


MISSION04_UI_SCRIPT = """
(() => {
  const byId = id => document.getElementById(id);
  async function refreshMission04Status() {
    const fields = [
      'mission04-engine-status','mission04-paper-mode','mission04-kite-status',
      'mission04-calendar-2026','mission04-calendar-2027','mission04-trading-eligibility',
      'mission04-last-trading-evaluation','mission04-last-reminder-evaluation','mission04-position',
      'mission04-entry-price','mission04-stop-loss','mission04-target',
      'mission04-pnl','mission04-signal-count','mission04-reminder-status'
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
      byId('mission04-last-trading-evaluation').textContent=data.last_trading_evaluation || 'UNAVAILABLE';
      byId('mission04-last-reminder-evaluation').textContent=data.last_successful_reminder_evaluation || 'UNAVAILABLE';
      const position=data.position || {};
      byId('mission04-position').textContent=position.state ? (position.direction+' · '+position.state) : 'NO OPEN PAPER POSITION';
      byId('mission04-entry-price').textContent=position.entry_price != null ? String(position.entry_price) : 'UNAVAILABLE';
      byId('mission04-stop-loss').textContent=position.stop_loss != null ? String(position.stop_loss) : 'UNAVAILABLE';
      byId('mission04-target').textContent=position.target != null ? String(position.target) : 'UNAVAILABLE';
      byId('mission04-pnl').textContent=position.pnl != null ? String(position.pnl) : 'UNAVAILABLE';
      byId('mission04-signal-count').textContent=data.scan_evaluation_status === 'NO_SCAN'
        ? 'NO SCAN YET'
        : data.today_signal_count != null ? String(data.today_signal_count) : 'UNAVAILABLE';
      byId('mission04-reminder-status').textContent=data.reminder_status || 'UNAVAILABLE';
      const events=Array.isArray(data.recent_events)?data.recent_events:[];
      byId('mission04-recent-events').innerHTML=events.length ? events.map(event=>'<p>'+[
        event.timestamp || 'UNAVAILABLE',
        event.type || 'UNAVAILABLE',
        event.direction ? '· '+event.direction : '',
        event.severity ? '· '+event.severity : ''
      ].join(' ').replace(/  +/g,' ')+'</p>').join('') : '<p class=\"scanner-muted\">UNAVAILABLE</p>';
      const signals=Array.isArray(data.recent_signals)?data.recent_signals:[];
      byId('mission04-recent-signals').innerHTML=signals.length ? signals.map(signal=>'<p>'+[
        signal.timestamp || 'UNAVAILABLE',
        signal.direction || 'UNAVAILABLE',
        signal.strategy_version ? '· '+signal.strategy_version : ''
      ].join(' ').replace(/  +/g,' ')+'</p>').join('') : '<p class=\"scanner-muted\">UNAVAILABLE</p>';
    } catch(error) {
      fields.forEach(id=>{ const el=byId(id); if(el) el.textContent='UNAVAILABLE'; });
      byId('mission04-recent-events').innerHTML='<p class="scanner-muted">UNAVAILABLE</p>';
      byId('mission04-recent-signals').innerHTML='<p class="scanner-muted">UNAVAILABLE</p>';
    }
  }
  window.addEventListener('nexus:mission04-open',refreshMission04Status);
})();
"""
