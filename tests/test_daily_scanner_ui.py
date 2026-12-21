import json
import re
import shutil
import subprocess

import pytest

from app.routes.daily_scanner_ui import DAILY_SCANNER_HTML


def test_daily_scanner_renders_candidates_and_live_progress_without_a_javascript_error():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the embedded daily scanner UI.")

    match = re.search(r"<script>(.*?)</script>", DAILY_SCANNER_HTML, re.DOTALL)
    assert match is not None
    program = r"""
const nodes=new Map();
process.env.TZ='America/New_York';
const windowListeners={};
const requests=[];
const intervals=[];
class Element {
  constructor(id){this.id=id;this.listeners={};this.hidden=false;this.disabled=false;this.textContent='';this.innerHTML='';this.dataset={};}
  addEventListener(name,callback){this.listeners[name]=callback;}
  querySelectorAll(selector){return selector==='[data-daily-candidate]'?[candidateButton]:[];}
}
const candidateButton=new Element('candidate');
candidateButton.dataset.dailyCandidate='0';
global.document={getElementById(id){if(!nodes.has(id))nodes.set(id,new Element(id));return nodes.get(id);}};
global.window={
  addEventListener(name,callback){windowListeners[name]=callback;},
  setInterval(callback,delay){intervals.push(delay);return intervals.length;},
  clearInterval(){}
};
global.fetch=async url=>{
  requests.push(url);
  if(url==='/api/daily-scanner/latest')return{ok:true,json:async()=>({
    finished_at:'2026-12-01T08:30:00+05:30',
    summary:{total_universe:210,successfully_scanned:210,failed_stocks:0,total_signals:1,near_miss_count:0},
    signals:[{Symbol:'AAA',Bucket:'short_7_9','Downtrend candles':7,'Fall percentage':2.5,'Signal date':'2026-11-30','DWMA':100,'Confirmation candle timestamp':'2026-11-30T00:00:00'}],
    near_misses:[]
  })};
  if(url==='/api/daily-scanner/status')return{ok:true,json:async()=>({
    current_run:{run_id:'daily-running',status:'RUNNING',universe_size:2185},
    progress:{completed_stocks:127,total_stocks:2185,active_symbol:'TCS'}
  })};
  if(url.startsWith('/api/daily-scanner/history'))return{ok:true,json:async()=>({total:0,limit:10,offset:0,runs:[]})};
  throw new Error('unexpected request '+url);
};
__DAILY_SCRIPT__
(async()=>{
  windowListeners['nexus:daily-open']();
  await new Promise(resolve=>setTimeout(resolve,0));
  await new Promise(resolve=>setTimeout(resolve,0));
  const candidates=document.getElementById('daily-scanner-candidates').innerHTML;
  const error=document.getElementById('daily-scanner-error');
  const progress=document.getElementById('daily-scanner-progress').textContent;
  candidateButton.listeners.click();
  const details=document.getElementById('daily-scanner-detail-content').innerHTML;
  console.log(JSON.stringify({candidates,details,error:error.textContent,errorHidden:error.hidden,requests,progress,intervals}));
})().catch(error=>{console.error(error);process.exit(1);});
""".replace("__DAILY_SCRIPT__", match.group(1))

    result = subprocess.run(
        [node, "-e", program],
        check=True,
        capture_output=True,
        text=True,
    )
    rendered = json.loads(result.stdout)

    assert "AAA" in rendered["candidates"]
    assert "Fall %" in rendered["candidates"]
    assert "30 Nov 2026, 12:00 am IST" in rendered["details"]
    assert rendered["progress"].startswith("Processed 127 of 2185 stocks")
    assert rendered["progress"].endswith("Current: TCS")
    assert 2500 in rendered["intervals"]
    assert rendered["error"] == ""
    assert rendered["errorHidden"] is True
    assert not any(url.endswith("/run") for url in rendered["requests"])
