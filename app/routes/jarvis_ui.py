JARVIS_STYLES = """
:root{color-scheme:dark;--bg:#050b14;--bg-raised:#091522;--surface:rgba(12,27,42,.82);--surface-strong:#0d1d2b;--line:rgba(106,202,231,.18);--line-bright:rgba(97,223,255,.48);--cyan:#62e5ff;--blue:#368dff;--white:#effaff;--muted:#91a9b8;--green:#66f3b1;--amber:#ffd27a;--red:#ff8190;--shadow:0 24px 80px rgba(0,0,0,.4)}
*{box-sizing:border-box}html{min-height:100%;background:var(--bg)}body{min-height:100vh;margin:0;padding:0 0 max(28px,env(safe-area-inset-bottom));background:radial-gradient(ellipse at 50% 28%,#102b3c 0,#081421 34%,#050b14 72%);color:var(--white);font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;overflow-x:hidden}body:before{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;background-image:radial-gradient(1px 1px at 9% 18%,#a7f3ff88 99%,transparent),radial-gradient(1px 1px at 77% 12%,#a7f3ff77 99%,transparent),radial-gradient(1.5px 1.5px at 59% 68%,#a7f3ff55 99%,transparent),radial-gradient(1px 1px at 24% 83%,#a7f3ff66 99%,transparent),radial-gradient(1px 1px at 92% 52%,#a7f3ff55 99%,transparent);background-size:380px 340px;opacity:.5;animation:star-drift 90s linear infinite}
button,input{font:inherit}button{color:inherit}.nexus-header{position:relative;z-index:1;height:76px;max-width:1440px;margin:0 auto;padding:0 34px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid rgba(115,210,239,.1)}.nexus-brand{display:flex;align-items:center;gap:12px;color:var(--white);text-decoration:none;letter-spacing:.2em;font-size:.92rem;font-weight:700}.nexus-mark{width:28px;height:28px;display:inline-grid;place-items:center;border:1px solid var(--cyan);border-radius:50%;box-shadow:0 0 18px #42c8ee40;color:var(--cyan);font-size:.75rem}.header-status{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:.75rem;letter-spacing:.12em;text-transform:uppercase}.status-dot{width:8px;height:8px;border-radius:50%;background:#687b88;box-shadow:0 0 10px currentColor}.status-dot.live{background:var(--green);color:var(--green);box-shadow:0 0 13px var(--green)}
.nexus-home{position:relative;z-index:1;max-width:1280px;margin:0 auto;padding:44px 30px 60px}.home-hero{text-align:center}.eyebrow{color:var(--cyan);font-size:.72rem;letter-spacing:.34em;text-transform:uppercase}.hero-title{margin:17px 0 0;font-size:clamp(1.1rem,2.3vw,1.65rem);font-weight:500;letter-spacing:.38em}.hero-nexus{margin:5px 0 3px;font-size:clamp(2rem,4vw,3rem);font-weight:300;letter-spacing:.45em;padding-left:.45em}.hero-tagline{margin:0;color:var(--muted);letter-spacing:.07em;font-size:.92rem}
.reactor-wrap{width:min(310px,76vw);aspect-ratio:1;margin:24px auto 15px;position:relative;display:grid;place-items:center}.reactor-button{position:relative;z-index:2;width:48%;aspect-ratio:1;border:1px solid #65eaffcc;border-radius:50%;cursor:pointer;color:var(--white);background:radial-gradient(circle at 50% 44%,#a4f6ff 0,#5bdcf7 12%,#1778ae 29%,#092337 56%,#06121e 71%);box-shadow:0 0 20px #51dbff90,0 0 54px #139edb72,inset 0 0 25px #9df3ff80;transition:transform .25s ease,filter .25s ease,box-shadow .25s ease}.reactor-button:hover{transform:scale(1.045);filter:brightness(1.12)}.reactor-button:focus-visible,.mission-card:focus-visible,.nexus-button:focus-visible,.sort-button:focus-visible{outline:2px solid #fff;outline-offset:5px}.reactor-button:active{transform:scale(.97)}.reactor-label{display:block;font-size:.76rem;letter-spacing:.2em;text-shadow:0 1px 10px #00131d;font-weight:750}.reactor-ring{position:absolute;inset:6%;border:1px solid #56dfff55;border-radius:50%;box-shadow:0 0 24px #18bdea24,inset 0 0 24px #18bdea1c;animation:ring-turn 32s linear infinite}.reactor-ring:before,.reactor-ring:after{content:"";position:absolute;border:1px solid #53d8ff40;border-radius:50%}.reactor-ring:before{inset:8%;transform:rotateX(66deg) rotate(25deg)}.reactor-ring:after{inset:15%;transform:rotateY(67deg) rotate(-35deg)}.reactor-ring.ring-two{inset:0;border-style:dashed;border-color:#76efff32;animation:ring-turn 50s linear infinite reverse}.reactor-ring.ring-three{inset:13%;border-color:#47c5ff5c;animation:ring-turn 24s linear infinite}.reactor-orbit{position:absolute;inset:2% 14%;border:1px solid #75e7ff28;border-radius:50%;transform:rotate(58deg);animation:orbit-pulse 4.8s ease-in-out infinite}.reactor-caption{position:absolute;bottom:2%;left:0;right:0;color:var(--muted);font-size:.66rem;letter-spacing:.22em;text-transform:uppercase}.home-link-state{min-height:22px;margin-top:8px;color:var(--muted);font-size:.79rem;letter-spacing:.12em;text-transform:uppercase}.home-link-state.live{color:var(--green)}.home-link-state.error{color:var(--amber)}
.mission-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px;margin:28px auto 0;max-width:1080px}.mission-card{position:relative;min-height:158px;overflow:hidden;display:grid;grid-template-columns:94px 1fr;align-items:center;gap:18px;text-align:left;padding:22px;border:1px solid var(--line);border-radius:16px;background:linear-gradient(130deg,rgba(16,43,61,.86),rgba(7,18,30,.88));box-shadow:var(--shadow);cursor:pointer;transition:transform .25s,border-color .25s,background .25s}.mission-card:hover{transform:translateY(-3px);border-color:var(--line-bright);background:linear-gradient(130deg,rgba(17,57,76,.96),rgba(7,18,30,.95))}.mission-art{width:88px;height:88px;color:var(--cyan);filter:drop-shadow(0 0 12px #22c7ff60)}.mission-index{color:var(--cyan);font-size:.65rem;letter-spacing:.22em}.mission-title{margin:8px 0 6px;font-size:.96rem;letter-spacing:.12em}.mission-copy{margin:0;color:var(--muted);font-size:.82rem;line-height:1.55}.home-telemetry{max-width:1080px;margin:34px auto 0}.section-kicker{display:flex;align-items:center;gap:14px;color:var(--muted);font-size:.69rem;letter-spacing:.22em;text-transform:uppercase}.section-kicker:after{content:"";height:1px;flex:1;background:linear-gradient(90deg,var(--line-bright),transparent)}.telemetry-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-top:14px}.telemetry-tile{min-height:94px;padding:16px 18px;border:1px solid var(--line);border-radius:12px;background:linear-gradient(145deg,#102033bc,#08131fce)}.telemetry-label{color:var(--muted);font-size:.67rem;letter-spacing:.16em}.telemetry-value{display:block;margin-top:9px;font-size:1.08rem;font-variant-numeric:tabular-nums;letter-spacing:.04em}.telemetry-value.unavailable{color:#7d929e;font-size:.8rem;letter-spacing:.12em}.telemetry-meta{margin-top:12px;display:flex;justify-content:space-between;gap:12px;color:var(--muted);font-size:.72rem;line-height:1.5}.telemetry-freshness{color:var(--amber)}
.workspace{position:relative;z-index:1;max-width:1440px;margin:0 auto;padding:30px clamp(14px,3vw,40px) 55px}.workspace-top{display:flex;align-items:center;gap:16px;margin-bottom:20px}.nexus-button{min-height:44px;padding:10px 15px;border:1px solid var(--line-bright);border-radius:9px;background:linear-gradient(120deg,#0d3043,#0a1a29);cursor:pointer}.workspace-title{margin:0;font-size:1.05rem;letter-spacing:.16em}.workspace-description{margin:5px 0 0;color:var(--muted);font-size:.82rem}.workspace-content{min-width:0}.panel{padding:clamp(16px,2.5vw,25px);margin:14px 0;border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:0 18px 56px #0003;backdrop-filter:blur(16px)}.row{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}.panel button,.panel input,.scanner-panel button,.scanner-panel input{font:inherit}.panel button,.scanner-panel button{min-height:44px;padding:10px 15px;border:1px solid var(--line-bright);border-radius:8px;background:linear-gradient(120deg,#0e4b66,#103450);color:var(--white);cursor:pointer}.panel button:hover,.scanner-panel button:hover{filter:brightness(1.2)}.panel input{min-height:44px;padding:10px;border:1px solid var(--line);border-radius:8px;background:#06111b;color:var(--white)}.panel input:focus-visible,.panel button:focus-visible,.scanner-panel button:focus-visible{outline:2px solid var(--cyan);outline-offset:3px}.status{min-height:24px;margin-top:9px;color:var(--muted)}.status[role=status]{font-size:.86rem}.panel pre{max-width:100%;overflow:auto}.scanner-panel{padding:clamp(16px,2.5vw,25px);border:1px solid var(--line);border-radius:14px;background:var(--surface);box-shadow:0 18px 56px #0003}.scanner-panel h2,.scanner-panel h3{color:var(--white);letter-spacing:.07em}.scanner-panel h3{font-size:.93rem}.scanner-panel .scanner-meta span,.scanner-panel .scanner-metric,.scanner-panel .scanner-card,.scanner-panel .scanner-candle{border:1px solid var(--line);border-radius:9px;padding:12px;background:rgba(7,21,33,.88)}.scanner-panel .scanner-muted{color:var(--muted)}.scanner-panel .scanner-table-wrap{max-width:100%;overflow-x:auto;border:1px solid var(--line);border-radius:9px}.scanner-panel .scanner-table th,.scanner-panel .scanner-table td{border-bottom:1px solid #b2eafa18}.scanner-panel .scanner-table th button{white-space:nowrap;min-height:40px;padding:7px 10px;border-color:transparent;background:#0d283a;color:var(--white)}.scanner-panel .scanner-error{color:#ffd4d8;background:#421d2a;border-color:#9c4a59}.scanner-panel .scanner-breakout{background:#0d283a}.scanner-panel .scanner-history-row button{background:#0d2030;color:var(--white)}.scanner-panel .scanner-verification{padding:14px;border:1px solid var(--line);border-radius:12px;background:#091724}
[hidden]{display:none!important}.nexus-footer{max-width:1280px;margin:0 auto;padding:0 30px;color:#607887;text-align:center;font-size:.65rem;letter-spacing:.2em;text-transform:uppercase}
@keyframes ring-turn{to{transform:rotate(360deg)}}@keyframes orbit-pulse{0%,100%{opacity:.42;transform:rotate(58deg) scale(.98)}50%{opacity:.85;transform:rotate(68deg) scale(1.02)}}@keyframes star-drift{to{background-position:0 680px}}body.page-hidden:before,body.page-hidden .reactor-ring,body.page-hidden .reactor-orbit{animation-play-state:paused}
@media(max-width:720px){.nexus-header{height:64px;padding:0 17px}.nexus-home{padding:30px 17px 38px}.mission-grid{grid-template-columns:1fr;gap:12px;margin-top:20px}.mission-card{min-height:136px;padding:17px;grid-template-columns:76px 1fr}.mission-art{width:70px;height:70px}.telemetry-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.telemetry-tile{padding:13px;min-height:86px}.telemetry-tile:last-child{grid-column:1/-1}.telemetry-meta{flex-direction:column;gap:5px}.workspace{padding:18px 12px 35px}.workspace-top{align-items:flex-start}.workspace .panel{padding:15px}.header-status{font-size:.65rem;letter-spacing:.08em}.reactor-wrap{width:min(278px,72vw);margin-top:22px}.hero-title{letter-spacing:.25em}.hero-nexus{letter-spacing:.35em;padding-left:.35em}.nexus-footer{padding:0 17px}}
@media(max-width:380px){.nexus-header{padding:0 12px}.nexus-brand{font-size:.78rem;gap:8px}.header-status{font-size:.59rem}.nexus-home{padding-inline:13px}.mission-card{grid-template-columns:60px 1fr;gap:12px;padding:14px}.mission-art{width:58px;height:58px}.telemetry-value{font-size:.94rem}.workspace-title{font-size:.91rem}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{scroll-behavior:auto!important;animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important}}
"""

JARVIS_HOME_HTML = """
<body>
<header class="nexus-header">
  <a class="nexus-brand" href="/mobile" aria-label="Nexus home">
    <span class="nexus-mark" aria-hidden="true">N</span><span>NEXUS</span>
  </a>
  <div class="header-status"><span id="header-link-dot" class="status-dot" aria-hidden="true"></span><span id="header-link-label">LINK CHECKING</span></div>
</header>
<main class="nexus-home" id="home-screen">
  <section class="home-hero" aria-labelledby="hero-title">
    <div class="eyebrow">TRADING INTELLIGENCE</div>
    <h1 class="hero-nexus" id="hero-title">NEXUS</h1>
    <p class="hero-tagline">Your market command system.</p>
    <div class="reactor-wrap">
      <div class="reactor-ring ring-two" aria-hidden="true"></div>
      <div class="reactor-ring" aria-hidden="true"></div>
      <div class="reactor-ring ring-three" aria-hidden="true"></div>
      <div class="reactor-orbit" aria-hidden="true"></div>
      <button id="kite-login" class="reactor-button" type="button" aria-label="Connect to Zerodha">
        <span id="reactor-label" class="reactor-label">POWER UP</span>
      </button>
      <div class="reactor-caption">NEXUS CORE · SECURE KITE LINK</div>
    </div>
    <div id="kite-status" class="home-link-state" role="status" aria-live="polite">ZERODHA LINK // CHECKING</div>
    <div id="connection-message" class="home-link-state" aria-live="polite">Verifying server-side session.</div>
    <button id="kite-logout" class="nexus-button" type="button" hidden>DISCONNECT</button>
  </section>
  <section id="mission-nav" class="mission-grid" aria-label="Nexus missions" hidden>
    <button class="mission-card" type="button" data-open-screen="stage-operations">
      <svg class="mission-art" viewBox="0 0 100 100" role="img" aria-label="Original launch vehicle outline">
        <path d="M50 8c14 13 21 29 21 48l-13 9-8 22-8-22-13-9C29 37 36 21 50 8Z" fill="none" stroke="currentColor" stroke-width="2"/>
        <path d="M50 23v39M41 49h18M29 52l-13 12 13 4M71 52l13 12-13 4M42 67l8 13 8-13" fill="none" stroke="currentColor" stroke-width="1.5"/>
        <circle cx="50" cy="39" r="6" fill="none" stroke="currentColor" stroke-width="1.5"/>
        <path d="M38 72c-2 7-1 12 2 17m22-17c2 7 1 12-2 17" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
      </svg>
      <span><span class="mission-index">MISSION 01</span><h2 class="mission-title">STAGE OPERATIONS</h2><p class="mission-copy">Stage 0 acquisition, Stage 1 intelligence and Stage 2 symbol analysis.</p></span>
    </button>
    <button class="mission-card" type="button" data-open-screen="intraday-scanner">
      <svg class="mission-art" viewBox="0 0 100 100" role="img" aria-label="Original energy shield emblem">
        <path d="M50 9 82 22v23c0 21-12 36-32 47C30 81 18 66 18 45V22L50 9Z" fill="none" stroke="currentColor" stroke-width="2"/>
        <path d="M50 20 72 29v16c0 15-8 26-22 35-14-9-22-20-22-35V29l22-9Z" fill="none" stroke="currentColor" stroke-width="1.5"/>
        <path d="m38 50 8 8 17-19" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
      <span><span class="mission-index">MISSION 02</span><h2 class="mission-title">INTRADAY SCANNER</h2><p class="mission-copy">Monitor the NSE universe, discover qualifying setups and inspect breakout candidates.</p></span>
    </button>
    <button class="mission-card" type="button" data-open-screen="daily-scanner">
      <svg class="mission-art" viewBox="0 0 100 100" role="img" aria-label="Original circular energy shield">
        <circle cx="50" cy="50" r="42" fill="none" stroke="currentColor" stroke-width="2"/>
        <circle cx="50" cy="50" r="34" fill="none" stroke="currentColor" stroke-width="4" opacity=".75"/>
        <circle cx="50" cy="50" r="24" fill="none" stroke="currentColor" stroke-width="1.5"/>
        <path d="M50 24l7 17 18 2-14 12 4 18-15-9-15 9 4-18-14-12 18-2Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
        <circle cx="50" cy="50" r="5" fill="#62e5ff" opacity=".7"/>
      </svg>
      <span><span class="mission-index">MISSION 03</span><h2 class="mission-title">DAILY SCANNER</h2><p class="mission-copy">Discover daily Heikin-Ashi DWMA crossover opportunities across the NSE universe.</p></span>
    </button>
    <button class="mission-card" type="button" data-open-screen="mission04-rover">
      <svg class="mission-art" viewBox="0 0 100 100" role="img" aria-label="NIFTY 50 Intrabar Futures Rover emblem">
        <circle cx="50" cy="50" r="41" fill="none" stroke="currentColor" stroke-width="2"/>
        <circle cx="50" cy="50" r="31" fill="none" stroke="currentColor" stroke-width="1.5" opacity=".7"/>
        <path d="M22 67c12-18 44-28 56-38" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/>
        <path d="M25 72h50M32 60l9-7 9 4 9-10 15-1" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
        <circle cx="50" cy="50" r="5" fill="#62e5ff" opacity=".8"/>
      </svg>
      <span><span class="mission-index">MISSION 04</span><h2 class="mission-title">NIFTY 50 INTRABAR FUTURES ROVER</h2><p class="mission-copy">Paper futures entries on NIFTY 50 spot breakouts.</p></span>
    </button>
    <button class="mission-card" type="button" data-open-screen="mission05-rover">
      <svg class="mission-art" viewBox="0 0 100 100" role="img" aria-label="Original black panther mask">
        <path d="M17 37 10 13l25 12 15-6 15 6 25-12-7 24 3 19-9 24-27 13-27-13-9-24Z" fill="#101620" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/>
        <path d="m22 43 19 6-7 8-12-5m56-9-19 6 7 8 12-5M50 25v29m-12 9 12 6 12-6M35 76l15 9 15-9" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
        <path d="m40 58 10 6 10-6" fill="none" stroke="currentColor" stroke-width="1.5"/>
      </svg>
      <span><span class="mission-index">MISSION 05</span><h2 class="mission-title">NIFTY 50 INTRABAR OPTIONS PANTHER</h2><p class="mission-copy">Paper options entries on NIFTY 50 spot breakouts.</p></span>
    </button>
  </section>
  <section id="market-telemetry" class="home-telemetry" aria-labelledby="telemetry-title" hidden>
    <div class="section-kicker" id="telemetry-title">MARKET INTELLIGENCE · SERVER-CACHED</div>
    <div class="telemetry-grid">
      <article class="telemetry-tile"><span class="telemetry-label">NIFTY 50</span><strong id="telemetry-nifty" class="telemetry-value unavailable">DATA UNAVAILABLE</strong></article>
      <article class="telemetry-tile"><span class="telemetry-label">BANK NIFTY</span><strong id="telemetry-banknifty" class="telemetry-value unavailable">DATA UNAVAILABLE</strong></article>
      <article class="telemetry-tile"><span class="telemetry-label">MARKET STATUS · LAST SCAN</span><strong id="telemetry-market-status" class="telemetry-value">UNKNOWN</strong></article>
    </div>
    <div class="telemetry-meta"><span id="telemetry-source">Index values are not available from the existing cached APIs.</span><span id="telemetry-updated">Last scanner status: unavailable</span><span id="telemetry-freshness" class="telemetry-freshness">DATA FRESHNESS · UNKNOWN</span></div>
  </section>
</main>
"""

JARVIS_HOME_SCRIPT = """
(() => {
  const home = document.getElementById('home-screen');
  const missionNav = document.getElementById('mission-nav');
  const stageScreen = document.getElementById('stage-screen');
  const scannerScreen = document.getElementById('scanner-screen');
  const dailyScreen = document.getElementById('daily-screen');
  const mission04Screen = document.getElementById('mission04-rover-screen');
  const mission05Screen = document.getElementById('mission05-rover-screen');
  const screens = {'stage-operations':stageScreen,'intraday-scanner':scannerScreen,'daily-scanner':dailyScreen,'mission04-rover':mission04Screen,'mission05-rover':mission05Screen};
  let authenticated = false;
  let authRefreshing = false;
  let telemetryRefreshing = false;
  let telemetryTimer = null;
  const byId = id => document.getElementById(id);
  function setView(name, updateHistory=true) {
    if(name !== 'home' && (!authenticated || !screens[name])) name = 'home';
    home.hidden = name !== 'home';
    Object.entries(screens).forEach(([key,screen]) => { screen.hidden = key !== name; });
    document.body.dataset.activeView = name;
    if(updateHistory) {
      const url = new URL(window.location.href);
      url.hash = name === 'home' ? '' : name;
      window.history.pushState({nexusView:name},'',url);
    }
    if(name === 'intraday-scanner') window.dispatchEvent(new Event('nexus:scanner-open'));
    else window.dispatchEvent(new Event('nexus:scanner-close'));
    if(name === 'daily-scanner') window.dispatchEvent(new Event('nexus:daily-open'));
    else window.dispatchEvent(new Event('nexus:daily-close'));
    if(name === 'mission04-rover') window.dispatchEvent(new Event('nexus:mission04-open'));
    if(name === 'mission05-rover') window.dispatchEvent(new Event('nexus:mission05-open'));
  }
  function viewFromLocation() {
    const name = window.location.hash.slice(1);
    return screens[name] ? name : 'home';
  }
  function markSessionExpired() {
    authenticated=false;
    byId('header-link-dot').classList.remove('live');
    byId('header-link-label').textContent='ZERODHA LINK · OFFLINE';
    byId('kite-status').textContent='ZERODHA LINK // DISCONNECTED';
    byId('kite-status').classList.remove('live');
    byId('reactor-label').textContent='POWER UP';
    byId('kite-login').disabled=false;
    byId('kite-logout').hidden=true;
    missionNav.hidden=true;
    byId('market-telemetry').hidden=true;
    byId('connection-message').textContent='The server rejected the Kite session. Reconnect to continue.';
    if(telemetryTimer!==null) { window.clearInterval(telemetryTimer); telemetryTimer=null; }
    setView('home',false);
  }
  async function refreshKiteStatus() {
    if(authRefreshing) return authenticated;
    authRefreshing=true;
    const label=byId('kite-status');
    const detail=byId('connection-message');
    try {
      const response=await fetch('/auth/zerodha/status',{cache:'no-store'});
      if(!response.ok) throw new Error('Session status could not be verified.');
      const state=await response.json();
      authenticated=state.authenticated===true && state.session_valid===true;
      byId('header-link-dot').classList.toggle('live',authenticated);
      byId('header-link-label').textContent=authenticated?'ZERODHA LINK · LIVE':'ZERODHA LINK · OFFLINE';
      label.textContent=authenticated?'ZERODHA LINK // LIVE':'ZERODHA LINK // DISCONNECTED';
      label.classList.toggle('live',authenticated);
      byId('reactor-label').textContent=authenticated?'SYSTEM LIVE':'POWER UP';
      byId('kite-login').setAttribute('aria-label',authenticated?'Zerodha connection is live':'Connect to Zerodha');
      byId('kite-login').disabled=authenticated;
      byId('kite-logout').hidden=!authenticated;
      missionNav.hidden=!authenticated;
      byId('market-telemetry').hidden=!authenticated;
      detail.classList.remove('error');
      detail.textContent=authenticated?'Secure server-side session verified.':'Connect Zerodha to unlock your missions.';
      if(authenticated) {
        await refreshMarketTelemetry();
        if(telemetryTimer===null) telemetryTimer=window.setInterval(refreshMarketTelemetry,60000);
        const preferred=viewFromLocation();
        if(preferred!=='home' && document.body.dataset.activeView==='home') setView(preferred,false);
      } else {
        if(telemetryTimer!==null) { window.clearInterval(telemetryTimer); telemetryTimer=null; }
        setView('home',false);
      }
      return authenticated;
    } catch(error) {
      authenticated=false;
      byId('header-link-dot').classList.remove('live');
      byId('header-link-label').textContent='LINK STATUS UNKNOWN';
      label.textContent='ZERODHA LINK // UNVERIFIED';
      label.classList.remove('live');
      byId('reactor-label').textContent='RETRY LINK';
      byId('kite-login').disabled=false;
      byId('kite-logout').hidden=true;
      missionNav.hidden=true;
      byId('market-telemetry').hidden=true;
      detail.classList.add('error');
      detail.textContent=error.message+' No authenticated state is assumed.';
      if(telemetryTimer!==null) { window.clearInterval(telemetryTimer); telemetryTimer=null; }
      setView('home',false);
      return false;
    } finally {
      authRefreshing=false;
    }
  }
  async function refreshMarketTelemetry() {
    if(telemetryRefreshing) return;
    telemetryRefreshing=true;
    const statusNode=byId('telemetry-market-status');
    const updatedNode=byId('telemetry-updated');
    const freshnessNode=byId('telemetry-freshness');
    try {
      const response=await fetch('/api/intraday-scanner/status',{cache:'no-store'});
      if(!response.ok) throw new Error('Scanner status is unavailable.');
      const payload=await response.json();
      const run=payload.current_run;
      const market=run && run.market_status;
      if(!market || typeof market.open!=='boolean') {
        statusNode.textContent='UNKNOWN';
        updatedNode.textContent='Last scanner status: unavailable';
        freshnessNode.textContent='DATA FRESHNESS · UNKNOWN';
        return;
      }
      statusNode.textContent=market.open?'CACHED · OPEN':'CACHED · CLOSED';
      const observedAt=run.finished_at || run.started_at;
      const timestamp=observedAt ? new Date(observedAt) : null;
      if(!timestamp || Number.isNaN(timestamp.getTime())) {
        updatedNode.textContent='Last scanner status: timestamp unavailable';
        freshnessNode.textContent='DATA FRESHNESS · UNKNOWN';
        return;
      }
      const age=Math.max(0,Date.now()-timestamp.getTime());
      const minutes=Math.floor(age/60000);
      updatedNode.textContent='Last scanner status: '+new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',dateStyle:'medium',timeStyle:'medium'}).format(timestamp)+' IST';
      freshnessNode.textContent=age>1800000?'CACHED · STALE ('+minutes+' min)':'CACHED · '+minutes+' min old';
    } catch(_) {
      statusNode.textContent='UNKNOWN';
      updatedNode.textContent='Last scanner status: unavailable';
      freshnessNode.textContent='DATA FRESHNESS · UNKNOWN';
    } finally {
      telemetryRefreshing=false;
    }
  }
  byId('kite-login').addEventListener('click',async()=>{
    if(authenticated) return;
    const detail=byId('connection-message');
    detail.textContent='Starting secure Zerodha login...';
    try {
      const response=await fetch('/auth/zerodha/login',{cache:'no-store'});
      const data=await response.json();
      if(!response.ok || !data.login_url) throw new Error('Unable to start secure Zerodha login.');
      window.location.assign(data.login_url);
    } catch(error) {
      detail.classList.add('error');
      detail.textContent=error.message;
    }
  });
  byId('kite-logout').addEventListener('click',async()=>{
    try {
      const response=await fetch('/auth/zerodha/logout',{method:'POST'});
      if(!response.ok) throw new Error('Unable to disconnect Zerodha.');
      await refreshKiteStatus();
    } catch(error) {
      byId('connection-message').textContent=error.message;
    }
  });
  document.querySelectorAll('[data-open-screen]').forEach(button=>button.addEventListener('click',()=>setView(button.dataset.openScreen)));
  document.querySelectorAll('[data-home]').forEach(button=>button.addEventListener('click',()=>setView('home')));
  window.addEventListener('popstate',()=>setView(viewFromLocation(),false));
  document.addEventListener('visibilitychange',()=>{
    document.body.classList.toggle('page-hidden',document.hidden);
    if(document.hidden) return;
    refreshKiteStatus();
  });
  window.addEventListener('nexus:auth-expired',markSessionExpired);
  refreshKiteStatus();
  window.setInterval(()=>{if(!document.hidden) refreshKiteStatus();},60000);
})();
"""
