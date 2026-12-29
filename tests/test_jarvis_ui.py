import json
import shutil
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.jarvis_ui import JARVIS_HOME_SCRIPT
from app.routes.mobile import router


def test_mobile_page_has_authenticated_home_and_preserves_existing_workflows():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        response = client.get("/mobile")

    assert response.status_code == 200
    html = response.text
    for required in (
        "TRADING INTELLIGENCE",
        "Your market command system.",
        "ZERODHA LINK // DISCONNECTED",
        "POWER UP",
        'id="kite-login"',
        'id="mission-nav"',
        "STAGE OPERATIONS",
        "INTRADAY SCANNER",
        "MISSION 03",
        "DAILY SCANNER",
        "MISSION 04",
        "NIFTY 50 INTRABAR FUTURES ROVER",
        "NIFTY 50 INTRABAR OPTIONS PANTHER",
        'NIFTY 50 Intrabar Futures Rover emblem',
        'id="mission04-rover-screen"',
        'id="daily-screen"',
        "MISSION PERFORMANCE · HISTORICAL",
        'id="telemetry-mission04"',
        'id="telemetry-mission05"',
        'id="telemetry-mission06"',
        "through yesterday IST",
        "Mission 05 includes legacy futures trades",
        "DATA UNAVAILABLE",
        'id="stage-screen"',
        'id="scanner-screen"',
        'id="stage0-raw"',
        'data-stage="stage1"',
        'id="stage2"',
        'id="stage0-analysis"',
        "candidateSorting",
        "data-sort-key",
        "scanner-verification",
        "scanner-history",
        "prefers-reduced-motion",
        "safe-area-inset-bottom",
    ):
        assert required in html
    assert "COMMAND INTERFACE // LOCAL NODE" not in html
    assert "AUTONOMOUS TRADING INTELLIGENCE" not in html
    assert "localStorage" not in html
    assert "kite_api_secret" not in html
    assert "access_token" not in html
    assert "request_token" not in html
    assert "MARKET INTELLIGENCE · SERVER-CACHED" not in html
    assert "ZERODHA LINK // LIVE" in html
    assert "state.authenticated===true && state.session_valid===true" in html


def test_home_auth_navigation_and_historical_performance_state_machine():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the embedded home-screen state machine.")

    program = r"""
const nodes = new Map();
process.env.TZ='America/New_York';
const windowListeners = {};
const documentListeners = {};
const requests = [];
let authState = {authenticated:false,session_valid:false};
let failMission05 = false;
class Element {
  constructor(id) {
    this.id=id; this.listeners={}; this.hidden=false; this.textContent=id.startsWith('telemetry-')?'DATA UNAVAILABLE':''; this.disabled=false;
    this.dataset={}; this.attributes={}; this.classes=new Set();
    this.classList={
      add:name=>this.classes.add(name),
      remove:(...names)=>names.forEach(name=>this.classes.delete(name)),
      toggle:(name,force)=>{if(force===undefined) force=!this.classes.has(name); if(force)this.classes.add(name);else this.classes.delete(name); return force;},
      contains:name=>this.classes.has(name)
    };
  }
  addEventListener(name,callback) { this.listeners[name]=callback; }
  setAttribute(name,value) { this.attributes[name]=value; }
  click() { if(this.listeners.click) return this.listeners.click(); }
}
const cards=['stage-operations','intraday-scanner','daily-scanner'].map(name=>{const el=new Element(name);el.dataset.openScreen=name;return el;});
const backs=[new Element('back')];
global.document={
  hidden:false,
  body:{dataset:{},classList:{classes:new Set(),toggle(name,value){if(value)this.classes.add(name);else this.classes.delete(name);}}},
  getElementById(id){if(!nodes.has(id)) nodes.set(id,new Element(id));return nodes.get(id);},
  querySelectorAll(selector){return selector==='[data-open-screen]'?cards:selector==='[data-home]'?backs:[];},
  addEventListener(name,callback){documentListeners[name]=callback;}
};
global.window={
  location:{href:'http://nexus.test/mobile',assigned:null,get hash(){return new URL(this.href).hash;},assign(url){this.assigned=url;}},
  history:{pushState(_state,_title,url){window.location.href=String(url);}},
  listeners:windowListeners,
  addEventListener(name,callback){windowListeners[name]=callback;},
  dispatchEvent(event){if(windowListeners[event.type]) windowListeners[event.type](event);},
  setInterval(){return 1;},
  clearInterval(){}
};
global.fetch=async (url,options={})=>{
  requests.push({url,method:options.method||'GET'});
  if(url==='/auth/zerodha/status') return {ok:true,json:async()=>authState};
  if(url==='/auth/zerodha/login') return {ok:true,json:async()=>({login_url:'https://kite.example/login'})};
  if(url==='/auth/zerodha/logout') {authState={authenticated:false,session_valid:false};return {ok:true,json:async()=>({status:'logout'})};}
  if(url==='/api/mission-performance/04') return {ok:true,json:async()=>({gross_pnl:'12345.50'})};
  if(url==='/api/mission-performance/05') return failMission05 ? {ok:false} : {ok:true,json:async()=>({gross_pnl:'-750.25'})};
  if(url==='/api/mission-performance/06') return {ok:true,json:async()=>({gross_pnl:'2500.00'})};
  throw new Error('unexpected request: '+url);
};
__HOME_SCRIPT__
(async()=>{
  await new Promise(resolve=>setTimeout(resolve,0));
  const disconnected={label:document.getElementById('kite-status').textContent,missionsHidden:document.getElementById('mission-nav').hidden,performanceCalls:requests.filter(item=>item.url.includes('/api/mission-performance')).length};
  await document.getElementById('kite-login').click();
  const loginRedirect=window.location.assigned;
  authState={authenticated:true,session_valid:true};
  documentListeners.visibilitychange();
  await new Promise(resolve=>setTimeout(resolve,0));
  const connected={label:document.getElementById('kite-status').textContent,reactor:document.getElementById('reactor-label').textContent,missionsHidden:document.getElementById('mission-nav').hidden,mission04:document.getElementById('telemetry-mission04').textContent,mission05:document.getElementById('telemetry-mission05').textContent,mission06:document.getElementById('telemetry-mission06').textContent,profit:document.getElementById('telemetry-mission04').classList.contains('profit'),loss:document.getElementById('telemetry-mission05').classList.contains('loss')};
  failMission05=true;
  documentListeners.visibilitychange();
  await new Promise(resolve=>setTimeout(resolve,0));
  const partialFailure={mission04:document.getElementById('telemetry-mission04').textContent,mission05:document.getElementById('telemetry-mission05').textContent,unavailable:document.getElementById('telemetry-mission05').classList.contains('unavailable')};
  cards.find(card=>card.dataset.openScreen==='stage-operations').click();
  const stageNavigation={view:document.body.dataset.activeView,hidden:document.getElementById('stage-screen').hidden,hash:new URL(window.location.href).hash};
  window.location.href='http://nexus.test/mobile';
  window.dispatchEvent(new Event('popstate'));
  const returnedHome=document.getElementById('home-screen').hidden===false;
  authState={authenticated:false,session_valid:false};
  documentListeners.visibilitychange();
  await new Promise(resolve=>setTimeout(resolve,0));
  const expired={label:document.getElementById('kite-status').textContent,missionsHidden:document.getElementById('mission-nav').hidden,view:document.body.dataset.activeView};
  console.log(JSON.stringify({disconnected,loginRedirect,connected,partialFailure,stageNavigation,returnedHome,expired,scannerCalls:requests.filter(item=>item.url==='/api/intraday-scanner/status').length}));
})().catch(error=>{console.error(error);process.exit(1);});
""".replace("__HOME_SCRIPT__", JARVIS_HOME_SCRIPT)
    result = subprocess.run(
        [node, "-e", program], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    result_data = json.loads(result.stdout)

    assert result_data["disconnected"] == {
        "label": "ZERODHA LINK // DISCONNECTED",
        "missionsHidden": True,
        "performanceCalls": 0,
    }
    assert result_data["loginRedirect"] == "https://kite.example/login"
    assert result_data["connected"]["label"] == "ZERODHA LINK // LIVE"
    assert result_data["connected"]["reactor"] == "SYSTEM LIVE"
    assert result_data["connected"]["missionsHidden"] is False
    assert result_data["connected"]["mission04"] == "+₹12,345.50"
    assert result_data["connected"]["mission05"] == "-₹750.25"
    assert result_data["connected"]["mission06"] == "+₹2,500.00"
    assert result_data["connected"]["profit"] is True
    assert result_data["connected"]["loss"] is True
    assert result_data["partialFailure"] == {
        "mission04": "+₹12,345.50", "mission05": "DATA UNAVAILABLE", "unavailable": True,
    }
    assert result_data["stageNavigation"]["view"] == "stage-operations"
    assert result_data["stageNavigation"]["hidden"] is False
    assert result_data["stageNavigation"]["hash"] == "#stage-operations"
    assert result_data["returnedHome"] is True
    assert result_data["expired"] == {
        "label": "ZERODHA LINK // DISCONNECTED",
        "missionsHidden": True,
        "view": "home",
    }
    assert result_data["scannerCalls"] == 0
