// Kiosk shell: owns the single `/ws/status` WebSocket connection, the
// shared run-status state, the global header chrome (connection
// indicator, Home button, STOP, compact status pill, notice line, paused-run
// and Klipper fault banners), and the tab switcher (issue #25).
//
// Page modules (run.js, tips.js) register themselves via `App.registerPage`
// and read run-status updates via `App.onStatus` instead of
// touching the WebSocket directly -- the shell is the one thing guaranteed
// to be alive regardless of which tab is active, so it's the one thing that
// owns the connection. Client-side view switching only (never a full page
// navigation): a real navigation would drop and re-establish this socket
// mid-run, which is unacceptable (see CLAUDE.md).
const App = (() => {
  let ws = null;
  let status = { status: 'idle', message: '', paused: false };
  const statusListeners = [];

  // ── shared run-status state ──────────────────────────────────────────────
  function onStatus(fn) {
    statusListeners.push(fn);
    fn(status); // deliver the current snapshot immediately to late subscribers
  }

  function setStatus(data) {
    status = data;
    statusListeners.forEach(fn => fn(status));
    renderConnection();
    renderHomeBtn();
    renderStatusPill();
    renderBreakpointBanner();
    renderFaultBanner();
    renderSafetyBanner();
  }

  function getStatus() {
    return status;
  }

  // Shared label/icon for a run-status value -- the one place both the
  // compact pill (below) and run.js's detailed card derive their text from,
  // instead of each keeping its own capitalize expression / icon map.
  const STATUS_LABELS = { idle: 'Idle', running: 'Running', done: 'Done', error: 'Error' };
  // Names of index.html's sprite symbols (#i-<name>), drawn with icon().
  const STATUS_ICONS = { idle: 'idle', running: 'running', done: 'check', error: 'x' };

  function describeStatus(s) {
    return {
      label: STATUS_LABELS[s] || 'Unknown',
      icon: STATUS_ICONS[s] || 'idle',
    };
  }

  // An inline SVG icon from index.html's sprite (issue #293): drawn, so it
  // never depends on the CB1's installed fonts (#279). Decorative: the
  // control's text or title names it.
  function icon(name) {
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(NS, 'use');
    use.setAttribute('href', `#i-${name}`);
    svg.appendChild(use);
    return svg;
  }

  // Shared "is a run currently active" predicate -- the boolean counterpart
  // to describeStatus above, replacing raw `=== 'running'` comparisons
  // scattered across run.js/tips.js (issue #83).
  function isRunActive(s) {
    return s === 'running';
  }

  // Whether Klipper can take commands. No state at all (tapd without a
  // Moonraker connection) isn't a fault. While it's false the kiosk greys
  // out Home, Load/Run, Move, Calibrate and Commands (issue #272).
  // Only an explicit 'ready' counts: no state yet means tapd hasn't heard
  // from Klipper, which fails closed like 'unknown' (issue #303).
  function isKlippyReady(s) {
    return s.klippy_state === 'ready';
  }

  // A page lock banner's text, '' for no lock: the run lock wins over
  // Klipper not being ready (Calibrate, Commands).
  function lockReason(runLocked, s) {
    if (runLocked) return 'Locked while a protocol is running.';
    return isKlippyReady(s) ? '' : 'Locked until Klipper is ready.';
  }

  // x, y and z all homed and no config change since (move.js's banner too).
  function isHomed(s) {
    const axes = (s.toolhead || {}).homed_axes;
    return !s.homing_invalidated && !!axes && ['x', 'y', 'z'].every(a => axes.includes(a));
  }

  // ── WebSocket connection ────────────────────────────────────────────────
  // Pure: given the socket lifecycle event, the connection indicator's
  // label and whether it counts as "live" -- the one thing onopen/onclose
  // (below) agree on, instead of each writing the DOM its own way.
  function wsState(eventType) {
    return eventType === 'open'
      ? { label: 'live', live: true }
      : { label: 'reconnecting', live: false };
  }

  function renderConnIndicator(eventType) {
    const state = wsState(eventType);
    document.getElementById('connDot').classList.toggle('live', state.live);
    document.getElementById('connLabel').textContent = state.label;
  }

  function connectWS() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws/status`);

    ws.onopen = () => renderConnIndicator('open');

    ws.onmessage = e => {
      kioskUp = true;
      setStatus(JSON.parse(e.data));
    };

    ws.onclose = () => {
      kioskUp = false;
      renderConnection();
      renderConnIndicator('close');
      setTimeout(connectWS, 2000);
    };
  }

  // ── lost connection (issue #273) ────────────────────────────────────────
  // Either link down: this socket ("kiosk service") or the kiosk backend's
  // own link to tapd ("control daemon", `tapd_connected`). html.disconnected
  // greys the page as "Last known" and is the hook CSS and other modules
  // key on (STOP, #267). Controls go inert at once; the banner waits about
  // 2 s so a quick reconnect doesn't flash it. On reconnect the current tab
  // re-fetches (its onShow); the run status arrives on the socket anyway.
  const BANNER_DELAY_MS = 2000;
  const LONG_OUTAGE_MS = 60000;
  const LOCKED = 'main > .page:not(#page-more) > *, #homeBtn, #pipettePill, #pipetteSwitcher, .breakpoint-actions, .fault-banner';
  let kioskUp = true;
  let connTimers = [];

  function lostLink() {
    if (!kioskUp) return 'kiosk service';
    if (status.tapd_connected === false) return 'control daemon';
    return null;
  }

  function isDisconnected() {
    return document.documentElement.classList.contains('disconnected');
  }

  function renderConnection() {
    const link = lostLink();
    const down = link !== null;
    const wasDown = isDisconnected();
    document.documentElement.classList.toggle('disconnected', down);
    // Inert, not disabled: it also stops div tap targets (the tips grid),
    // and doesn't fight each page's own `disabled` logic.
    document.querySelectorAll(LOCKED).forEach((el) => { el.inert = down; });
    document.getElementById('connLostLink').textContent = link || '';
    renderHomeBtn();
    if (down === wasDown) return;
    const banner = document.getElementById('connLostBanner');
    connTimers.forEach(clearTimeout);
    banner.classList.remove('active', 'long');
    if (down) {
      connTimers = [
        setTimeout(() => banner.classList.add('active'), BANNER_DELAY_MS),
        setTimeout(() => banner.classList.add('long'), LONG_OUTAGE_MS),
      ];
    } else if (pages[activePage] && pages[activePage].onShow) {
      pages[activePage].onShow();
    }
  }

  // ── compact global status pill ──────────────────────────────────────────
  // Outside a run it also shows a failed immediate job (e.g. a Home that
  // Klipper cancelled), with Klipper's message (issue #187).
  // Klipper not ready (shut down, restarting, disconnected) wins over both:
  // nothing else it reports holds until it is (issue #258). A state not
  // yet reported (`unknown`, or missing) isn't ready either (issue #303).
  function renderStatusPill() {
    const pill  = document.getElementById('statusPill');
    const label = document.getElementById('statusPillLabel');
    const klippy = status.klippy_state;
    if (klippy !== 'ready') {
      pill.className = 'pill status-pill error';
      label.textContent = klippy && klippy !== 'unknown'
        ? `Klipper ${klippy}`
        : 'Waiting for Klipper';
      pill.title = status.klippy_message || '';
      return;
    }
    const s = status.status || 'idle';
    const job = status.last_job;
    const failed = !isRunActive(s) && job && job.state !== 'completed';
    pill.className = `pill status-pill ${failed ? 'error' : s}`;
    label.textContent = failed
      ? (job.message || `Job ${job.state}`)
      : describeStatus(s).label;
    pill.title = failed ? `${job.filename} ${job.state}: ${job.message}` : '';
  }

  // ── global paused-run banner ────────────────────────────────────────────
  // Klipper has the print paused (a `break` line, or an empty tipbox); the
  // message is the reason. Beeps once per new pause so an operator across
  // the room notices (Scott's c5e549e).
  let lastPause = null;

  function renderBreakpointBanner() {
    const banner = document.getElementById('breakpointBanner');
    const paused = status.status === 'running' && !!status.paused;
    banner.classList.toggle('active', paused);
    if (!paused) {
      lastPause = null;
      return;
    }
    document.getElementById('breakpointMsg').textContent = status.message || '';
    if (status.message !== lastPause) {
      lastPause = status.message;
      beep();
    }
  }

  // ── Klipper fault banner (issue #272) ───────────────────────────────────
  // While Klipper isn't ready: why, and the one thing the operator can do.
  // While it's ready but x/y/z aren't homed (or homing was invalidated) and
  // no run is active, "Home required". Derived from the pushed status alone,
  // so it survives a reload and shows on a fresh unhomed boot too.
  function faultView(s) {
    const state = s.klippy_state;
    const reason = s.klippy_message || '';
    if (state === 'shutdown') return { title: 'Klipper shutdown', msg: reason, action: 'restart' };
    if (state === 'error') {
      return {
        title: 'Klipper error',
        msg: [reason, 'Needs the Klipper config fixed: call a technician'].filter(Boolean).join('\n'),
      };
    }
    if (!isKlippyReady(s)) return { title: `Klipper ${state || 'unknown'}`, msg: 'Waiting for Klipper…' };
    if (state === 'ready' && !isHomed(s) && !isRunActive(s.status)) {
      return { title: 'Home required', msg: 'Home all axes before continuing.', action: 'home' };
    }
    return null;
  }

  function renderFaultBanner() {
    const view = faultView(status);
    document.getElementById('faultBanner').classList.toggle('active', !!view);
    if (!view) return;
    document.getElementById('faultTitle').textContent = view.title;
    document.getElementById('faultMsg').textContent = view.msg;
    document.getElementById('faultRestartBtn').hidden = view.action !== 'restart';
    // Stays hidden while its "Home all axes?" confirm is showing.
    const homeBtn = document.getElementById('faultHomeBtn');
    const asking = homeBtn.nextElementSibling?.classList.contains('confirm-group');
    homeBtn.hidden = view.action !== 'home' || !!asking;
  }

  // ── safety-off header pill (issue #309) ────────────────────────────────
  // The tapd safeties `config.set_safety` can turn off, by name.
  // descent_check (Klipper's I2) and plate_raise (I1/I4's tip height, #388)
  // are Klipper's; their state is what Klipper reports.
  const SAFETY_LABELS = {
    descent_check: 'Descent interlock (I2)', drawer_check: 'Drawer-stop check', z_max: 'Z travel limit (z_max)',
    xy_travel_height: 'XY travel height', plate_raise: 'Tip raise before plate moves',
  };

  function renderSafetyBanner() {
    const off = status.safeties_off || [];
    const pill = document.getElementById('safetyPill');
    pill.hidden = off.length === 0;
    pill.title = `Off: ${off.map((n) => SAFETY_LABELS[n] || n).join(', ')}. ` +
      'Runs are refused until it is back on.';
    document.getElementById('safetyPillLabel').textContent =
      off.length > 1 ? `${off.length} safeties off` : 'Safety off';
  }

  // One tap, no confirm (issue #267). Results go to the notice line.
  async function post(path, sentMessage) {
    try {
      const res = await fetch(path, { method: 'POST' });
      const data = await res.json();
      if (!res.ok) notice(data.detail || `HTTP ${res.status}`, { error: true });
      else if (data.ok === false) notice(data.message, { error: true });
      else notice(sentMessage || data.message);
    } catch (e) {
      notice(e.message, { error: true });
    }
  }

  function beep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      [0, 0.25, 0.5].forEach((offset) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.frequency.value = 880;
        const t = ctx.currentTime + offset;
        gain.gain.setValueAtTime(0.4, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.18);
        osc.start(t);
        osc.stop(t + 0.18);
      });
    } catch (e) {
      // No audio on this device: the banner alone has to do.
    }
  }

  // A refusal goes to the notice line (issue #271).
  async function runControl(path, sent) {
    const buttons = ['pauseResumeBtn', 'pauseCancelBtn'].map((id) => document.getElementById(id));
    buttons.forEach((b) => { b.disabled = true; });
    notice('');
    try {
      const res = await fetch(path, { method: 'POST' });
      if (res.ok) notice(sent);
      else notice((await res.json()).detail || `HTTP ${res.status}`, { error: true });
    } catch (e) {
      notice(e.message, { error: true });
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
    }
  }

  // ── notice line (issue #270) ─────────────────────────────────────────────
  // The result of the last header or banner action, on every tab. A refusal
  // stays in red until the next action or a tap; a success clears after
  // 6 s. Empty text clears it. `action` ({label, onClick}) adds one button
  // after the text, e.g. Settings' "Saved: Undo" (issue #287); it goes with
  // the text.
  let noticeTimer = null;

  function notice(text, { error = false, action = null } = {}) {
    const el = document.getElementById('noticeLine');
    clearTimeout(noticeTimer);
    el.textContent = text;
    el.classList.toggle('error', error);
    if (action) {
      const btn = document.createElement('button');
      btn.className = 'btn btn-secondary notice-action';
      btn.textContent = action.label;
      btn.addEventListener('click', (e) => { e.stopPropagation(); notice(''); action.onClick(); });
      el.append(' ', btn);
    }
    if (text && !error) noticeTimer = setTimeout(() => notice(''), 6000);
  }

  // ── in-page two-step confirm (issue #271) ────────────────────────────────
  // The first tap swaps `button` for "<question> [yes] [no]"; [yes] runs
  // `onYes`. Reverts after 5 s with no tap. Replaces the native confirm().
  // `question` may be a function, read on each tap (the build switch names
  // the branch selected at that moment).
  function confirmTap(button, { question, yes, no, onYes }) {
    button.addEventListener('click', () => {
      const group = document.createElement('span');
      group.className = 'confirm-group';
      const text = document.createElement('span');
      text.className = 'confirm-question';
      text.textContent = typeof question === 'function' ? question() : question;
      const yesBtn = document.createElement('button');
      yesBtn.className = 'btn btn-warn confirm-yes';
      yesBtn.textContent = yes;
      const noBtn = document.createElement('button');
      noBtn.className = 'btn btn-secondary confirm-no';
      noBtn.textContent = no;
      group.append(text, yesBtn, noBtn);

      const revert = () => {
        clearTimeout(timer);
        group.remove();
        button.hidden = false;
      };
      const timer = setTimeout(revert, 5000);
      yesBtn.addEventListener('click', () => { revert(); onYes(); });
      noBtn.addEventListener('click', revert);
      button.hidden = true;
      button.after(group);
    });
  }

  // ── home button (global: relevant regardless of active tab) ────────────
  // Homing would replace a running or paused protocol (issue #263); tapd
  // refuses it too.
  let homing = false;

  function renderHomeBtn() {
    const off = homing || isRunActive(status.status) || !isKlippyReady(status) || isDisconnected();
    document.getElementById('homeBtn').disabled = off;
    document.getElementById('faultHomeBtn').disabled = off;
  }

  async function home() {
    homing = true;
    renderHomeBtn();
    notice('Homing…');
    try {
      const res = await fetch('/home', { method: 'POST' });
      const data = await res.json();
      if (!res.ok) notice(data.detail || 'Homing failed', { error: true });
      else notice(data.message || 'Homing dispatched');
    } catch (e) {
      notice(e.message, { error: true });
    } finally {
      homing = false;
      renderHomeBtn();
    }
  }

  // ── tab switcher: a small data-driven registry, not hardcoded branches,
  // so a future page (Move/Deck/Verify) is an addition here, not a rewrite
  // of the switcher itself (issue #25). Page modules opt into lifecycle
  // hooks by calling registerPage; a page with no hooks (e.g. Run, which
  // only ever needs the shared status stream) just never registers one. ──
  const pages = {}; // id -> { onShow, onHide }
  let activePage = null;
  // Expert pages, reached from the More tab, which stays highlighted on
  // them (issue #284).
  const MORE_PAGES = ['settings', 'calibrate', 'commands'];

  function registerPage(id, hooks) {
    pages[id] = hooks || {};
  }

  function switchTo(id) {
    if (id === activePage) return;
    const tab = MORE_PAGES.includes(id) ? 'more' : id;
    document.querySelectorAll('.tab-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.page === tab);
    });
    document.querySelectorAll('.page').forEach(page => {
      page.classList.toggle('active', page.id === `page-${id}`);
    });
    const prev = activePage;
    activePage = id;
    if (prev && pages[prev] && pages[prev].onHide) pages[prev].onHide();
    if (pages[id] && pages[id].onShow) pages[id].onShow();
  }

  function initTabBar() {
    document.getElementById('safetyPill').addEventListener('click', () => switchTo('settings'));
    document.querySelectorAll('.tab-btn, .more-item').forEach(btn => {
      btn.addEventListener('click', () => switchTo(btn.dataset.page));
    });
    // Whichever page's markup already carries `active` (always "run" -- a
    // full reload intentionally always lands on Run, never a persisted
    // tab, per issue #25) is the starting page; fire its onShow too.
    const initial = document.querySelector('.tab-btn.active');
    activePage = initial ? initial.dataset.page : null;
    if (activePage && pages[activePage] && pages[activePage].onShow) {
      pages[activePage].onShow();
    }
  }

  // ── on-screen keyboard (issue #289): the rig's onboard keyboard docks over
  // the bottom --osk-height of the panel without resizing the page, so while
  // a text field has focus <html> gets `keyboard-open` (style.css adds that
  // much bottom space to the page) and the field is scrolled to just above
  // the keyboard. Focus is the only signal: the keyboard opens on it. ──
  const TEXT_FIELD = 'input:not([type=checkbox]):not([type=radio]):not([type=button]), textarea';

  function initKeyboardSpace() {
    const root = document.documentElement;
    document.addEventListener('focusin', e => {
      if (!e.target.matches(TEXT_FIELD)) return;
      root.classList.add('keyboard-open');
      const page = e.target.closest('.page');
      if (!page) return;
      const osk = parseFloat(getComputedStyle(root).getPropertyValue('--osk-height')) || 0;
      const over = e.target.getBoundingClientRect().bottom - (window.innerHeight - osk - 8);
      if (over > 0) page.scrollTop += over;
    });
    // Tapping a button below the field moves focus on pointerdown; dropping
    // the space then would shift the button before the click lands, so wait
    // for the tap to finish.
    let pressing = false;
    const close = () => {
      if (!document.activeElement || !document.activeElement.matches(TEXT_FIELD)) {
        root.classList.remove('keyboard-open');
      }
    };
    document.addEventListener('pointerdown', () => { pressing = true; }, true);
    document.addEventListener('pointerup', () => {
      pressing = false;
      setTimeout(close); // after the click that follows this pointerup
    }, true);
    document.addEventListener('focusout', () => {
      if (!pressing) setTimeout(close);
    });
  }

  // ── init ─────────────────────────────────────────────────────────────
  function init() {
    // Home moves every axis, so it asks first (#266); STOP never does.
    for (const id of ['homeBtn', 'faultHomeBtn']) {
      confirmTap(document.getElementById(id), {
        question: 'Home all axes?', yes: 'Yes, home', no: 'Not now', onYes: home,
      });
    }
    document.getElementById('stopBtn').addEventListener('click', () => post('/stop', 'Emergency stop sent. Restart firmware, then home.'));
    document.getElementById('faultRestartBtn').addEventListener('click', () => post('/firmware_restart'));
    // STOP is live unless the kiosk has lost tapd: #273 sets `disconnected`
    // on <html> then (style.css greys it and shows "unavailable").
    const root = document.documentElement;
    const syncStop = () => {
      document.getElementById('stopBtn').disabled = root.classList.contains('disconnected');
    };
    new MutationObserver(syncStop).observe(root, { attributes: true, attributeFilter: ['class'] });
    syncStop();
    document.getElementById('noticeLine').addEventListener('click', () => notice(''));
    // The pill clamps a long reason to two lines; a tap shows all of it (#355).
    document.getElementById('statusPill').addEventListener('click', (e) => {
      if (e.currentTarget.title) notice(e.currentTarget.title, { error: true });
    });
    document.getElementById('pauseResumeBtn').addEventListener('click', () => runControl('/run/resume', 'Resume sent'));
    confirmTap(document.getElementById('pauseCancelBtn'), {
      question: 'Cancel run?', yes: 'Yes, cancel', no: 'Keep running',
      onYes: () => runControl('/run/cancel', 'Cancel sent'),
    });
    initKeyboardSpace();
    initTabBar();
    connectWS();
  }

  document.addEventListener('DOMContentLoaded', init);

  return {
    onStatus, getStatus, registerPage, switchTo, describeStatus, icon, isRunActive, isKlippyReady,
    lockReason, notice, confirmTap, SAFETY_LABELS,
  };
})();
