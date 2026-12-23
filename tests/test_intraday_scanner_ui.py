import json
import shutil
import subprocess

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.intraday_scanner_ui import INTRADAY_SCANNER_HTML
from app.routes.mobile import router


def test_mobile_page_preserves_existing_controls_and_renders_intraday_scanner():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        response = client.get("/mobile")

    assert response.status_code == 200
    html = response.text
    for existing_control in (
        'id="kite-login"',
        'id="kite-logout"',
        'data-stage="stage0"',
        'data-stage="stage1"',
        'id="symbols"',
        'id="stage2"',
        "refreshKiteStatus()",
        "/auth/zerodha/status",
        "/mobile/stage2/raw",
    ):
        assert existing_control in html
    for scanner_element in (
        'id="scanner-title"',
        "Intraday Scanner",
        "RUN INTRADAY SCAN",
        'id="scanner-market-status"',
        'id="scanner-current-time"',
        'id="scanner-latest-candle"',
        'id="scanner-last-scan"',
        'id="scanner-summary"',
        'id="scanner-candidates"',
        'id="scanner-verification"',
        'id="scanner-history"',
        'id="scanner-history-prev"',
        'id="scanner-history-next"',
    ):
        assert scanner_element in html


def test_scanner_page_uses_only_phase_three_api_and_is_mobile_friendly():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        html = client.get("/mobile").text

    assert "const api = '/api/intraday-scanner';" in html
    for endpoint in ("api+'/run'", "api+'/status'", "api+'/latest'", "`${api}/history?", "`${api}/history/"):
        assert endpoint in html
    assert "method:'POST'" in html
    assert "localStorage" not in html
    assert "scanner-candle-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))" in html
    assert "@media(max-width:520px)" in html
    assert "No candidates in this successful scan." in html
    assert "aria-live=\"polite\"" in html
    assert "metric('Long signal stocks',summary.long_signal_stocks ?? (run && run.long_signal_stocks))" in html
    assert "metric('Short signal stocks',summary.short_signal_stocks ?? (run && run.short_signal_stocks))" in html
    for interaction in (
        "setActive(true)",
        "setInterval(refreshStatus,2500)",
        "refreshLatest(); await refreshHistory()",
        "Kite session expired or unavailable.",
        "Market is closed; no scan was started.",
        "No candidates in this successful scan.",
        "history/${encodeURIComponent(runId)}",
        "confirmation_minus_setup_high_pct",
        "row[prefix+'_ha_open']",
        "row[prefix+'_ha_close']",
        "IST Timestamp",
    ):
        assert interaction in html


def test_candidate_table_exposes_sorting_for_every_column_and_preserves_inspection():
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        html = client.get("/mobile").text

    for sort_button in (
        "sortButton('company_name','Company')",
        "sortButton('symbol','NSE Symbol')",
        "sortButton('direction','Direction')",
        "sortButton('setup_candle_time','Setup time')",
        "sortButton('confirmation_candle_time','Confirmation time')",
        "sortButton('confirmation_minus_setup_high_pct','Breakout %')",
        "sortButton('confirmation_minus_setup_high_points','Breakout pts')",
        "sortButton('details','Details')",
    ):
        assert sort_button in html
    assert "data-sort-key=\"${key}\"" in html
    assert "candidateSorting.next(state.sortKey,state.sortDesc,button.dataset.sortKey)" in html
    assert "button.dataset.candidateIndex" in html
    assert "renderVerification(selected)" in html


def test_candidate_sorting_helpers_compare_values_toggle_and_keep_missing_last():
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("Node.js is required to exercise the embedded candidate sorting logic.")

    script = INTRADAY_SCANNER_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    helper_start = script.index("  const candidateSorting = (() => {")
    helper_end = script.index("  })();", helper_start) + len("  })();")
    helpers = script[helper_start:helper_end]
    rows = [
        {
            "company_name": "Zulu Ltd",
            "symbol": "ZULU",
            "direction": "SHORT",
            "setup_candle_time": "2026-11-26T09:45:00+05:30",
            "confirmation_candle_time": "2026-11-26T10:00:00+05:30",
            "confirmation_minus_setup_high_pct": 2,
            "confirmation_minus_setup_high_points": 12,
            "breakout_pct": 2,
            "breakout_points": 12,
        },
        {
            "company_name": "Alpha Ltd",
            "symbol": "ALPHA",
            "direction": "LONG",
            "setup_candle_time": "2026-11-26T09:15:00+05:30",
            "confirmation_candle_time": "2026-11-26T09:30:00+05:30",
            "confirmation_minus_setup_high_pct": 10,
            "confirmation_minus_setup_high_points": 100,
            "breakout_pct": 10,
            "breakout_points": 100,
        },
        {
            "company_name": "Beta Ltd",
            "symbol": "BETA",
            "direction": None,
            "setup_candle_time": None,
            "confirmation_candle_time": None,
            "latest_signal_time": "2026-11-26T09:45:00+05:30",
            "confirmation_minus_setup_high_pct": None,
            "confirmation_minus_setup_high_points": "",
            "breakout_points": "",
        },
    ]
    program = f"""
{helpers}
const rows={json.dumps(rows)};
const nextAscending=candidateSorting.next('confirmation_minus_setup_high_pct',true,'confirmation_minus_setup_high_pct');
const nextDescending=candidateSorting.next(nextAscending.sortKey,nextAscending.sortDesc,'confirmation_minus_setup_high_pct');
const switched=candidateSorting.next('confirmation_minus_setup_high_pct',false,'company_name');
console.log(JSON.stringify({{
  companyAscending:candidateSorting.sort(rows,'company_name',false).map(row=>row.symbol),
  symbolAscending:candidateSorting.sort(rows,'symbol',false).map(row=>row.symbol),
  directionAscending:candidateSorting.sort(rows,'direction',false).map(row=>row.symbol),
  directionDescending:candidateSorting.sort(rows,'direction',true).map(row=>row.symbol),
  breakoutAscending:candidateSorting.sort(rows,'confirmation_minus_setup_high_pct',false).map(row=>row.symbol),
  breakoutDescending:candidateSorting.sort(rows,'confirmation_minus_setup_high_pct',true).map(row=>row.symbol),
  pointsAscending:candidateSorting.sort(rows,'confirmation_minus_setup_high_points',false).map(row=>row.symbol),
  setupChronological:candidateSorting.sort(rows,'setup_candle_time',false).map(row=>row.symbol),
  confirmationChronological:candidateSorting.sort(rows,'confirmation_candle_time',false).map(row=>row.symbol),
  rowCount:candidateSorting.sort(rows,'symbol',false).length,
  nextAscending,nextDescending,switched
}}));
"""
    result = subprocess.run([node, "-e", program], check=True, capture_output=True, text=True)
    observed = json.loads(result.stdout)

    assert observed["companyAscending"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["symbolAscending"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["directionAscending"] == ["ALPHA", "ZULU", "BETA"]
    assert observed["directionDescending"] == ["ZULU", "ALPHA", "BETA"]
    assert observed["breakoutAscending"] == ["ZULU", "ALPHA", "BETA"]
    assert observed["breakoutDescending"] == ["ALPHA", "ZULU", "BETA"]
    assert observed["pointsAscending"] == ["ZULU", "ALPHA", "BETA"]
    assert observed["setupChronological"] == ["ALPHA", "ZULU", "BETA"]
    assert observed["confirmationChronological"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["rowCount"] == len(rows)
    assert observed["nextAscending"] == {
        "sortKey": "confirmation_minus_setup_high_pct",
        "sortDesc": False,
    }
    assert observed["nextDescending"] == {
        "sortKey": "confirmation_minus_setup_high_pct",
        "sortDesc": True,
    }
    assert observed["switched"] == {"sortKey": "company_name", "sortDesc": False}


def test_candidate_sort_header_clicks_and_inspection_do_not_start_a_scan():
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("Node.js is required to exercise the embedded candidate table.")

    script = INTRADAY_SCANNER_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    program = r"""
const nodes = new Map();
const fetchCalls = [];
const windowListeners = {};
class Element {
  constructor(id) { this.id=id; this.listeners={}; this.hidden=false; this.dataset={}; this.textContent=''; this.disabled=false; this.attributes={}; this._innerHTML=''; }
  set innerHTML(value) {
    this._innerHTML=value;
    if(this.id==='scanner-candidates') {
      this.sortButtons=[...value.matchAll(/data-sort-key="([^"]+)"/g)].map(match=>button({sortKey:match[1]}));
      this.inspectionButtons=[...value.matchAll(/data-candidate-symbol="([^"]+)" data-candidate-index="(\d+)"/g)]
        .map(match=>button({candidateSymbol:match[1],candidateIndex:match[2]}));
    }
  }
  get innerHTML() { return this._innerHTML; }
  addEventListener(name, callback) { this.listeners[name]=callback; }
  setAttribute(name, value) { this.attributes[name]=value; }
  querySelectorAll(selector) {
    if(this.id==='scanner-candidates' && selector==='.scanner-sort') {
    return this.sortButtons || [];
    }
    if(this.id==='scanner-candidates' && selector==='[data-candidate-symbol]') {
    return this.inspectionButtons || [];
    }
    return [];
  }
}
function button(dataset) {
  return {dataset, listeners:{}, addEventListener(name, callback){this.listeners[name]=callback;}, click(){this.listeners.click();}};
}
global.document={getElementById(id){if(!nodes.has(id)) nodes.set(id,new Element(id)); return nodes.get(id);}};
global.window={setInterval(){return 1;},clearInterval(){},addEventListener(name,callback){windowListeners[name]=callback;},dispatchEvent(event){if(windowListeners[event.type]) windowListeners[event.type](event);}};
const candidates=[
  {symbol:'ZULU',company_name:'Zulu Ltd',direction:'LONG',confirmation_basis:'HA_WICK',setup_candle_time:'2026-11-26T09:45:00+05:30',confirmation_candle_time:'2026-11-26T10:00:00+05:30',latest_signal_time:'2026-11-26T10:00:00+05:30',breakout_pct:2,breakout_points:12},
  {symbol:'ALPHA',company_name:'Alpha Ltd',direction:'SHORT',setup_candle_time:'2026-11-26T09:15:00+05:30',confirmation_candle_time:'2026-11-26T09:30:00+05:30',latest_signal_time:'2026-11-26T09:30:00+05:30',breakout_pct:10,breakout_points:100},
  {symbol:'BETA',company_name:'Beta Ltd',direction:'SHORT',confirmation_basis:'HA_WICK',setup_candle_time:'2026-11-26T09:30:00+05:30',confirmation_candle_time:'2026-11-26T09:45:00+05:30',latest_signal_time:'2026-11-26T09:45:00+05:30',breakout_pct:5,breakout_points:50}
];
const pairs=candidates.map(row=>({symbol:row.symbol,direction:row.direction,confirmation_basis:row.confirmation_basis,setup_candle_time:row.setup_candle_time,confirmation_candle_time:row.confirmation_candle_time,setup_ha_open:1,setup_ha_high:2,setup_ha_low:0,setup_ha_close:1,setup_dwma:1,confirmation_ha_open:2,confirmation_ha_high:3,confirmation_ha_low:1,confirmation_ha_close:2,confirmation_dwma:2,breakout_points:row.breakout_points,breakout_pct:row.breakout_pct,confirmation_minus_setup_high_points:row.breakout_points,confirmation_minus_setup_high_pct:row.breakout_pct,confirmation_minus_setup_low_points:row.breakout_points,confirmation_minus_setup_low_pct:row.breakout_pct}));
global.fetch=async path=>{
  fetchCalls.push(path);
  if(path==='/api/intraday-scanner/latest') return {ok:true,json:async()=>({candidates,candle_pairs:pairs,summary:{}})};
  if(path==='/api/intraday-scanner/status') return {ok:true,json:async()=>({current_run:null})};
  if(path.startsWith('/api/intraday-scanner/history')) return {ok:true,json:async()=>({runs:[],total:0})};
  throw new Error('Unexpected request '+path);
};
__SCANNER_SCRIPT__
(async()=>{
  windowListeners['nexus:scanner-open']();
  await new Promise(resolve=>setTimeout(resolve,0));
  const table=nodes.get('scanner-candidates');
  const symbols=()=>[...table.innerHTML.matchAll(/data-candidate-symbol="([^"]+)"/g)].map(match=>match[1]);
  const sort=key=>table.querySelectorAll('.scanner-sort').find(item=>item.dataset.sortKey===key).click();
  const initial=symbols();
  sort('company_name');
  const companyAscending=symbols();
  sort('company_name');
  const companyDescending=symbols();
  sort('symbol');
  const switchedToSymbol=symbols();
  sort('direction');
  const directionSorted=symbols();
  table.querySelectorAll('[data-candidate-symbol]').find(item=>item.dataset.candidateSymbol==='BETA').click();
  const inspectionDetails=nodes.get('scanner-candle-details').innerHTML;
  table.querySelectorAll('[data-candidate-symbol]').find(item=>item.dataset.candidateSymbol==='ZULU').click();
  const longDetails=nodes.get('scanner-candle-details').innerHTML;
  table.querySelectorAll('[data-candidate-symbol]').find(item=>item.dataset.candidateSymbol==='ALPHA').click();
  console.log(JSON.stringify({initial,companyAscending,companyDescending,switchedToSymbol,directionSorted,inspectionVisible:nodes.get('scanner-verification').hidden===false,inspectionDetails,longDetails,legacyDetails:nodes.get('scanner-candle-details').innerHTML,runRequests:fetchCalls.filter(path=>path==='/api/intraday-scanner/run').length}));
})().catch(error=>{console.error(error);process.exit(1);});
""".replace("__SCANNER_SCRIPT__", script)
    result = subprocess.run([node, "-e", program], check=True, capture_output=True, text=True)
    observed = json.loads(result.stdout)

    assert observed["initial"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["companyAscending"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["companyDescending"] == ["ZULU", "BETA", "ALPHA"]
    assert observed["switchedToSymbol"] == ["ALPHA", "BETA", "ZULU"]
    assert observed["directionSorted"] == ["ZULU", "ALPHA", "BETA"]
    assert observed["inspectionVisible"] is True
    assert "SHORT BREAKOUT" in observed["inspectionDetails"]
    assert "Setup HA Low" in observed["inspectionDetails"]
    assert "Confirmation HA Low" in observed["inspectionDetails"]
    assert "Confirmation HA High" in observed["longDetails"]
    assert "Confirmation HA Close" in observed["legacyDetails"]
    assert "SETUP CANDLE" in observed["inspectionDetails"]
    assert observed["runRequests"] == 0
