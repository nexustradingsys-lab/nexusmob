INTRADAY_SCANNER_HTML = """
<section class="panel scanner-panel" aria-labelledby="scanner-title">
  <h2 id="scanner-title">Intraday Scanner</h2>
  <div class="scanner-meta">
    <span>Market: <strong id="scanner-market-status">Checking...</strong></span>
    <span>Current IST: <strong id="scanner-current-time">--</strong></span>
    <span>Latest completed 15-minute candle: <strong id="scanner-latest-candle">--</strong></span>
    <span>Last successful scan: <strong id="scanner-last-scan">--</strong></span>
  </div>
  <div class="row scanner-actions">
    <button id="scanner-run" type="button">RUN INTRADAY SCAN</button>
    <span id="scanner-run-status" class="status" role="status" aria-live="polite">Ready</span>
  </div>
  <p id="scanner-run-id" class="scanner-muted"></p>
  <div id="scanner-progress" class="scanner-muted" aria-live="polite"></div>
  <p id="scanner-error" class="scanner-error" role="alert" hidden></p>

  <h3>Latest successful scan</h3>
  <div id="scanner-summary" class="scanner-metrics" aria-live="polite">
    <p class="scanner-muted">Loading latest successful scan...</p>
  </div>
  <h3>Candidates</h3>
  <div id="scanner-candidates" class="scanner-cards" aria-live="polite">
    <p class="scanner-muted">Loading candidates...</p>
  </div>
  <section id="scanner-verification" class="scanner-verification" aria-live="polite" hidden>
    <h3>Two-candle verification</h3>
    <div id="scanner-candle-details"></div>
  </section>

  <h3>Scan history</h3>
  <div id="scanner-history" class="scanner-history" aria-live="polite">
    <p class="scanner-muted">Loading scan history...</p>
  </div>
  <div class="row">
    <button id="scanner-history-prev" type="button" disabled>Previous</button>
    <span id="scanner-history-page" class="scanner-muted">Page 1</span>
    <button id="scanner-history-next" type="button" disabled>Next</button>
  </div>
</section>
<style>
.scanner-panel h2{margin-top:0}.scanner-meta,.scanner-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:12px 0}.scanner-meta span,.scanner-metric,.scanner-card,.scanner-candle{border:1px solid #d7dde3;border-radius:6px;padding:10px;background:#fbfcfd}.scanner-actions{align-items:center}.scanner-actions button{min-height:44px}.scanner-muted{color:#53616d;font-size:.92rem}.scanner-error{color:#9e2525;background:#fff0f0;border:1px solid #e8b6b6;border-radius:6px;padding:10px}.scanner-cards,.scanner-history{display:grid;gap:8px}.scanner-card{width:100%;text-align:left;color:#18212b;background:#fff}.scanner-card[aria-pressed=true]{border-color:#174d67;box-shadow:0 0 0 2px #174d6730}.scanner-card-title{font-weight:700}.scanner-card small{display:block;color:#53616d;margin-top:4px}.scanner-table-wrap{overflow-x:auto}.scanner-table{width:100%;border-collapse:collapse;font-size:.9rem}.scanner-table th,.scanner-table td{padding:9px 7px;border-bottom:1px solid #d7dde3;text-align:left;white-space:nowrap}.scanner-table th button{padding:5px;color:#18212b;background:#eef2f5;border:0}.scanner-verification{margin-top:14px}.scanner-candle-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.scanner-candle h4{margin:0 0 8px}.scanner-candle dl{display:grid;grid-template-columns:auto 1fr;gap:5px 9px;margin:0;font-size:.9rem}.scanner-candle dt{color:#53616d}.scanner-candle dd{margin:0;text-align:right;font-variant-numeric:tabular-nums}.scanner-breakout{margin-top:10px;padding:10px;background:#eef4f7;border-radius:6px}.scanner-direction{display:inline-block;padding:3px 8px;border-radius:999px;font-size:.78rem;font-weight:700;letter-spacing:.03em}.scanner-direction-long{color:#175b38;background:#e6f4eb;border:1px solid #a9d7b8}.scanner-direction-short{color:#8a3030;background:#fbeaea;border:1px solid #e5b3b3}.scanner-history-row{display:flex;justify-content:space-between;align-items:center;gap:10px}.scanner-history-row button{flex:1;text-align:left;background:#fff;color:#18212b}.scanner-history-row button[aria-current=true]{border-color:#174d67}.scanner-sort{cursor:pointer}@media(max-width:520px){.scanner-candle-grid{grid-template-columns:1fr}.scanner-actions{align-items:stretch}.scanner-actions button{width:100%}.scanner-meta{grid-template-columns:1fr 1fr}}
</style>
<script>
(() => {
  const api = '/api/intraday-scanner';
  const state = { active: false, historyOffset: 0, historyLimit: 10, historyTotal: 0, selectedSymbol: null, latest: null, sortKey: 'confirmation_minus_setup_high_pct', sortDesc: true, pollTimer: null };
  const candidateSorting = (() => {
    const columns = {
      company_name: { type: 'text', value: row => row.company_name || row.symbol },
      symbol: { type: 'text', value: row => row.symbol },
      setup_candle_time: { type: 'date', value: row => row.setup_candle_time },
      confirmation_candle_time: { type: 'date', value: row => row.confirmation_candle_time || row.latest_signal_time },
      direction: { type: 'direction', value: row => row.direction },
      confirmation_minus_setup_high_pct: { type: 'number', value: row => row.breakout_pct ?? row.confirmation_minus_setup_high_pct },
      confirmation_minus_setup_high_points: { type: 'number', value: row => row.breakout_points ?? row.confirmation_minus_setup_high_points },
      details: { type: 'text', value: row => row.symbol }
    };
    function comparable(value, type) {
      if(value === null || value === undefined || value === '') return null;
      if(type === 'number') {
        const numeric = Number(value);
        return Number.isFinite(numeric) ? numeric : null;
      }
      if(type === 'date') {
        const timestamp = Date.parse(value);
        return Number.isFinite(timestamp) ? timestamp : null;
      }
      if(type === 'direction') {
        return ({LONG:0,SHORT:1})[String(value).toUpperCase()] ?? null;
      }
      return String(value);
    }
    function sort(candidates, key, descending) {
      const column = columns[key];
      if(!column) return [...candidates];
      return [...candidates].sort((first, second) => {
        const firstValue = comparable(column.value(first), column.type);
        const secondValue = comparable(column.value(second), column.type);
        if(firstValue === null || secondValue === null) {
          if(firstValue === secondValue) return 0;
          return firstValue === null ? 1 : -1;
        }
        let comparison = column.type === 'text'
          ? firstValue.localeCompare(secondValue, undefined, {sensitivity:'base'})
          : firstValue - secondValue;
        return descending ? -comparison : comparison;
      });
    }
    function next(sortKey, sortDesc, key) {
      return key === sortKey
        ? {sortKey:key, sortDesc:!sortDesc}
        : {sortKey:key, sortDesc:false};
    }
    return {sort, next};
  })();
  const byId = id => document.getElementById(id);
  const safe = value => String(value ?? '—');
  const escapeHtml = value => safe(value).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const showError = message => { const node=byId('scanner-error'); node.textContent=message; node.hidden=!message; };
  const formatDate = value => { if(!value) return '—'; const date=new Date(value); return Number.isNaN(date.getTime())?safe(value):new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'short'}).format(date)+' IST'; };
  const number = value => value === null || value === undefined || value === '' || !Number.isFinite(Number(value)) ? '—' : Number(value).toFixed(2);
  async function request(path, options={}) {
    let response;
    try { response=await fetch(path,options); }
    catch (_) { throw new Error('Unable to reach the scanner service. Check the connection and try again.'); }
    let data={}; try { data=await response.json(); } catch (_) {}
    if(!response.ok) {
      const detail=data.detail;
      if(response.status===401) { window.dispatchEvent(new Event('nexus:auth-expired')); throw new Error('Kite session expired or unavailable. Connect Zerodha above, then retry.'); }
      if(response.status===409 && detail && typeof detail==='object') throw new Error(detail.message || 'Market is closed; no scan was started.');
      if(response.status===409) throw new Error(typeof detail==='string'?detail:'A scan could not be started.');
      throw new Error(typeof detail==='string'?detail:response.status===503?'Scanner service is unavailable. Try again later.':'Scanner request failed. Try again.');
    }
    return data;
  }
  function metric(label,value) { return `<div class="scanner-metric"><span class="scanner-muted">${escapeHtml(label)}</span><br><strong>${escapeHtml(safe(value))}</strong></div>`; }
  function renderSummary(run) {
    state.latest=run;
    const summary=run && run.summary || run || {};
    byId('scanner-summary').innerHTML = `<div class="scanner-metrics">
      ${metric('Universe size',summary.universe_size ?? summary.total_universe)}
      ${metric('Successfully evaluated',summary.successfully_evaluated)}
      ${metric('API failures',summary.api_failures)}
      ${metric('Insufficient history',summary.insufficient_history)}
      ${metric('Unique qualifying stocks',summary.qualifying_stock_count ?? summary.unique_signal_stocks)}
      ${metric('Qualifying candle pairs',summary.qualifying_candle_pair_count ?? summary.total_signal_candles)}
      ${metric('Long signal stocks',summary.long_signal_stocks ?? (run && run.long_signal_stocks))}
      ${metric('Short signal stocks',summary.short_signal_stocks ?? (run && run.short_signal_stocks))}
      ${metric('Latest completed candle',formatDate(summary.latest_completed_candle))}
    </div>`;
    byId('scanner-last-scan').textContent=formatDate(run && (run.finished_at || summary.scan_completed_at || summary.scan_time));
    renderCandidates(run && run.candidates || [],run && run.candle_pairs || []);
  }
  function renderCandidates(candidates,pairs) {
    if(!candidates.length) {
      byId('scanner-candidates').innerHTML='<p class="scanner-muted">No candidates in this successful scan.</p>';
      byId('scanner-verification').hidden=true;
      return;
    }
    const rows=candidateSorting.sort(candidates,state.sortKey,state.sortDesc);
    const sortButton=(key,label)=>`<button class="scanner-sort" type="button" data-sort-key="${key}" aria-label="${key==='details'?'Sort details by NSE symbol':'Sort by '+label}">${label}${state.sortKey===key?' '+(state.sortDesc?'▼':'▲'):''}</button>`;
    byId('scanner-candidates').innerHTML=`<div class="scanner-table-wrap"><table class="scanner-table"><thead><tr>
      <th>${sortButton('company_name','Company')}</th><th>${sortButton('symbol','NSE Symbol')}</th><th>${sortButton('direction','Direction')}</th><th>${sortButton('setup_candle_time','Setup time')}</th><th>${sortButton('confirmation_candle_time','Confirmation time')}</th>
      <th>${sortButton('confirmation_minus_setup_high_pct','Breakout %')}</th><th>${sortButton('confirmation_minus_setup_high_points','Breakout pts')}</th><th>${sortButton('details','Details')}</th>
      </tr></thead><tbody>${rows.map((row,index)=>`<tr>
        <td>${escapeHtml(row.company_name||row.symbol)}</td><td>${escapeHtml(row.symbol)}</td>
        <td>${row.direction==='LONG'||row.direction==='SHORT'?`<span class="scanner-direction scanner-direction-${row.direction.toLowerCase()}">${row.direction}</span>`:'—'}</td>
        <td>${escapeHtml(formatDate(row.setup_candle_time))}</td><td>${escapeHtml(formatDate(row.confirmation_candle_time||row.latest_signal_time))}</td>
        <td>${escapeHtml(number(row.breakout_pct ?? row.confirmation_minus_setup_high_pct))}%</td><td>${escapeHtml(number(row.breakout_points ?? row.confirmation_minus_setup_high_points))}</td>
        <td><button type="button" data-candidate-symbol="${escapeHtml(row.symbol)}" data-candidate-index="${index}" aria-label="Inspect ${escapeHtml(row.symbol)}">Inspect</button></td>
      </tr>`).join('')}</tbody></table></div>`;
    byId('scanner-candidates').querySelectorAll('.scanner-sort').forEach(button=>button.addEventListener('click',()=>{
      const next=candidateSorting.next(state.sortKey,state.sortDesc,button.dataset.sortKey);
      state.sortKey=next.sortKey;
      state.sortDesc=next.sortDesc;
      renderCandidates(candidates,pairs);
    }));
    byId('scanner-candidates').querySelectorAll('[data-candidate-symbol]').forEach(button=>button.addEventListener('click',()=>{
      const row=rows[Number(button.dataset.candidateIndex)];
      const matches=pairs.filter(pair=>pair.symbol===row.symbol);
      const selected=matches.find(pair=>pair.confirmation_candle_time===row.latest_signal_time) || matches[matches.length-1] || row;
      state.selectedSymbol=row.symbol;
      renderVerification(selected);
    }));
  }
  function candleBlock(title,prefix,row) {
    const fields=[['Date',row[prefix+'_candle_date']],['IST Timestamp',formatDate(row[prefix+'_candle_time'])],['HA Open',row[prefix+'_ha_open']],['HA High',row[prefix+'_ha_high']],['HA Low',row[prefix+'_ha_low']],['HA Close',row[prefix+'_ha_close']],['DWMA(10)',row[prefix+'_dwma']]];
    return `<article class="scanner-candle"><h4>${title}</h4><dl>${fields.map(([label,value],index)=>`<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(index<2?safe(value):number(value))}</dd>`).join('')}</dl></article>`;
  }
  function renderVerification(row) {
    if(!row || !row.setup_candle_time) { byId('scanner-verification').hidden=true; return; }
    byId('scanner-verification').hidden=false;
    const isShort=row.direction==='SHORT';
    const isLong=row.direction==='LONG';
    const setupLevelLabel=isShort?'Setup HA Low':isLong?'Setup HA High':'Breakout reference';
    const setupLevel=isShort?row.setup_ha_low:isLong?row.setup_ha_high:null;
    const usesWick=row.confirmation_basis==='HA_WICK';
    const confirmationLabel=usesWick?(isShort?'Low':'High'):'Close';
    const confirmationValue=usesWick?(isShort?row.confirmation_ha_low:row.confirmation_ha_high):row.confirmation_ha_close;
    const breakoutPoints=row.breakout_points ?? (isShort?row.confirmation_minus_setup_low_points:isLong?row.confirmation_minus_setup_high_points:null);
    const breakoutPct=row.breakout_pct ?? (isShort?row.confirmation_minus_setup_low_pct:isLong?row.confirmation_minus_setup_high_pct:null);
    byId('scanner-candle-details').innerHTML=`<div class="scanner-candle-grid">
      ${candleBlock('SETUP CANDLE','setup',row)}
      ${candleBlock('CONFIRMATION CANDLE','confirmation',row)}
    </div><div class="scanner-breakout"><strong>${escapeHtml(row.direction||'DIRECTION UNAVAILABLE')} BREAKOUT</strong><br>
      ${escapeHtml(setupLevelLabel)}: ${escapeHtml(setupLevel)} · Confirmation HA ${confirmationLabel}: ${escapeHtml(number(confirmationValue))}<br>
      Difference: ${escapeHtml(number(breakoutPoints))} points (${escapeHtml(number(breakoutPct))}%)
    </div>`;
  }
  async function refreshLatest() {
    try { const run=await request(api+'/latest'); renderSummary(run); }
    catch(error) {
      if(error.message==='No completed scanner run is available.') {
        byId('scanner-summary').innerHTML='<p class="scanner-muted">No successful scanner runs yet.</p>';
        byId('scanner-candidates').innerHTML='<p class="scanner-muted">Run a scan during market hours to see candidates.</p>';
      } else if(!state.latest) showError(error.message);
    }
  }
  function setActive(active) { state.active=active; byId('scanner-run').disabled=active; byId('scanner-run').setAttribute('aria-busy',String(active)); }
  async function refreshStatus() {
    try {
      const response=await request(api+'/status');
      const run=response.current_run;
      if(run && run.status==='RUNNING') {
        setActive(true);
        byId('scanner-run-status').textContent='Scan running';
        byId('scanner-run-id').textContent='Run ID: '+safe(run.run_id);
        const progress=response.progress;
        byId('scanner-progress').textContent=progress?`Processed ${progress.completed_stocks||0} of ${progress.total_stocks||run.universe_size||'—'} stocks${progress.active_symbol?' · Current: '+progress.active_symbol:''}`:'Preparing scan...';
        if(state.pollTimer===null) state.pollTimer=window.setInterval(refreshStatus,2500);
      } else {
        const wasActive=state.active;
        setActive(false);
        if(run) {
          byId('scanner-run-status').textContent=run.status==='COMPLETED'?'Last run completed':run.status==='FAILED'?'Last run failed':'Ready';
          byId('scanner-run-id').textContent='Run ID: '+safe(run.run_id);
          if(run.status==='FAILED') showError(run.failure_reason||'The scan failed. The previous successful results are still available.');
          else showError('');
        }
        byId('scanner-progress').textContent='';
        if(state.pollTimer!==null) { window.clearInterval(state.pollTimer); state.pollTimer=null; }
        if(wasActive) { await refreshLatest(); await refreshHistory(); }
      }
    } catch(error) { showError(error.message); }
  }
  async function startScan() {
    if(state.active) return;
    showError('');
    setActive(true);
    byId('scanner-run-status').textContent='Starting scan...';
    try {
      const run=await request(api+'/run',{method:'POST'});
      byId('scanner-run-status').textContent=run.status==='RUNNING'?'Scan running':safe(run.status);
      byId('scanner-run-id').textContent='Run ID: '+safe(run.run_id);
      await refreshStatus();
    } catch(error) {
      setActive(false);
      byId('scanner-run-status').textContent='Scan not started';
      showError(error.message);
      await refreshLatest();
    }
  }
  async function refreshHistory() {
    try {
      const page=await request(`${api}/history?limit=${state.historyLimit}&offset=${state.historyOffset}`);
      state.historyTotal=page.total;
      const current=Math.floor(state.historyOffset/state.historyLimit)+1;
      const pages=Math.max(1,Math.ceil(page.total/state.historyLimit));
      byId('scanner-history-page').textContent=`Page ${current} of ${pages}`;
      byId('scanner-history-prev').disabled=state.historyOffset===0;
      byId('scanner-history-next').disabled=state.historyOffset+state.historyLimit>=page.total;
      if(!page.runs.length) { byId('scanner-history').innerHTML='<p class="scanner-muted">No scan history yet.</p>'; return; }
      byId('scanner-history').innerHTML=page.runs.map(run=>`<div class="scanner-history-row"><button type="button" data-history-run="${escapeHtml(run.run_id)}">
        <strong>${escapeHtml(formatDate(run.finished_at||run.started_at))}</strong> · ${escapeHtml(run.status)}
        <small>${escapeHtml(run.qualifying_stock_count??0)} candidates · ${escapeHtml(run.successfully_evaluated??0)} evaluated</small>
      </button></div>`).join('');
      byId('scanner-history').querySelectorAll('[data-history-run]').forEach(button=>button.addEventListener('click',()=>openHistoryRun(button.dataset.historyRun)));
    } catch(error) { byId('scanner-history').innerHTML=`<p class="scanner-error">${escapeHtml(error.message)}</p>`; }
  }
  async function openHistoryRun(runId) {
    try {
      const run=await request(`${api}/history/${encodeURIComponent(runId)}`);
      if(run.status==='COMPLETED') renderSummary(run);
      else {
        byId('scanner-summary').innerHTML=`<p class="scanner-muted">Run ${escapeHtml(run.status)}; showing its archived details where available.</p>`;
        renderCandidates(run.candidates||[],run.candle_pairs||[]);
      }
      byId('scanner-last-scan').textContent=formatDate(run.finished_at||run.started_at);
      byId('scanner-run-id').textContent='Selected historical run: '+safe(run.run_id);
      if(run.failure_reason) showError(run.failure_reason);
    } catch(error) { showError(error.message); }
  }
  async function refreshScannerHeader() {
    const now=new Date();
    byId('scanner-current-time').textContent=new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'medium'}).format(now)+' IST';
    try {
      const status=await request(api+'/status');
      const market=status.current_run && status.current_run.market_status;
      const marketStatus=market?(market.open?'OPEN':'CLOSED'):'Unavailable';
      byId('scanner-market-status').textContent=market
        ? `${marketStatus} (${status.current_run.status==='RUNNING'?'scan in progress':'at last scan'})`
        : marketStatus;
      byId('scanner-latest-candle').textContent=formatDate(market&&market.latest_completed_candle || status.current_run&&status.current_run.latest_completed_candle);
    } catch(_) {
      byId('scanner-market-status').textContent='Unavailable';
      byId('scanner-latest-candle').textContent='—';
    }
  }
  byId('scanner-run').addEventListener('click',startScan);
  byId('scanner-history-prev').addEventListener('click',()=>{state.historyOffset=Math.max(0,state.historyOffset-state.historyLimit);refreshHistory();});
  byId('scanner-history-next').addEventListener('click',()=>{if(state.historyOffset+state.historyLimit<state.historyTotal){state.historyOffset+=state.historyLimit;refreshHistory();}});
  let initialized=false;
  let headerTimer=null;
  function initializeScanner() {
    if(initialized) {
      refreshScannerHeader(); refreshLatest(); refreshStatus(); refreshHistory();
      return;
    }
    initialized=true;
    refreshScannerHeader(); refreshLatest(); refreshStatus(); refreshHistory();
    headerTimer=window.setInterval(refreshScannerHeader,15000);
  }
  function pauseScanner() {
    if(headerTimer!==null) { window.clearInterval(headerTimer); headerTimer=null; }
    if(state.pollTimer!==null) { window.clearInterval(state.pollTimer); state.pollTimer=null; }
  }
  window.addEventListener('nexus:scanner-open',initializeScanner);
  window.addEventListener('nexus:scanner-close',pauseScanner);
})();
</script>
"""
