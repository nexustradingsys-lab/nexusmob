from datetime import datetime, time, timezone
from decimal import Decimal
from pathlib import Path
import os
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth.private_client import private_auth_client
from app.mission06.core import Mission06PaperEngine, Mission06Store, scan_setups


router = APIRouter(prefix="/api/mission06", tags=["mission06 dashboard"])
_STORE = Mission06Store(Path(os.getenv(
    "MISSION06_DATABASE_PATH",
    "/var/lib/nexus-mobile/analysis/runs/mission06/mission06.sqlite3",
)))
_ENGINE = Mission06PaperEngine(_STORE)
IST = ZoneInfo("Asia/Kolkata")


def _kite(request: Request):
    auth = getattr(request.app.state, "kite_auth", None)
    if auth is None:
        raise HTTPException(status_code=503, detail="Kite authentication unavailable.")
    try:
        return auth.create_kite_client(verify_profile=True)
    except Exception:
        raise HTTPException(status_code=503, detail="Kite authentication unavailable.") from None


@router.get("/status", dependencies=[Depends(private_auth_client)])
def status(request: Request):
    positions = _STORE.load_positions()
    open_positions = [p for p in positions if p.closed_at is None]
    today = datetime.now(timezone.utc).astimezone(IST).date()
    selected = _STORE.selection(today)
    now = datetime.now(timezone.utc)
    local = now.astimezone(IST)
    lease = _STORE.lease_info("mission06")
    lifecycle = _STORE.lifecycle()
    recent = _STORE.recent_events(1000)
    scan_event = next((e for e in recent if e["event_type"] == "SCAN_COMPLETE"), None)
    scan_payload = {}
    if scan_event is not None:
        import json
        scan_payload = json.loads(scan_event["payload_json"])
    last_entry = next((e for e in recent if e["event_type"] == "PAPER_ENTRY"), None)
    last_squareoff = next((e for e in recent if e["event_type"] == "SQUARE_OFF"), None)
    kite_auth = getattr(request.app.state, "kite_auth", None)
    kite_status = kite_auth.status() if kite_auth is not None else {}
    cutoff = (
        "NOT_STARTED" if local.time() < time(9, 30)
        else "OPEN" if local.time() < time(9, 45)
        else "CLOSED"
    )
    return {
        "paper_mode": "PAPER TRADING ONLY",
        "engine_status": (
            lifecycle["lifecycle_state"] if lifecycle is not None else "UNAVAILABLE"
        ),
        "worker_lifecycle": lifecycle,
        "worker_lease": lease,
        "kite": {
            "configured": bool(kite_status.get("configured")),
            "authenticated": bool(kite_status.get("authenticated")),
            "session_valid": bool(kite_status.get("session_valid")),
        },
        "trading_date": today.isoformat(),
        "entry_cutoff": cutoff,
        "setup_count": scan_payload.get("setup_count"),
        "scan_failure_count": scan_payload.get("failure_count"),
        "last_scan_at": scan_event["occurred_at"] if scan_event is not None else None,
        "last_entry_at": last_entry["occurred_at"] if last_entry is not None else None,
        "last_squareoff_at": last_squareoff["occurred_at"] if last_squareoff is not None else None,
        "selected_count": len(selected),
        "open_positions": len(open_positions),
        "worker_lease_active": _STORE.lease_active("mission06", datetime.now(timezone.utc)),
        "recovery_required": _STORE.recovery_required(today),
        "positions": [{
            "symbol": p.symbol, "direction": p.direction,
            "entry_spot": str(p.entry_spot), "execution_price": str(p.execution_price),
            "slippage_pct": str(p.slippage_pct), "quantity": p.quantity,
            "remaining": p.remaining, "multiplier": str(p.multiplier),
            "target1": str(p.target1), "target2": str(p.target2),
            "gross_pnl": str(p.gross_pnl), "net_pnl": str(p.net_pnl),
            "setup_at": p.setup.setup_at.isoformat(), "setup_open": p.setup.setup_open,
            "setup_high": p.setup.setup_high, "setup_low": p.setup.setup_low,
            "setup_close": p.setup.setup_close, "ha_open": p.setup.ha_open,
            "ha_high": p.setup.ha_high, "ha_low": p.setup.ha_low,
            "ha_close": p.setup.ha_close, "dwma": p.setup.dwma,
            "trigger": p.setup.trigger, "target1_hit": p.target1_hit,
            "target2_hit": p.target2_hit, "ha_stop_used": p.ha_stop_used,
            "reversal_used": p.reversal_used, "reversed": p.reversed,
            "closed_at": p.closed_at.isoformat() if p.closed_at else None,
            "exit_reason": p.exit_reason, "charges": "100",
        } for p in open_positions],
        "recent_events": _STORE.recent_events(20),
    }


@router.post("/scan", dependencies=[Depends(private_auth_client)])
def scan(request: Request):
    kite = _kite(request)
    setups, failures = scan_setups(kite, datetime.now(timezone.utc))
    _ENGINE.arm_setups(setups)
    return {"setups": len(setups), "failures": len(failures), "failure_symbols": sorted(failures)}


@router.post("/tick", dependencies=[Depends(private_auth_client)])
def tick(request: Request, symbol: str, price: float, timestamp: datetime):
    kite = _kite(request)
    position = _ENGINE.process_tick(
        kite, symbol.upper(), Decimal(str(price)), timestamp,
        received_at=datetime.now(timezone.utc),
    )
    return {"entered": position is not None, "position": status()["positions"]}


@router.get("/activity/days", dependencies=[Depends(private_auth_client)])
def activity_days():
    with _STORE._connection() as connection:
        rows = connection.execute(
            "SELECT DISTINCT substr(occurred_at,1,10) AS day FROM mission06_events "
            "UNION SELECT DISTINCT trading_date FROM mission06_selection "
            "ORDER BY day DESC"
        ).fetchall()
    return {"days": [r["day"] for r in rows], "has_more": False}


@router.get("/activity/{activity_date}", dependencies=[Depends(private_auth_client)])
def activity_day(activity_date: str):
    with _STORE._connection() as connection:
        rows = connection.execute(
            "SELECT * FROM mission06_events WHERE substr(occurred_at,1,10)=? ORDER BY event_id DESC",
            (activity_date,),
        ).fetchall()
        positions = connection.execute(
            "SELECT * FROM mission06_positions WHERE substr(entry_at,1,10)=?",
            (activity_date,),
        ).fetchall()
    return {"date": activity_date, "trades": [dict(r) for r in positions], "events": [dict(r) for r in rows]}


MISSION06_STYLES = """
.mission06-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.mission06-card{padding:16px;border:1px solid rgba(97,223,255,.25);border-radius:12px;background:#091724}.mission06-card h3{margin:0 0 10px;color:#62e5ff;letter-spacing:.12em}.mission06-kpi{display:flex;justify-content:space-between;gap:12px;margin:7px 0}.mission06-events{max-height:420px;overflow:auto}.mission06-event{padding:10px;border-bottom:1px solid #b2eafa18}.mission06-muted{color:#91a9b8}.mission06-warning{color:#ffd27a}
@media(max-width:720px){.mission06-grid{grid-template-columns:1fr}}
"""

MISSION06_UI_HTML = """
<main id="mission06-falcon-screen" class="workspace" hidden>
  <div class="workspace-top"><button class="nexus-button" type="button" data-home>← HOME</button><div><h1 class="workspace-title">MISSION 06 — STOCKS FALCON</h1><p class="workspace-description">210 NSE stocks, first five live breakouts, independent ₹20K paper allocations.</p></div></div>
  <div class="workspace-content">
    <section class="panel"><h2>Status</h2><div class="mission06-grid">
      <article class="mission06-card"><h3>Engine</h3><div class="mission06-kpi"><span>Engine status</span><strong id="mission06-engine-status">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Worker lifecycle</span><strong id="mission06-worker-lifecycle">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Worker lease</span><strong id="mission06-worker-lease">UNAVAILABLE</strong></div></article>
      <article class="mission06-card"><h3>Kite and paper mode</h3><div class="mission06-kpi"><span>Kite authentication</span><strong id="mission06-kite-status">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Paper mode</span><strong id="mission06-paper-mode">PAPER TRADING ONLY</strong></div><div class="mission06-kpi"><span>Trading date</span><strong id="mission06-trading-date">UNAVAILABLE</strong></div></article>
      <article class="mission06-card"><h3>Scan and entry</h3><div class="mission06-kpi"><span>Qualifying setups</span><strong id="mission06-setup-count">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Scan failures</span><strong id="mission06-failure-count">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Entry cutoff</span><strong id="mission06-entry-cutoff">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Last scan</span><strong id="mission06-last-scan">UNAVAILABLE</strong></div></article>
      <article class="mission06-card"><h3>Selections and recovery</h3><div class="mission06-kpi"><span>Selected stocks</span><strong id="mission06-selected-count">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Open positions</span><strong id="mission06-open-count">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Recovery required</span><strong id="mission06-recovery">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Last heartbeat</span><strong id="mission06-last-heartbeat">UNAVAILABLE</strong></div></article>
      <article class="mission06-card"><h3>Recent execution</h3><div class="mission06-kpi"><span>Last entry</span><strong id="mission06-last-entry">UNAVAILABLE</strong></div><div class="mission06-kpi"><span>Last square-off</span><strong id="mission06-last-squareoff">UNAVAILABLE</strong></div></article>
    </div></section>
    <section class="panel"><h2>Trading</h2><div id="mission06-status" class="status">Loading...</div><div id="mission06-positions" class="mission06-grid"></div></section>
    <section class="panel"><h2>Activity</h2><h3>Recent paper trading events</h3><div id="mission06-days" class="mission06-grid"></div><div id="mission06-day-summary"></div><div id="mission06-events" class="mission06-events"></div></section>
  </div>
</main>
"""

MISSION06_UI_SCRIPT = """
(()=>{
 const byId=id=>document.getElementById(id);
 const esc=value=>String(value??'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]));
 async function day(value){
  const r=await fetch('/api/mission06/activity/'+encodeURIComponent(value),{cache:'no-store'});
  const d=await r.json(); const trades=d.trades||[];
  byId('mission06-day-summary').innerHTML='<article class="mission06-card"><h3>'+esc(value)+' summary</h3><div class="mission06-kpi"><span>Trades</span><strong>'+trades.length+'</strong></div><div class="mission06-kpi"><span>Gross P&L</span><strong>'+trades.reduce((n,t)=>n+Number(t.gross_pnl||0),0).toFixed(2)+'</strong></div><div class="mission06-kpi"><span>Net P&L</span><strong>'+trades.reduce((n,t)=>n+Number(t.net_pnl||0),0).toFixed(2)+'</strong></div></article>';
  byId('mission06-events').innerHTML=(d.events||[]).map(e=>'<div class="mission06-event"><strong>'+esc(e.event_type)+'</strong> · '+esc(e.symbol)+' · '+esc(e.occurred_at)+'<div class="mission06-muted">'+esc(e.payload_json)+'</div></div>').join('');
 }
 async function load(){
  try{
   const r=await fetch('/api/mission06/status',{cache:'no-store'}); const d=await r.json();
   byId('mission06-engine-status').textContent=d.engine_status||'UNAVAILABLE';
   byId('mission06-worker-lifecycle').textContent=d.worker_lifecycle?d.worker_lifecycle.lifecycle_state:'UNAVAILABLE';
   byId('mission06-worker-lease').textContent=d.worker_lease_active?'ACTIVE':(d.worker_lease?'EXPIRED':'UNAVAILABLE');
   byId('mission06-kite-status').textContent=d.kite&&d.kite.session_valid?'CONNECTED':'UNAVAILABLE';
   byId('mission06-paper-mode').textContent=d.paper_mode||'PAPER TRADING ONLY';
   byId('mission06-trading-date').textContent=d.trading_date||'UNAVAILABLE';
   byId('mission06-entry-cutoff').textContent=d.entry_cutoff||'UNAVAILABLE';
   byId('mission06-setup-count').textContent=d.setup_count!=null?String(d.setup_count):'UNAVAILABLE';
   byId('mission06-failure-count').textContent=d.scan_failure_count!=null?String(d.scan_failure_count):'UNAVAILABLE';
   byId('mission06-selected-count').textContent=d.selected_count!=null?String(d.selected_count):'UNAVAILABLE';
   byId('mission06-open-count').textContent=d.open_positions!=null?String(d.open_positions):'UNAVAILABLE';
   byId('mission06-recovery').textContent=d.recovery_required===true?'YES':d.recovery_required===false?'NO':'UNAVAILABLE';
   byId('mission06-last-scan').textContent=d.last_scan_at||'UNAVAILABLE';
   byId('mission06-last-heartbeat').textContent=d.worker_lease&&d.worker_lease.heartbeat_at?d.worker_lease.heartbeat_at:'UNAVAILABLE';
   byId('mission06-last-entry').textContent=d.last_entry_at||'UNAVAILABLE';
   byId('mission06-last-squareoff').textContent=d.last_squareoff_at||'UNAVAILABLE';
   byId('mission06-status').textContent='PAPER TRADING ONLY · '+d.selected_count+' selected · '+d.open_positions+' open · worker lease '+(d.worker_lease_active?'ACTIVE':'UNVERIFIED')+(d.recovery_required?' · RECOVERY REQUIRED':'');
   byId('mission06-positions').innerHTML=d.positions.map(p=>'<article class="mission06-card"><h3>'+esc(p.symbol)+' · '+esc(p.direction)+'</h3><div class="mission06-kpi"><span>Setup / trigger</span><strong>'+esc(p.setup_at)+' / '+esc(p.trigger)+'</strong></div><div class="mission06-kpi"><span>Entry spot reference</span><strong>₹'+esc(p.entry_spot)+'</strong></div><div class="mission06-kpi"><span>Simulated market execution</span><strong>₹'+esc(p.execution_price)+'</strong></div><div class="mission06-kpi"><span>Slippage</span><strong>'+esc(p.slippage_pct)+'%</strong></div><div class="mission06-kpi"><span>Quantity / remaining</span><strong>'+esc(p.quantity)+' / '+esc(p.remaining)+'</strong></div><div class="mission06-kpi"><span>Allocation / multiplier</span><strong>₹20,000 / '+esc(p.multiplier)+'×</strong></div><div class="mission06-kpi"><span>Target 1 / 2</span><strong>'+esc(p.target1)+' / '+esc(p.target2)+'</strong></div><div class="mission06-kpi"><span>Gross / net P&L</span><strong>'+esc(p.gross_pnl)+' / '+esc(p.net_pnl)+' </strong></div><div class="mission06-kpi"><span>Charges</span><strong>₹'+esc(p.charges)+' lifecycle</strong></div></article>').join('');
   byId('mission06-events').innerHTML=d.recent_events.map(e=>'<div class="mission06-event"><strong>'+esc(e.event_type)+'</strong> · '+esc(e.symbol)+' · '+esc(e.occurred_at)+'<div class="mission06-muted">'+esc(e.payload_json)+'</div></div>').join('');
   const dr=await fetch('/api/mission06/activity/days',{cache:'no-store'}); const dd=await dr.json();
   byId('mission06-days').innerHTML=(dd.days||[]).map(v=>'<button type="button" class="nexus-button" data-mission06-day="'+esc(v)+'">'+esc(v)+'</button>').join('');
   byId('mission06-days').querySelectorAll('[data-mission06-day]').forEach(b=>b.addEventListener('click',()=>day(b.dataset.mission06Day)));
  }catch(e){byId('mission06-status').textContent='Mission 06 status unavailable.';}
 }
 window.addEventListener('nexus:mission06-open',load); load();
})();
"""
