import os
from pathlib import Path
from typing import List, Optional, Union
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse
from pydantic import BaseModel

from app.acquisition.kite import ZerodhaMarketDataProvider
from app.acquisition.stage0 import Stage0Acquisition
from app.acquisition.stage1 import Stage1Acquisition
from app.acquisition.stage2 import Stage2Acquisition
from app.auth.private_client import private_auth_client as _private_auth_client
from app.auth.zerodha import (
    LOGIN_SESSION_COOKIE_NAME,
    LOGIN_STATE_TTL_SECONDS,
    KiteAuthSession,
    KiteAuthenticationError,
    KiteLoginStateError,
)
from app.config import settings
from app.routes.daily_scanner_ui import DAILY_SCANNER_HTML
from app.routes.intraday_scanner_ui import INTRADAY_SCANNER_HTML
from app.routes.jarvis_ui import JARVIS_HOME_HTML, JARVIS_HOME_SCRIPT, JARVIS_STYLES
from app.routes.mission04_ui import (
    MISSION04_STYLES,
    MISSION04_UI_HTML,
    MISSION04_UI_SCRIPT,
)
from app.routes.mission05_ui import MISSION05_STYLES, MISSION05_UI_HTML, MISSION05_UI_SCRIPT
from app.routes.mission06_ui import MISSION06_STYLES, MISSION06_UI_HTML, MISSION06_UI_SCRIPT, router as mission06_router
from app.routes.mission_performance import router as mission_performance_router
from app.security import safe_error

router = APIRouter()
router.include_router(mission_performance_router)
router.include_router(mission06_router)


class Stage2Request(BaseModel):
    symbols: Optional[Union[str, List[str]]] = None


def parse_symbols(value):
    if value is None:
        raise ValueError("symbols are required")
    parts = value.split(",") if isinstance(value, str) else value
    if not isinstance(parts, list):
        raise ValueError("symbols must be a comma-separated string or a list of strings")
    result = []
    for part in parts:
        symbol = str(part).strip().upper()
        if not symbol:
            raise ValueError("empty symbols are not allowed")
        if symbol in result:
            raise ValueError(f"duplicate symbol detected: {symbol}")
        result.append(symbol)
    if not result:
        raise ValueError("at least one symbol is required")
    return result


def _download(response: JSONResponse, stage: str) -> JSONResponse:
    import datetime
    suffix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S") + "Z"
    filename = f"nexus_{stage}_raw_{suffix}.json"
    response.headers["Content-Disposition"] = f"attachment; filename={filename}"
    response.headers["X-Download-Filename"] = filename
    return response


def _response(payload: dict, stage: str) -> JSONResponse:
    response = _download(JSONResponse(content=jsonable_encoder(payload)), stage)
    execution_id = (payload.get("execution") or {}).get("execution_id")
    if execution_id:
        response.headers["X-Execution-ID"] = execution_id
    status = payload.get("status")
    if status is None and stage == "stage2":
        statuses = [item.get("status") for item in payload.get("symbols", [])]
        status = "SUCCESS" if "SUCCESS" in statuses else "ERROR"
    response.headers["X-Acquisition-Status"] = str(status or "ERROR")
    return response


def _provider(request: Request):
    return getattr(request.app.state, "kite_provider", None)


def _auth_session(request: Request) -> KiteAuthSession:
    session = getattr(request.app.state, "kite_auth", None)
    if session is None:
        session = KiteAuthSession(settings)
        request.app.state.kite_auth = session
    return session


@router.get("/mobile", response_class=HTMLResponse)
def mobile_ui():
    return HTMLResponse(content=MOBILE_HTML)


@router.get("/static/mission06-phoenix.png")
def mission06_phoenix():
    path = Path(__file__).resolve().parents[2] / "app" / "static" / "mission06-phoenix.png"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Mission 06 phoenix icon is unavailable.")
    return FileResponse(path, media_type="image/png")


@router.post("/mobile/stage0/raw")
def mobile_stage0_raw(request: Request):
    try:
        payload = Stage0Acquisition(_provider(request)).acquire()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stage 0 acquisition failed: {safe_error(exc)}") from exc
    return _response(payload, "stage0")


@router.post("/mobile/stage1/raw")
def mobile_stage1_raw(request: Request):
    try:
        payload = Stage1Acquisition().acquire()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stage 1 acquisition failed: {safe_error(exc)}") from exc
    return _response(payload, "stage1")


@router.post("/mobile/stage2/raw")
def mobile_stage2_raw(body: Stage2Request, request: Request):
    try:
        symbols = parse_symbols(body.symbols if body else None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        payload = Stage2Acquisition(_provider(request)).acquire(symbols)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stage 2 acquisition failed: {safe_error(exc)}") from exc
    return _response(payload, "stage2")


@router.get("/auth/zerodha/login")
def auth_zerodha_login(request: Request, _: None = Depends(_private_auth_client)):
    auth_session = _auth_session(request)
    session_id = request.cookies.get(LOGIN_SESSION_COOKIE_NAME)
    if not auth_session.valid_login_session_id(session_id):
        session_id = auth_session.new_login_session_id()
    try:
        login_url = auth_session.get_login_url(session_id)
    except KiteLoginStateError:
        raise HTTPException(status_code=503, detail="Unable to start secure Kite login.") from None
    except KiteAuthenticationError:
        raise HTTPException(status_code=503, detail="Kite login is not configured.") from None
    response = JSONResponse({"login_url": login_url})
    response.set_cookie(
        LOGIN_SESSION_COOKIE_NAME,
        session_id,
        max_age=LOGIN_STATE_TTL_SECONDS,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )
    return response


@router.get("/api/callback")
def auth_callback(
    request: Request,
    action: Optional[str] = None,
    status: Optional[str] = None,
    request_token: Optional[str] = None,
    state: Optional[str] = None,
    _: None = Depends(_private_auth_client),
):
    auth_session = _auth_session(request)
    try:
        valid_state = auth_session.consume_login_state(
            state,
            request.cookies.get(LOGIN_SESSION_COOKIE_NAME),
        )
    except KiteLoginStateError:
        raise HTTPException(status_code=503, detail="Kite login state could not be validated.") from None
    if not valid_state:
        raise HTTPException(
            status_code=400,
            detail="Kite login state is missing, invalid, expired, or already used; start a new login.",
        )
    if not request_token:
        raise HTTPException(status_code=400, detail="request_token is required")
    try:
        result = auth_session.authenticate(request_token)
        provider = ZerodhaMarketDataProvider(auth_session.create_kite_client())
        provider.refresh_instruments()
        request.app.state.kite_provider = provider
        return RedirectResponse("/mobile?auth=success", status_code=303)
    except KiteAuthenticationError:
        raise HTTPException(status_code=401, detail="Kite authentication failed; start a new login.") from None
    except Exception:
        raise HTTPException(status_code=502, detail="Kite session was saved but market data initialization failed.") from None


@router.get("/auth/zerodha/status")
def auth_zerodha_status(request: Request, _: None = Depends(_private_auth_client)):
    return _auth_session(request).status()


@router.post("/auth/zerodha/logout")
def auth_zerodha_logout(request: Request, _: None = Depends(_private_auth_client)):
    _auth_session(request).clear()
    request.app.state.kite_provider = None
    return {"status": "logout", "authenticated": False}


MOBILE_HTML = (
    "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
    "<meta name=\"theme-color\" content=\"#050b14\"><title>Nexus · Trading Intelligence</title>"
    f"<style>{JARVIS_STYLES}{MISSION04_STYLES}{MISSION05_STYLES}{MISSION06_STYLES}</style></head>"
    + JARVIS_HOME_HTML
    + """
<main id="stage-screen" class="workspace" hidden>
  <div class="workspace-top">
    <button class="nexus-button" type="button" data-home aria-label="Back to Nexus home">← HOME</button>
    <div><h1 class="workspace-title">STAGE OPERATIONS</h1><p class="workspace-description">Raw acquisition and staged market intelligence.</p></div>
  </div>
  <div class="workspace-content">
    <section class="panel" aria-label="Stage operations">
      <div class="row"><button id="stage0-raw" data-stage="stage0" type="button">FETCH STAGE 0 RAW JSON</button><button data-stage="stage1" type="button">RUN STAGE 1</button></div>
      <div id="base-status" class="status" role="status" aria-live="polite">Ready</div>
      <div class="row"><button id="stage0-analysis" type="button">RUN STAGE 0 LLM ANALYSIS</button></div>
      <div id="stage0-analysis-status" class="status" role="status" aria-live="polite">Ready</div>
      <pre id="stage0-analysis-result" aria-live="polite"></pre>
    </section>
    <section class="panel" aria-label="Stage 2 symbol analysis">
      <label for="symbols">Stage 2 symbols</label>
      <div class="row"><input id="symbols" value="HDFCBANK, COALINDIA, BSE"><button id="stage2" type="button">GET STAGE 2 DATA</button></div>
      <div id="stage2-status" class="status" role="status" aria-live="polite">Ready</div>
    </section>
  </div>
</main>
<main id="scanner-screen" class="workspace" hidden>
  <div class="workspace-top">
    <button class="nexus-button" type="button" data-home aria-label="Back to Nexus home">← HOME</button>
    <div><h1 class="workspace-title">INTRADAY SCANNER</h1><p class="workspace-description">NSE candidate discovery and breakout verification.</p></div>
  </div>
  <div class="workspace-content">"""
    + INTRADAY_SCANNER_HTML
    + """</div>
</main>
<main id="daily-screen" class="workspace" hidden>
  <div class="workspace-top">
    <button class="nexus-button" type="button" data-home aria-label="Back to Nexus home">← HOME</button>
    <div><h1 class="workspace-title">DAILY SCANNER</h1><p class="workspace-description">Heikin-Ashi DWMA crossover discovery across the NSE universe.</p></div>
  </div>
  <div class="workspace-content">"""
    + DAILY_SCANNER_HTML
    + """</div>
</main>
"""
    + MISSION04_UI_HTML
    + MISSION05_UI_HTML
    + MISSION06_UI_HTML
    + """
<footer class="nexus-footer">NEXUS · TRADING INTELLIGENCE</footer>
<script>"""
    + JARVIS_HOME_SCRIPT
    + MISSION04_UI_SCRIPT
    + MISSION05_UI_SCRIPT
    + MISSION06_UI_SCRIPT
    + """</script>
<script>
function formatAnalysisIst(value){if(typeof value!=='string'||!/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})$/i.test(value))return value;const date=new Date(value);return Number.isNaN(date.getTime())?value:new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'medium'}).format(date)+' IST';}
function analysisDisplay(value){if(Array.isArray(value))return value.map(analysisDisplay);if(value&&typeof value==='object')return Object.fromEntries(Object.entries(value).map(([key,item])=>[key.endsWith('_utc')?key+' (IST display)':key,analysisDisplay(item)]));return formatAnalysisIst(value);}
async function acquire(path,payload,status){const el=document.getElementById(status);el.textContent='Acquiring...';try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload||{})});const text=await r.text();if(!r.ok){if(r.status===401)window.dispatchEvent(new Event('nexus:auth-expired'));let message='Request failed.';try{const error=JSON.parse(text);message=typeof error.detail==='string'?error.detail:typeof error.message==='string'?error.message:message;}catch(_){message=text||message;}throw new Error(message);}const data=JSON.parse(text);const serialized=JSON.stringify(data,null,2);const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([serialized],{type:'application/json'}));a.download=r.headers.get('X-Download-Filename')||'nexus-mobile.json';a.click();URL.revokeObjectURL(a.href);if(path==='/mobile/stage0/raw'){const executionStatus=r.headers.get('X-Acquisition-Status')||data.status||'SUCCESS';const timestamp=data.execution&&data.execution.timestamp;const sourceErrors=data.audit&&data.audit.source_errors;const errorSummary=sourceErrors&&typeof sourceErrors==='object'&&!Array.isArray(sourceErrors)?Object.entries(sourceErrors).map(([source,error])=>source+': '+error).join('; '):'';el.textContent='Complete · '+executionStatus+(timestamp?' · '+formatAnalysisIst(timestamp):'')+(errorSummary?' · Source errors: '+errorSummary:'');}else{el.textContent='Complete';}}catch(e){el.textContent='Failed: '+e.message;}}
async function runStage0Analysis(){const button=document.getElementById('stage0-analysis');const status=document.getElementById('stage0-analysis-status');const output=document.getElementById('stage0-analysis-result');button.disabled=true;output.textContent='';try{status.textContent='Creating automation run...';const createdResponse=await fetch('/automation/runs',{method:'POST'});const created=await createdResponse.json();if(!createdResponse.ok)throw new Error(created.detail||'Could not create an automation run.');if(!created.run_id)throw new Error('Automation run response did not include a run ID.');status.textContent='Analyzing run '+created.run_id+'...';const analysisResponse=await fetch('/automation/runs/'+encodeURIComponent(created.run_id)+'/stage0/analyze',{method:'POST'});const analysis=await analysisResponse.json();output.textContent=JSON.stringify(analysisDisplay(analysis),null,2);if(!analysisResponse.ok){status.textContent='Stage 0 analysis failed for run '+created.run_id+'.';return;}status.textContent='Run '+created.run_id+': '+(analysis.run_status||'Analysis complete');}catch(e){status.textContent='Stage 0 LLM analysis failed: '+e.message;}finally{button.disabled=false;}}
document.getElementById('stage0-raw').addEventListener('click',()=>acquire('/mobile/stage0/raw',{},'base-status'));document.querySelectorAll('[data-stage]:not([data-stage="stage0"])').forEach(b=>b.addEventListener('click',()=>acquire('/mobile/'+b.dataset.stage+'/raw',{},'base-status')));document.getElementById('stage0-analysis').addEventListener('click',runStage0Analysis);document.getElementById('stage2').addEventListener('click',()=>acquire('/mobile/stage2/raw',{symbols:document.getElementById('symbols').value},'stage2-status'));
</script></body></html>
"""
)
