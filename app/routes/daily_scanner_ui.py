DAILY_SCANNER_HTML = """
<section class="panel daily-scanner-panel" aria-labelledby="daily-scanner-title">
  <h2 id="daily-scanner-title">Daily Scanner</h2>
  <div class="daily-scanner-meta">
    <span>Market: <strong id="daily-scanner-market-status">Checking...</strong></span>
    <span>Current IST: <strong id="daily-scanner-current-time">--</strong></span>
    <span>Latest successful scan: <strong id="daily-scanner-last-scan">--</strong></span>
  </div>
  <div class="row daily-scanner-actions">
    <button id="daily-scanner-run" type="button">RUN DAILY SCAN</button>
    <span id="daily-scanner-run-status" class="status" role="status" aria-live="polite">Ready</span>
  </div>
  <p class="daily-scanner-muted">Daily scans use completed candles and can run during or outside NSE market hours.</p>
  <p id="daily-scanner-run-id" class="daily-scanner-muted"></p>
  <div id="daily-scanner-progress" class="daily-scanner-muted" aria-live="polite"></div>
  <p id="daily-scanner-error" class="daily-scanner-error" role="alert" hidden></p>

  <h3>Latest successful scan</h3>
  <div id="daily-scanner-summary" class="daily-scanner-metrics" aria-live="polite">
    <p class="daily-scanner-muted">Loading latest successful scan...</p>
  </div>

  <div class="daily-scanner-tools">
    <label for="daily-scanner-search">Search candidates</label>
    <input id="daily-scanner-search" type="search" placeholder="Symbol or company" autocomplete="off">
  </div>
  <h3>Candidate results</h3>
  <div id="daily-scanner-candidates" class="daily-scanner-candidates" aria-live="polite">
    <p class="daily-scanner-muted">Loading candidates...</p>
  </div>
  <section id="daily-scanner-details" class="daily-scanner-details" aria-live="polite" hidden>
    <h3>Candidate details</h3>
    <div id="daily-scanner-detail-content"></div>
  </section>

  <h3>Scan history</h3>
  <div id="daily-scanner-history" aria-live="polite">
    <p class="daily-scanner-muted">Loading scan history...</p>
  </div>
  <div class="row">
    <button id="daily-scanner-history-prev" type="button" disabled>Previous</button>
    <span id="daily-scanner-history-page" class="daily-scanner-muted">Page 1</span>
    <button id="daily-scanner-history-next" type="button" disabled>Next</button>
  </div>
</section>
<style>
.daily-scanner-panel h2{margin-top:0}.daily-scanner-meta,.daily-scanner-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:12px 0}.daily-scanner-meta span,.daily-scanner-metric,.daily-scanner-details{border:1px solid var(--line);border-radius:9px;padding:12px;background:rgba(7,21,33,.88)}.daily-scanner-actions{align-items:center}.daily-scanner-muted{color:var(--muted);font-size:.92rem}.daily-scanner-error{color:#ffd4d8;background:#421d2a;border:1px solid #9c4a59;border-radius:6px;padding:10px}.daily-scanner-tools{display:flex;align-items:center;gap:10px;margin:12px 0}.daily-scanner-tools input{min-width:min(300px,70vw)}.daily-scanner-table-wrap{max-width:100%;overflow-x:auto;border:1px solid var(--line);border-radius:9px}.daily-scanner-table{width:100%;border-collapse:collapse;font-size:.9rem}.daily-scanner-table th,.daily-scanner-table td{padding:9px 7px;border-bottom:1px solid #b2eafa18;text-align:left;white-space:nowrap}.daily-scanner-table th button{min-height:40px;padding:7px 10px;border:1px solid transparent;background:#0d283a;color:var(--white)}.daily-scanner-history-row{display:flex;justify-content:space-between;align-items:center;gap:10px;margin:5px 0}.daily-scanner-history-row button{flex:1;text-align:left}.daily-scanner-details dl{display:grid;grid-template-columns:minmax(130px,auto) 1fr;gap:5px 12px;margin:0}.daily-scanner-details dt{color:var(--muted)}.daily-scanner-details dd{margin:0;font-variant-numeric:tabular-nums}@media(max-width:520px){.daily-scanner-actions{align-items:stretch}.daily-scanner-actions button{width:100%}.daily-scanner-meta{grid-template-columns:1fr 1fr}.daily-scanner-tools{align-items:stretch;flex-direction:column}.daily-scanner-tools input{width:100%}}
</style>
<script>
(() => {
  const api='/api/daily-scanner';
  const state={active:false,historyOffset:0,historyLimit:10,historyTotal:0,latest:null,sortKey:'fall_pct',sortDesc:true,search:''};
  const byId=id=>document.getElementById(id);
  const safe=value=>String(value??'—');
  const escapeHtml=value=>safe(value).replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const showError=message=>{const node=byId('daily-scanner-error');node.textContent=message;node.hidden=!message;};
  const formatDate=value=>{if(!value)return'—';const date=new Date(value);return Number.isNaN(date.getTime())?safe(value):new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'short'}).format(date)+' IST';};
  const detailValue=(key,value)=>{
    if(key!=='Confirmation candle timestamp' || !value) return safe(value);
    const text=String(value);
    const zoned=/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]+)?$/.test(text)
      ? text+'+05:30' : text;
    return formatDate(zoned);
  };
  const number=value=>value===null||value===undefined||value===''||!Number.isFinite(Number(value))?'—':Number(value).toFixed(2);
  function comparable(row,key) {
    const value=row[key];
    if(value===null||value===undefined||value==='')return null;
    if(['downtrend_candles','fall_pct','ha_open','ha_close','dwma','pct_above_ma','ha_high','ha_low','percentage_above_ma'].includes(key)) {
      const numeric=Number(value);return Number.isFinite(numeric)?numeric:null;
    }
    if(['signal_date','scan_date','finished_at','started_at'].includes(key)) {
      const timestamp=Date.parse(value);return Number.isFinite(timestamp)?timestamp:null;
    }
    return String(value);
  }
  function sortRows(rows,key,descending) {
    return [...rows].sort((a,b)=>{
      const av=comparable(a,key),bv=comparable(b,key);
      if(av===null||bv===null){if(av===bv)return 0;return av===null?1:-1;}
      const comparison=typeof av==='string'?av.localeCompare(bv,undefined,{sensitivity:'base'}):av-bv;
      return descending?-comparison:comparison;
    });
  }
  async function request(path,options={}) {
    let response;
    try{response=await fetch(path,options);}catch(_){throw new Error('Unable to reach the daily scanner service.');}
    let data={};try{data=await response.json();}catch(_){}
    if(!response.ok){
      const detail=data.detail;
      if(response.status===401){window.dispatchEvent(new Event('nexus:auth-expired'));throw new Error('Kite session expired or unavailable. Connect Zerodha above, then retry.');}
      if(response.status===409&&detail&&typeof detail==='object')throw new Error(detail.message||'Daily scan could not be started.');
      throw new Error(typeof detail==='string'?detail:'Daily scanner request failed.');
    }
    return data;
  }
  function metric(label,value){return `<div class="daily-scanner-metric"><span class="daily-scanner-muted">${escapeHtml(label)}</span><br><strong>${escapeHtml(safe(value))}</strong></div>`;}
  function renderSummary(run){
    state.latest=run;
    const summary=run.summary||run||{};
    byId('daily-scanner-summary').innerHTML=`<div class="daily-scanner-metrics">
      ${metric('Universe size',summary.total_universe)}
      ${metric('Successfully scanned',summary.successfully_scanned)}
      ${metric('Failed stocks',summary.failed_stocks)}
      ${metric('Total signals',summary.total_signals)}
      ${metric('Near misses',summary.near_miss_count)}
      ${metric('Data start',summary.data_start_date)}
      ${metric('Data end',summary.data_end_date)}
    </div>`;
    byId('daily-scanner-last-scan').textContent=formatDate(run.finished_at||summary.scan_completed_at);
    renderCandidates(run.signals||[],run.near_misses||[]);
  }
  function candidateRows(signals,nearMisses){
    return [
      ...signals.map(row=>({...row,__kind:'Signal'})),
      ...nearMisses.map(row=>({...row,__kind:'Near-miss',Symbol:row.symbol||row.Symbol,'Fall percentage':row.fall_pct,'Downtrend candles':row.downtrend_candles,'Signal date':row.signal_date,'HA Open':row.ha_open,'HA Close':row.ha_close,'DWMA':row.dwma,'Percentage above MA':row.pct_above_ma}))
    ];
  }
  function normalizedRows(signals,nearMisses){
    return candidateRows(signals,nearMisses).map(row=>({
      Company:row.Company||row.company_name||row['Company Name']||row.Symbol||row.symbol||'—',
      Symbol:row.Symbol||row.symbol||'—',
      Bucket:row.Bucket||row.bucket||row.__kind,
      downtrend_candles:row['Downtrend candles']??row.downtrend_candles,
      fall_pct:row['Fall percentage']??row.fall_pct,
      signal_date:row['Signal date']??row.signal_date,
      ha_open:row['HA Open']??row.ha_open,
      ha_close:row['HA Close']??row.ha_close,
      dwma:row.DWMA??row.dwma,
      pct_above_ma:row['Percentage above MA']??row.pct_above_ma,
      __raw:row
    }));
  }
  function renderCandidates(signals,nearMisses){
    let rows=normalizedRows(signals,nearMisses);
    const query=state.search.trim().toLowerCase();
    if(query)rows=rows.filter(row=>`${row.Company} ${row.Symbol}`.toLowerCase().includes(query));
    rows=sortRows(rows,state.sortKey,state.sortDesc);
    if(!rows.length){byId('daily-scanner-candidates').innerHTML='<p class="daily-scanner-muted">No candidate results or near misses in this scan.</p>';byId('daily-scanner-details').hidden=true;return;}
    const column=(key,label)=>`<button type="button" data-daily-sort="${key}">${label}${state.sortKey===key?' '+(state.sortDesc?'▼':'▲'):''}</button>`;
    byId('daily-scanner-candidates').innerHTML=`<div class="daily-scanner-table-wrap"><table class="daily-scanner-table"><thead><tr>
      <th>${column('Company','Company')}</th><th>${column('Symbol','NSE Symbol')}</th><th>${column('Bucket','Classification')}</th>
      <th>${column('signal_date','Signal date')}</th><th>${column('downtrend_candles','Downtrend candles')}</th><th>${column('fall_pct','Fall %')}</th>
      <th>${column('dwma','DWMA')}</th><th>Details</th></tr></thead><tbody>${rows.map((row,index)=>`<tr>
      <td>${escapeHtml(row.Company)}</td><td>${escapeHtml(row.Symbol)}</td><td>${escapeHtml(row.Bucket)}</td>
      <td>${escapeHtml(safe(row.signal_date))}</td><td>${escapeHtml(safe(row.downtrend_candles))}</td><td>${escapeHtml(number(row.fall_pct))}</td><td>${escapeHtml(number(row.dwma))}</td>
      <td><button type="button" data-daily-candidate="${index}" aria-label="Inspect ${escapeHtml(row.Symbol)}">Inspect</button></td>
      </tr>`).join('')}</tbody></table></div>`;
    byId('daily-scanner-candidates').querySelectorAll('[data-daily-sort]').forEach(button=>button.addEventListener('click',()=>{
      const key=button.dataset.dailySort;
      state.sortDesc=state.sortKey===key?!state.sortDesc:false;
      state.sortKey=key;
      renderCandidates(signals,nearMisses);
    }));
    byId('daily-scanner-candidates').querySelectorAll('[data-daily-candidate]').forEach(button=>button.addEventListener('click',()=>{
      const row=rows[Number(button.dataset.dailyCandidate)];
      byId('daily-scanner-details').hidden=false;
      byId('daily-scanner-detail-content').innerHTML=`<dl>${Object.entries(row.__raw).filter(([key])=>key!=='__kind').map(([key,value])=>`<dt>${escapeHtml(key)}</dt><dd>${escapeHtml(detailValue(key,value))}</dd>`).join('')}</dl>`;
    }));
  }
  async function refreshLatest(){
    try{renderSummary(await request(api+'/latest'));}catch(error){
      if(error.message==='No completed daily scanner run is available.')byId('daily-scanner-summary').innerHTML='<p class="daily-scanner-muted">No successful daily scans yet.</p>';
      else if(!state.latest)showError(error.message);
    }
  }
  async function refreshStatus(){
    try{
      const response=await request(api+'/status');
      const run=response.current_run;
      if(run&&run.status==='RUNNING'){
        showError('');
        state.active=true;
        currentRunId=run.run_id||currentRunId;
        byId('daily-scanner-run').disabled=true;
        byId('daily-scanner-run-status').textContent='Daily scan running';
        byId('daily-scanner-run-id').textContent='Run ID: '+safe(run.run_id);
        const progress=response.progress;
        if(progress){
          const completed=Number(progress.completed_stocks);
          const completedStocks=Number.isFinite(completed)?completed:0;
          const totalStocks=progress.total_stocks??run.universe_size??'—';
          const activeSymbol=progress.active_symbol?' · Current: '+safe(progress.active_symbol):'';
          byId('daily-scanner-progress').textContent=`Processed ${completedStocks} of ${safe(totalStocks)} stocks${activeSymbol}`;
        }else{
          byId('daily-scanner-progress').textContent='Preparing scan...';
        }
        if(statusTimer===null)statusTimer=window.setInterval(refreshStatus,2500);
      }else{
        const finishedTrackedRun=currentRunId!==null&&(!run||run.run_id===currentRunId);
        state.active=false;
        byId('daily-scanner-run').disabled=false;
        byId('daily-scanner-run-status').textContent=run?(run.status==='COMPLETED'?'Last run completed':run.status==='FAILED'?'Last run failed':'Ready'):'Ready';
        byId('daily-scanner-run-id').textContent=run?'Run ID: '+safe(run.run_id):'';
        byId('daily-scanner-progress').textContent='';
        if(run&&run.status==='FAILED')showError(run.failure_reason||'The daily scan failed.');
        else showError('');
        currentRunId=null;
        if(statusTimer!==null){window.clearInterval(statusTimer);statusTimer=null;}
        if(finishedTrackedRun){await refreshLatest();await refreshHistory();}
      }
    }catch(error){showError(error.message);}
  }
  async function refreshHeader(){
    const now=new Date();
    byId('daily-scanner-current-time').textContent=new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'medium'}).format(now)+' IST';
  }
  async function startScan(){
    if(state.active)return;
    state.active=true;showError('');
    byId('daily-scanner-run').disabled=true;
    byId('daily-scanner-run-status').textContent='Starting daily scan...';
    try{
      const run=await request(api+'/run',{method:'POST'});
      byId('daily-scanner-run-status').textContent='Daily scan running';
      byId('daily-scanner-run-id').textContent='Run ID: '+safe(run.run_id);
      currentRunId=run.run_id||null;
    }catch(error){
      byId('daily-scanner-run-status').textContent='Scan not started';
      showError(error.message);
    }finally{
      state.active=false;
      await refreshStatus();
    }
  }
  async function refreshHistory(){
    try{
      const page=await request(`${api}/history?limit=${state.historyLimit}&offset=${state.historyOffset}`);
      state.historyTotal=page.total;
      const current=Math.floor(state.historyOffset/state.historyLimit)+1;
      const pages=Math.max(1,Math.ceil(page.total/state.historyLimit));
      byId('daily-scanner-history-page').textContent=`Page ${current} of ${pages}`;
      byId('daily-scanner-history-prev').disabled=state.historyOffset===0;
      byId('daily-scanner-history-next').disabled=state.historyOffset+state.historyLimit>=page.total;
      if(!page.runs.length){byId('daily-scanner-history').innerHTML='<p class="daily-scanner-muted">No daily scan history yet.</p>';return;}
      byId('daily-scanner-history').innerHTML=page.runs.map(run=>`<div class="daily-scanner-history-row"><button type="button" data-daily-history="${escapeHtml(run.run_id)}"><strong>${escapeHtml(formatDate(run.finished_at||run.started_at))}</strong> · ${escapeHtml(run.status)} · ${escapeHtml(run.total_signals??0)} signals</button></div>`).join('');
      byId('daily-scanner-history').querySelectorAll('[data-daily-history]').forEach(button=>button.addEventListener('click',()=>openHistoryRun(button.dataset.dailyHistory)));
    }catch(error){byId('daily-scanner-history').innerHTML=`<p class="daily-scanner-error">${escapeHtml(error.message)}</p>`;}
  }
  async function openHistoryRun(runId){
    try{renderSummary(await request(`${api}/history/${encodeURIComponent(runId)}`));}catch(error){showError(error.message);}
  }
  byId('daily-scanner-run').addEventListener('click',startScan);
  byId('daily-scanner-search').addEventListener('input',event=>{state.search=event.target.value;const run=state.latest;if(run)renderCandidates(run.signals||[],run.near_misses||[]);});
  byId('daily-scanner-history-prev').addEventListener('click',()=>{state.historyOffset=Math.max(0,state.historyOffset-state.historyLimit);refreshHistory();});
  byId('daily-scanner-history-next').addEventListener('click',()=>{if(state.historyOffset+state.historyLimit<state.historyTotal){state.historyOffset+=state.historyLimit;refreshHistory();}});
  let initialized=false,headerTimer=null,statusTimer=null,currentRunId=null;
  function initializeDaily(){if(!initialized){initialized=true;headerTimer=window.setInterval(refreshHeader,15000);}refreshHeader();refreshLatest();refreshStatus();refreshHistory();}
  function pauseDaily(){if(headerTimer!==null){window.clearInterval(headerTimer);headerTimer=null;}if(statusTimer!==null){window.clearInterval(statusTimer);statusTimer=null;}}
  window.addEventListener('nexus:daily-open',initializeDaily);
  window.addEventListener('nexus:daily-close',pauseDaily);
})();
</script>
"""
