// Move page (issue #86): D-pad jog, absolute-coordinate move, and
// named-location move -- three thin adapters over the daemon's
// movement.move/move_loc/move_rel RPCs (via /move, /move_loc, /move_rel),
// a plate drawer jog column beside Z (issue #215: /plate_move with --rel,
// /plates_out, /plates; hidden with no plates configured),
// plus the live position/homed banner relayed over the shared /ws/status
// stream app.js already owns (App.onStatus), and an Outputs view of
// Klipper's named output pins and fans (issue #348: /outputs, /trigger)
// with a plate Shake card under them (issue #379: /plate_shake).
//
// All three sections act immediately on tap -- no confirmation dialogs
// (jog/goto aren't destructive; a stray tap is correctable with another
// tap, see CLAUDE.md/issue #86).
(() => {
  let stepSize = 1;
  let running = false;
  // {name -> {type, x, y, z, details}}, loaded once per onShow -- the
  // dropdown doesn't need to react to the deck changing live.
  let locationsByName = {};
  // From GET /plates: [{name, letter, homed, position, stop, ...}].
  let plates = [];
  let selectedPlate = null;
  // From GET /outputs: [{name, kind, value}] (issue #348). Declared up here:
  // App.onStatus below may call back before the Outputs code runs.
  let outputs = [];
  let dragging = null; // the fan whose slider is under a finger
  // From GET /plates' data.plunger (issue #372), null without a P axis;
  // and the last /ws/status push's plate_axes, null while it's unknown.
  let plunger = null;
  let liveAxes = null;
  let plungerHomed = false; // as the Plunger card last showed it (#377)
  // From GET /plates' data.shake (issue #379): {available, limit_velocity,
  // limit_accel}, null while unknown.
  let shake = null;
  // Remembered across reloads; guarded, since storage can be unavailable.
  const PLATE_KEY = 'move.plate';
  function rememberedPlate() {
    try { return localStorage.getItem(PLATE_KEY); } catch (e) { return null; }
  }

  // ── homed-axes check: mirrors daemon/moonraker_state.py's
  // REQUIRED_HOMED_AXES (x/y/z all reported homed) -- client-side only for
  // display; the daemon's own require_homed decorator is still the real
  // gate, this banner is just so an operator sees it before tapping Go and
  // getting a 409 back. ──────────────────────────────────────────────────
  function isHomed(homedAxes) {
    return !!homedAxes && ['x', 'y', 'z'].every(axis => homedAxes.includes(axis));
  }

  // A config change (pipette/gantry/system swap) also makes tapd refuse
  // moves until a full home, though Klipper still reports xyz homed.
  // The jog buttons look disabled too (issue #282), so nobody taps one
  // and only then learns the move is refused.
  function renderNotHomedBanner(homedAxes, homingInvalidated) {
    const notHomed = homingInvalidated || !isHomed(homedAxes);
    document.getElementById('moveNotHomedBanner').classList.toggle('active', notHomed);
    document.querySelectorAll('#movePanelJog .dpad-btn, #movePanelJog .plate-jog-btn, #platesOutBtn')
      .forEach(btn => { btn.disabled = notHomed; });
  }

  // ── sub-views (issue #282): Jog, Go to, Location ──────────────────────
  function showView(view) {
    document.getElementById('moveColumns').dataset.view = view;
    document.querySelectorAll('.move-view-btn').forEach(btn =>
      btn.classList.toggle('active', btn.dataset.view === view));
  }

  document.getElementById('moveViews').addEventListener('click', e => {
    const btn = e.target.closest('.move-view-btn');
    if (btn) showView(btn.dataset.view);
  });
  renderNotHomedBanner('', false);

  // ── live position: shown beside each field and as its grey placeholder;
  // a push never writes into a field, so it can't swap the target Go sends
  // (issue #268). ──────────────────────────────────────────────────────────
  function renderLivePosition(position) {
    const axes = [
      ['moveXInput', 'moveXLive'],
      ['moveYInput', 'moveYLive'],
      ['moveZInput', 'moveZLive'],
    ];
    axes.forEach(([inputId, liveId], i) => {
      const value = position ? position[i] : null;
      const text = value === null || value === undefined ? '--' : value.toFixed(3);
      document.getElementById(liveId).textContent = text;
      document.getElementById(inputId).placeholder = text;
    });
  }

  // ── run-active lock: inert (no tap, no keyboard), drawn like disabled
  // controls rather than faded, so it stays readable (#278) ─────────────
  function applyRunningState() {
    document.querySelectorAll('.move-panel').forEach(panel => {
      panel.classList.toggle('locked', running);
      panel.inert = running;
    });
  }

  App.onStatus(data => {
    // Klipper not ready greys the page out too (issue #272).
    running = data.status === 'running' || !App.isKlippyReady(data);
    applyRunningState();
    const toolhead = data.toolhead || {};
    renderNotHomedBanner(toolhead.homed_axes, !!data.homing_invalidated);
    renderLivePosition(toolhead.position);
    renderPlateLive(data.plate_axes);
    // Klipper not ready or tapd unreachable: the plunger is unknown (#372).
    liveAxes = App.isKlippyReady(data) && data.tapd_connected !== false
      ? data.plate_axes || null : null;
    renderPlunger();
    renderOutputValues(data.outputs || {});
  });

  // ── shared POST-and-report helper (mirrors app.js's home()) ───────────
  async function postMove(url, body, feedbackEl) {
    feedbackEl.classList.remove('error');
    feedbackEl.textContent = 'Moving…';
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      // /trigger answers a refusal as ok=false, not an HTTP error.
      const ok = res.ok && data.ok !== false;
      if (!ok) {
        feedbackEl.classList.add('error');
        feedbackEl.textContent = data.detail || data.message || 'Move failed';
      } else {
        feedbackEl.textContent = data.message || 'Done';
      }
      return ok;
    } catch (e) {
      feedbackEl.classList.add('error');
      feedbackEl.textContent = e.message;
    } finally {
      setTimeout(() => { feedbackEl.textContent = ''; }, 6000);
    }
  }

  // ── step-size selector ─────────────────────────────────────────────────
  document.getElementById('stepSelector').addEventListener('click', e => {
    const btn = e.target.closest('.step-btn');
    if (!btn) return;
    document.querySelectorAll('.step-btn').forEach(b => b.classList.toggle('active', b === btn));
    stepSize = parseFloat(btn.dataset.step);
    document.getElementById('dpadStepLabel').textContent = `${btn.dataset.step} mm`;
  });

  // ── D-pad (move_rel) ────────────────────────────────────────────────────
  document.querySelector('.dpad').addEventListener('click', e => {
    const btn = e.target.closest('.dpad-btn');
    if (!btn || running) return;
    const axis = btn.dataset.axis;
    const offset = parseFloat(btn.dataset.dir) * stepSize;
    // jog: the gantry's slower jog speeds, not the protocol speeds.
    const body = { x: 0, y: 0, z: 0, jog: true };
    body[axis] = offset;
    postMove('/move_rel', body, document.getElementById('moveJogFeedback'));
  });

  // ── plate drawer jog (issue #215) ──────────────────────────────────────
  // 0 is "out", the load spot. The arrows point the way the drawer moves on
  // the Deck map, from its `opens` (issue #308): a drawer that opens left
  // goes out (toward 0, a negative offset) with the left arrow. With no
  // `opens` the arrows act as if it opens left, and a hint says so.
  function selected() {
    return plates.find(p => p.name === selectedPlate);
  }

  // Out is toward 0, the load spot; in is into the machine. Written on the
  // button, not in a tooltip a touch panel never shows (#290).
  function renderPlateArrows() {
    const plate = selected();
    const opensLeft = !plate || plate.opens !== 'right';
    const left = document.querySelector('.plate-left');
    const right = document.querySelector('.plate-right');
    left.dataset.dir = opensLeft ? '-1' : '1';
    right.dataset.dir = opensLeft ? '1' : '-1';
    left.querySelector('.plate-jog-label').textContent = opensLeft ? 'Out' : 'In';
    right.querySelector('.plate-jog-label').textContent = opensLeft ? 'In' : 'Out';
    document.getElementById('plateDirHint').hidden = !plate || !!plate.opens;
  }

  function renderPlateReadout(position, homed) {
    const plate = selected();
    document.getElementById('platePosLive').textContent =
      typeof position === 'number' ? position.toFixed(2) : '--';
    document.getElementById('plateHomedLive').textContent =
      homed === undefined ? '' : (homed ? 'Homed' : 'Not homed');
    document.getElementById('plateStopLive').textContent = (plate && plate.stop) || '';
  }

  // Live position/homed from the /ws/status push (gcode_move/_PLATE_STATE).
  function renderPlateLive(axes) {
    if (axes) renderPlatePlaceholders(axes);
    const plate = selected();
    if (!plate || !axes) return;
    const position = (axes.positions || {})[plate.letter];
    const homed = (axes.homed || {})[plate.name];
    if (position === undefined && homed === undefined) return;
    renderPlateReadout(
      position === undefined ? plate.position : position,
      homed === undefined ? plate.homed : homed);
  }

  function renderPlateSelector() {
    const selector = document.getElementById('plateSelector');
    selector.replaceChildren(...plates.map(p => {
      const btn = document.createElement('button');
      btn.className = 'btn btn-toggle plate-sel-btn';
      btn.classList.toggle('active', p.name === selectedPlate);
      btn.dataset.plate = p.name;
      btn.textContent = p.name;
      return btn;
    }));
    const plate = selected();
    if (plate) renderPlateReadout(plate.position, plate.homed);
    renderPlateArrows();
  }

  async function loadPlates() {
    const col = document.getElementById('movePlateCol');
    try {
      const res = await fetch('/plates');
      const result = await res.json();
      const data = (res.ok && result.ok && result.data) || {};
      plates = data.plates || [];
      plunger = data.plunger || null;
      shake = data.shake || null;
    } catch (e) {
      plates = [];
      plunger = null;
      shake = null;
    }
    col.hidden = plates.length === 0;
    renderPlunger();
    renderPlateFields();
    renderStopOptions();
    if (!plates.some(p => p.name === selectedPlate)) {
      const saved = rememberedPlate();
      selectedPlate = plates.some(p => p.name === saved) ? saved
        : (plates.length ? plates[0].name : null);
    }
    renderPlateSelector();
    renderShake();
  }

  document.getElementById('plateSelector').addEventListener('click', e => {
    const btn = e.target.closest('.plate-sel-btn');
    if (!btn) return;
    selectedPlate = btn.dataset.plate;
    try { localStorage.setItem(PLATE_KEY, selectedPlate); } catch (err) { /* no storage */ }
    renderPlateSelector();
  });

  document.querySelectorAll('.plate-jog-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (running || !selectedPlate) return;
      const offset = parseFloat(btn.dataset.dir) * stepSize;
      // No speed: the daemon uses the gantry's plate_jog_speed.
      const body = { plate: selectedPlate, target: String(offset), rel: true };
      await postMove('/plate_move', body, document.getElementById('moveJogFeedback'));
      loadPlates();
    });
  });

  document.getElementById('platesOutBtn').addEventListener('click', async () => {
    if (running) return;
    await postMove('/plates_out', {}, document.getElementById('moveJogFeedback'));
    loadPlates();
  });

  // ── plunger card (issue #372): stage 2 only, read-only. Homed and the
  // live position against Klipper's soft limits, from the push once one
  // has carried them; `--` and "Not homed" whenever that isn't known.
  // Names the loaded pipette, as the header pill does. ──────────────────
  function mm(v) { return typeof v === 'number' ? v.toFixed(2) : '--'; }

  function renderPlunger() {
    const card = document.getElementById('movePlungerCard');
    card.hidden = !plunger || plunger.stage < 2;
    if (card.hidden) return;
    const live = liveAxes || {};
    const homed = liveAxes === null ? false
      : (typeof live.plunger_homed === 'boolean' ? live.plunger_homed : plunger.homed);
    const pushed = (live.positions || {})[plunger.letter];
    const position = pushed === undefined ? plunger.position : pushed;
    plungerHomed = homed;
    renderPlungerButtons();
    document.getElementById('plungerHomed').textContent = homed ? 'Homed' : 'Not homed';
    document.getElementById('plungerPos').textContent = homed ? mm(position) : '--';
    document.getElementById('plungerLimits').textContent =
      `(${mm(plunger.position_min)} to ${mm(plunger.position_max)})`;
  }

  // ── plunger jog by volume (issue #377): up sends the typed µL as is,
  // down negates it; tapd reads positive as aspirate. So -10 with up
  // dispenses 10. Enabled while the plunger is homed and a non-zero
  // number is typed; tapd still checks the limits and refuses, never
  // clamps. No gantry move, so the gantry needn't be homed. ────────────
  const plungerVol = document.getElementById('plungerVolInput');

  function typedVolume() {
    const value = parseFloat(plungerVol.value);
    return Number.isFinite(value) && value !== 0 ? value : null;
  }

  function renderPlungerButtons() {
    const off = !plungerHomed || typedVolume() === null;
    document.querySelectorAll('.plunger-jog-btn').forEach(btn => { btn.disabled = off; });
  }

  plungerVol.addEventListener('input', renderPlungerButtons);
  document.querySelectorAll('.plunger-jog-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const volume = typedVolume();
      if (running || volume === null) return;
      const body = { volume_ul: volume * parseFloat(btn.dataset.sign) };
      await postMove('/plunger_jog', body, document.getElementById('moveJogFeedback'));
      loadPlates();
    });
  });

  function renderPipetteName(name) {
    document.getElementById('plungerPipette').textContent = name || '';
  }
  renderPipetteName(document.getElementById('pipettePillLabel').textContent);
  document.addEventListener('pipette-label', e => renderPipetteName(e.detail));

  // ── absolute move: only the typed axes move; a blank one stays (tapd
  // leaves it out of the G-code), never a silent 0 (issue #268). ──────────
  const coordInputs = { x: 'moveXInput', y: 'moveYInput', z: 'moveZInput' };
  const goBtn = document.getElementById('moveAbsGoBtn');

  // One field per plate (issue #308), rebuilt only when the plates change,
  // so a typed value survives a refetch. Live position as the placeholder,
  // like X/Y/Z; a push never writes into a field.
  function renderPlateFields() {
    const box = document.getElementById('movePlateFields');
    const names = plates.map(p => p.name).join(',');
    box.hidden = plates.length === 0;
    if (box.dataset.plates !== names) {
      box.dataset.plates = names;
      box.replaceChildren(...plates.map(p => {
        const field = document.createElement('div');
        field.className = 'coord-field';
        const label = document.createElement('label');
        label.textContent = p.name;
        const input = document.createElement('input');
        input.type = 'number';
        input.inputMode = 'decimal';
        input.step = 'any';
        input.className = 'input coord-input plate-input';
        input.dataset.plate = p.name;
        input.id = `movePlate-${p.name}`;
        label.htmlFor = input.id;
        input.addEventListener('input', renderGo);
        field.append(label, input);
        return field;
      }));
    }
    plates.forEach(p => setPlatePlaceholder(p.name, p.homed ? p.position : null));
    renderGo();
  }

  function setPlatePlaceholder(name, position) {
    const input = document.querySelector(`#movePlateFields input[data-plate="${CSS.escape(name)}"]`);
    if (input) input.placeholder = typeof position === 'number' ? position.toFixed(2) : '--';
  }

  function renderPlatePlaceholders(axes) {
    plates.forEach(p => {
      const position = (axes.positions || {})[p.letter];
      const homed = (axes.homed || {})[p.name];
      if (position === undefined && homed === undefined) return;
      const isHomed = homed === undefined ? p.homed : homed;
      setPlatePlaceholder(p.name, isHomed ? (position === undefined ? p.position : position) : null);
    });
  }

  function plateInputs() {
    return [...document.querySelectorAll('#movePlateFields input[data-plate]')];
  }

  // [{name, value}] for every plate field holding a finite number, in
  // plate order.
  function typedPlates() {
    return plateInputs()
      .map(input => ({ name: input.dataset.plate, value: parseFloat(input.value) }))
      .filter(t => Number.isFinite(t.value));
  }

  // Why Go can't run for the plates, or null: a field that isn't a number,
  // or a target outside the plate's travel (checked before anything is
  // sent; tapd checks again).
  function plateProblem() {
    for (const input of plateInputs()) {
      const name = input.dataset.plate;
      if (input.validity.badInput) return `${name} is not a number`;
      const value = parseFloat(input.value);
      if (!Number.isFinite(value)) continue;
      const plate = plates.find(p => p.name === name);
      if (!plate || typeof plate.position_max !== 'number') continue;
      const min = Math.max(0, plate.position_min || 0);
      if (value < min || value > plate.position_max) {
        return `${name} must be ${min} to ${plate.position_max}`;
      }
    }
    return null;
  }

  // {axis: mm} for every field holding a finite number.
  function typedTarget() {
    const target = {};
    Object.entries(coordInputs).forEach(([axis, id]) => {
      const value = parseFloat(document.getElementById(id).value);
      if (Number.isFinite(value)) target[axis] = value;
    });
    return target;
  }

  // A number field holding text it can't parse (e.g. "1e") reads as '',
  // which would otherwise look like "stay".
  function unreadableAxis() {
    return Object.keys(coordInputs).find(
      axis => document.getElementById(coordInputs[axis]).validity.badInput);
  }

  function renderGo() {
    const target = typedTarget();
    const axes = Object.keys(coordInputs);
    const plateTargets = typedPlates();
    const bad = unreadableAxis();
    const problem = bad ? `${bad.toUpperCase()} is not a number` : plateProblem();
    const anyAxis = axes.some(axis => axis in target);
    goBtn.disabled = !!problem || (!anyAxis && !plateTargets.length);
    const parts = anyAxis ? axes.map(axis =>
      `${axis.toUpperCase()} ${axis in target ? target[axis] : 'stay'}`) : [];
    plateTargets.forEach(t => parts.push(`${t.name} ${t.value}`));
    goBtn.textContent = problem
      ? `Go: ${problem}`
      : goBtn.disabled ? 'Go: type a target' : 'Go to ' + parts.join(' · ');
  }

  function clearCoords() {
    Object.values(coordInputs).forEach(id => { document.getElementById(id).value = ''; });
    plateInputs().forEach(input => { input.value = ''; });
    renderGo();
  }

  Object.values(coordInputs).forEach(id => {
    document.getElementById(id).addEventListener('input', renderGo);
  });
  document.getElementById('moveAbsClearBtn').addEventListener('click', clearCoords);
  renderGo();

  // Plates first, in plate order (each raises the tip to z_safe), then the
  // XYZ move, so the tip ends where it was asked; the first refusal stops
  // the rest and keeps every field (issue #308).
  goBtn.addEventListener('click', async () => {
    if (running) return;
    const feedback = document.getElementById('moveAbsFeedback');
    const plateTargets = typedPlates();
    const target = typedTarget();
    for (const t of plateTargets) {
      const ok = await postMove('/plate_move', { plate: t.name, target: String(t.value) }, feedback);
      if (!ok) {
        feedback.textContent = `${t.name}: ${feedback.textContent}`;
        loadPlates();
        return;
      }
    }
    if (plateTargets.length) loadPlates();
    // jog: the gantry's slower jog speeds, raise included (issue #368).
    if (Object.keys(target).length
        && !(await postMove('/move', { ...target, jog: true }, feedback))) return;
    clearCoords();
  });

  // ── named-location move ─────────────────────────────────────────────────
  // A failed or empty location list still keeps the drawer stops (a rig
  // may have drawers before any deck locations), and whatever was picked
  // stays picked if it's still listed.
  async function loadLocations() {
    const select = document.getElementById('moveLocSelect');
    const current = select.value;
    let placeholder = 'Select a location…';
    let locations = [];
    try {
      const res = await fetch('/locations');
      const result = await res.json();
      if (res.ok && result.ok) {
        locations = (result.data && result.data.locations) || [];
      } else {
        placeholder = result.message || result.detail || 'Failed to load locations';
      }
    } catch (e) {
      placeholder = 'Failed to load locations';
    }
    locationsByName = {};
    locations.forEach(loc => { locationsByName[loc.name] = loc; });
    select.replaceChildren(new Option(placeholder, ''),
      ...locations.map(loc => new Option(loc.name, loc.name)));
    renderStopOptions();
    if ([...select.options].some(o => o.value === current)) select.value = current;
    renderWells(locationsByName[select.value]);
    renderLocGo();
  }

  // A plate's wells are picked on a grid, the Tips page's cells, A1 by
  // default (issue #292): no typing and no zero-based row/col.
  let pickedWell = null;
  const locGoBtn = document.getElementById('moveLocGoBtn');

  // Mirrors tips.js's wellId (core/traversal.py's rc_to_well_id).
  function wellId(row, col) {
    return String.fromCharCode(65 + row) + (col + 1);
  }

  // A drawer stop in the dropdown (issue #308): value "stop:<plate>:<stop>".
  function pickedStop() {
    const value = document.getElementById('moveLocSelect').value;
    if (!value.startsWith('stop:')) return null;
    const [, plate, ...stop] = value.split(':');
    return { plate, stop: stop.join(':') };
  }

  function renderLocGo() {
    const name = document.getElementById('moveLocSelect').value;
    const stop = pickedStop();
    locGoBtn.disabled = !name;
    locGoBtn.textContent = !name ? 'Go: pick a location'
      : stop ? `Go to ${stop.plate} ${stop.stop}`
      : pickedWell ? `Go to ${name} ${pickedWell}` : `Go to ${name}`;
  }

  // One group per plate with a drawer, after the named locations; the
  // selection survives the refetch after each plate move.
  function renderStopOptions() {
    const select = document.getElementById('moveLocSelect');
    const current = select.value;
    select.querySelectorAll('optgroup.drawer-stops').forEach(g => g.remove());
    plates.forEach(p => {
      const stops = Object.entries(p.stops || {});
      if (!stops.length) return;
      const group = document.createElement('optgroup');
      group.className = 'drawer-stops';
      group.label = p.name;
      stops.forEach(([stop, mm]) =>
        group.appendChild(new Option(`${p.name} · ${stop} (${mm} mm)`, `stop:${p.name}:${stop}`)));
      select.appendChild(group);
    });
    if ([...select.options].some(o => o.value === current)) select.value = current;
    renderLocGo();
  }

  function renderWells(loc) {
    const grid = document.getElementById('moveLocWells');
    const isPlate = !!loc && Number.isInteger(loc.num_row) && Number.isInteger(loc.num_col);
    grid.hidden = !isPlate;
    pickedWell = isPlate ? 'A1' : null;
    grid.replaceChildren();
    if (!isPlate) return;
    // Same cells as the Tips page: up to the 52 px target, never wider
    // than the card (#277).
    grid.style.gridTemplateColumns = `repeat(${loc.num_col}, minmax(0, 52px))`;
    for (let row = 0; row < loc.num_row; row++) {
      for (let col = 0; col < loc.num_col; col++) {
        const cell = document.createElement('button');
        const id = wellId(row, col);
        cell.className = 'tip-cell';
        cell.dataset.well = id;
        cell.setAttribute('aria-label', id);
        cell.setAttribute('aria-pressed', String(id === pickedWell));
        cell.classList.toggle('selected', id === pickedWell);
        cell.addEventListener('click', () => {
          pickedWell = id;
          grid.querySelectorAll('.tip-cell').forEach(c => {
            c.classList.toggle('selected', c === cell);
            c.setAttribute('aria-pressed', String(c === cell));
          });
          renderLocGo();
        });
        grid.appendChild(cell);
      }
    }
  }

  document.getElementById('moveLocSelect').addEventListener('change', e => {
    renderWells(locationsByName[e.target.value]);
    renderLocGo();
  });
  renderLocGo();

  locGoBtn.addEventListener('click', async () => {
    if (running) return;
    const name = document.getElementById('moveLocSelect').value;
    if (!name) return;
    const stop = pickedStop();
    if (stop) {
      await postMove('/plate_move', { plate: stop.plate, target: stop.stop },
        document.getElementById('moveLocFeedback'));
      loadPlates();
      return;
    }
    const body = { name_loc: name, jog: true };
    if (pickedWell) body.well = pickedWell;
    postMove('/move_loc', body, document.getElementById('moveLocFeedback'));
  });

  // ── Outputs (issue #348): a toggle per output pin, a slider per fan,
  // from GET /outputs; live state from /ws/status's `outputs`, so a change
  // from tap, a protocol or Mainsail shows too. A slider sends once, on
  // release (`change`), never while dragging. ──────────────────────────────

  function renderOutputs() {
    const list = document.getElementById('outputsList');
    document.getElementById('outputsEmpty').hidden = outputs.length > 0;
    list.replaceChildren(...outputs.map(o => {
      const row = document.createElement('div');
      row.className = 'output-row';
      row.dataset.output = o.name;
      const name = document.createElement('span');
      name.className = 'output-name';
      name.textContent = o.name;
      row.appendChild(name);
      if (o.kind === 'fan_generic') {
        const range = document.createElement('input');
        range.type = 'range';
        range.min = '0';
        range.max = '100';
        range.step = '5';
        range.className = 'output-range';
        range.setAttribute('aria-label', o.name);
        const value = document.createElement('span');
        value.className = 'output-value';
        range.addEventListener('input', () => {
          dragging = o.name;
          value.textContent = `${range.value}%`;
        });
        range.addEventListener('change', () => {
          dragging = null;
          setOutput(o.name, String(Number(range.value) / 100));
        });
        row.append(range, value);
      } else {
        const btn = document.createElement('button');
        btn.className = 'btn btn-secondary btn-lg output-toggle';
        btn.addEventListener('click', () =>
          setOutput(o.name, btn.classList.contains('active') ? 'off' : 'on'));
        row.appendChild(btn);
      }
      return row;
    }));
    renderOutputValues(Object.fromEntries(outputs.map(o => [o.name, o.value])));
  }

  // Values are 0/1 for a pin, 0-1 for a fan; null/missing = not known yet.
  function renderOutputValues(values) {
    outputs.forEach(o => {
      if (!(o.name in values)) return;
      o.value = values[o.name];
      const row = document.querySelector(`.output-row[data-output="${CSS.escape(o.name)}"]`);
      if (!row) return;
      const known = typeof o.value === 'number';
      if (o.kind === 'fan_generic') {
        if (dragging === o.name) return;
        const pct = known ? Math.round(o.value * 100) : 0;
        row.querySelector('.output-range').value = String(pct);
        row.querySelector('.output-value').textContent = known ? `${pct}%` : '--';
      } else {
        const btn = row.querySelector('.output-toggle');
        btn.classList.toggle('active', known && o.value > 0);
        btn.classList.toggle('btn-success', known && o.value > 0); // on reads green
        btn.textContent = !known ? 'Unknown' : (o.value > 0 ? 'On' : 'Off');
      }
    });
  }

  async function setOutput(name, state) {
    if (running) return;
    await postMove('/trigger', { name, state }, document.getElementById('moveOutputsFeedback'));
  }

  async function loadOutputs() {
    try {
      const res = await fetch('/outputs');
      const result = await res.json();
      outputs = (res.ok && result.ok && result.data && result.data.outputs) || [];
    } catch (e) {
      outputs = [];
    }
    renderOutputs();
  }

  // ── Plate shake (issue #379): one card under the outputs, shown only when
  // Klipper has PLATE_SHAKE. It checks the same limits tapd does (range,
  // peak speed 2πfr, peak acceleration 4π²f²r) so Start says why it can't
  // run before anything is sent; tapd and the macro check again. Stop is
  // Cancel (POST /run/cancel), which cancels the shake's print. ──────────
  const SHAKE_KEY = 'move.shake';
  const shakeFields = {
    freq: 'shakeFreq', radius: 'shakeRadius', minutes: 'shakeMinutes', seconds: 'shakeSeconds',
  };
  let shakePlate = null;
  const shakeStart = document.getElementById('shakeStartBtn');

  function shakeValues() {
    const v = {};
    Object.entries(shakeFields).forEach(([key, id]) => {
      v[key] = parseFloat(document.getElementById(id).value);
    });
    return v;
  }

  // Peak speed and acceleration, the highest frequency for the radius
  // (rounded down, so it passes), and why Start can't run, or null.
  function shakeCheck(v, plate, limits) {
    const out = { problem: null, peakV: null, peakA: null, fMax: null };
    const bad = Object.keys(shakeFields).find(
      key => document.getElementById(shakeFields[key]).validity.badInput);
    if (bad) { out.problem = `${bad} is not a number`; return out; }
    const r = v.radius;
    const f = v.freq;
    if (r > 0) {
      out.fMax = Math.floor(100 * Math.min(
        limits.limit_velocity / (2 * Math.PI * r),
        Math.sqrt(limits.limit_accel / r) / (2 * Math.PI))) / 100;
    }
    if (f > 0 && r > 0) {
      out.peakV = 2 * Math.PI * f * r;
      out.peakA = (2 * Math.PI * f) ** 2 * r;
    }
    const seconds = (v.seconds || 0) + (v.minutes || 0) * 60;
    if (!plate) out.problem = 'pick a plate';
    else if (!(f > 0)) out.problem = 'type a frequency';
    else if (!(r > 0)) out.problem = 'type a radius';
    else if (!(seconds > 0)) out.problem = 'type minutes or seconds';
    else {
      const low = Math.max(0, plate.position_min || 0);
      const centre = (low + plate.position_max) / 2;
      if (centre - r < low || centre + r > plate.position_max) {
        out.problem = `radius at most ${centre - low} mm`;
      } else if (out.peakV > limits.limit_velocity || out.peakA > limits.limit_accel) {
        out.problem = `at most ${out.fMax.toFixed(2)} Hz for ${r} mm`;
      }
    }
    return out;
  }

  function renderShakeCheck() {
    const plate = plates.find(p => p.name === shakePlate);
    const c = shakeCheck(shakeValues(), plate, shake);
    const num = (x, digits) => (x === null ? '--' : x.toFixed(digits));
    document.getElementById('shakeLive').textContent =
      `Peak ${num(c.peakV, 1)} of ${shake.limit_velocity} mm/s · `
      + `${num(c.peakA, 0)} of ${shake.limit_accel} mm/s² · `
      + `max ${num(c.fMax, 2)} Hz for this radius`;
    shakeStart.disabled = !!c.problem;
    shakeStart.textContent = c.problem ? `Start: ${c.problem}` : 'Start';
  }

  function renderShake() {
    const card = document.getElementById('shakeCard');
    card.hidden = !(shake && shake.available && plates.length);
    if (card.hidden) return;
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(SHAKE_KEY)) || {}; } catch (e) { /* no storage */ }
    if (!plates.some(p => p.name === shakePlate)) {
      shakePlate = plates.some(p => p.name === saved.plate) ? saved.plate : plates[0].name;
      Object.entries(shakeFields).forEach(([key, id]) => {
        const input = document.getElementById(id);
        if (!input.value && saved[key] !== undefined) input.value = saved[key];
      });
    }
    document.getElementById('shakePlateSelector').replaceChildren(...plates.map(p => {
      const btn = document.createElement('button');
      btn.className = 'btn btn-toggle plate-sel-btn';
      btn.classList.toggle('active', p.name === shakePlate);
      btn.dataset.plate = p.name;
      btn.textContent = p.name;
      return btn;
    }));
    renderShakeCheck();
  }

  function rememberShake() {
    const saved = { plate: shakePlate };
    Object.entries(shakeFields).forEach(([key, id]) => {
      saved[key] = document.getElementById(id).value;
    });
    try { localStorage.setItem(SHAKE_KEY, JSON.stringify(saved)); } catch (e) { /* no storage */ }
  }

  document.getElementById('shakePlateSelector').addEventListener('click', e => {
    const btn = e.target.closest('.plate-sel-btn');
    if (!btn) return;
    shakePlate = btn.dataset.plate;
    rememberShake();
    renderShake();
  });
  Object.values(shakeFields).forEach(id => {
    document.getElementById(id).addEventListener('input', () => {
      rememberShake();
      renderShakeCheck();
    });
  });

  shakeStart.addEventListener('click', async () => {
    if (running) return;
    const v = shakeValues();
    const body = { plate: shakePlate, freq: v.freq, radius: v.radius };
    if (v.minutes > 0) body.minutes = v.minutes;
    if (v.seconds > 0) body.seconds = v.seconds;
    await postMove('/plate_shake', body, document.getElementById('shakeFeedback'));
  });

  document.getElementById('shakeStopBtn').addEventListener('click', async () => {
    const feedback = document.getElementById('shakeFeedback');
    try {
      const res = await fetch('/run/cancel', { method: 'POST' });
      const data = await res.json();
      feedback.classList.toggle('error', !res.ok);
      feedback.textContent = res.ok ? 'Stop sent.' : (data.detail || 'Stop failed');
    } catch (e) {
      feedback.classList.add('error');
      feedback.textContent = e.message;
    }
  });

  // The tab always opens at the top, on Jog (issue #282).
  App.registerPage('move', {
    onShow: () => {
      showView('jog');
      document.getElementById('page-move').scrollTop = 0;
      loadLocations();
      loadPlates();
      loadOutputs();
    },
  });
})();
