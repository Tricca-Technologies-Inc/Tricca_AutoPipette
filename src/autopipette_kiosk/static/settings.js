// Settings page (issue #33 slice c): a renderer over `GET /settings`
// (`config.settings`), which reports every editable field, its bounds, and
// the `config.set_value` target an edit must be written to. No config logic
// lives here: a field edit posts that target back to `/settings/set`, and
// the daemon enforces the same bounds again server-side.
//
// One collapsible section per area (issue #287): System, Pipette, Gantry,
// Liquids, and Display (static markup, layout.js); only Liquids starts
// open, and a re-render keeps whichever the operator opened. Each field is
// labelled by a plain name with its unit (`LABELS`), the config key in
// small text below.
//
// Pipette and gantry values are shown read-only, behind "Show machine
// values": they change by switching the system profile here, or the
// pipette from the header pill (pipette.js). `tap`'s `set_config` still
// edits them. Liquid fields save on change, no confirm; the notice line
// offers "Saved: Undo" for 6 s, which writes the previous value back. The
// Liquids panel loads any liquid file (an already-loaded one is re-read,
// for an edit made on disk) and unloads any loaded liquid but the active
// one. While `config_locked` is set on the shared status stream, every
// control is disabled with the reason shown. The "Home required" banner
// follows `homing_invalidated`, so it clears when a home completes.
(() => {
  const LOCK_REASON = 'Locked while a protocol is running.';
  let locked = false;

  // A field's plain name and unit, by its key's last segment. An unknown
  // key shows as itself.
  const LABELS = {
    // gantry
    speed_xy: 'XY speed (mm/min)', speed_z: 'Z speed (mm/min)', speed_max: 'Max speed (mm/min)',
    jog_speed_xy: 'XY jog speed (mm/min)', jog_speed_z: 'Z jog speed (mm/min)',
    plate_jog_speed: 'Plate jog speed (mm/min)',
    accel_xy: 'XY acceleration (mm/s²)', accel_z: 'Z acceleration (mm/s²)',
    accel_max: 'Max acceleration (mm/s²)', wait_dip_ms: 'Dip wait (ms)',
    x_min: 'X min (mm)', y_min: 'Y min (mm)', z_min: 'Z min (mm)',
    x_max: 'X max (mm)', y_max: 'Y max (mm)', z_max: 'Z max (mm)',
    travel_z: 'XY travel height (mm Z)',
    // pipette syringe and servo
    max_volume_ul: 'Max volume (µL)', min_volume_ul: 'Min volume (µL)',
    capacity_margin_ul: 'Capacity margin (µL)', max_travel_mm: 'Plunger travel (mm)',
    min_pre_air_gap_ul: 'Min pre air gap (µL)', lead_mm: 'Screw lead (mm)',
    speed_air_gap: 'Air gap speed (mm/s)', speed_home: 'Home speed (mm/s)',
    speed_home_slow: 'Slow home speed (mm/s)', home_backoff_mm: 'Home backoff (mm)',
    accel_home: 'Home acceleration (mm/s²)', accel_move: 'Move acceleration (mm/s²)',
    prewet_raise_mm: 'Prewet raise (mm)',
    angle_retract: 'Retract angle (°)', angle_eject: 'Eject angle (°)', wait_ms: 'Servo wait (ms)',
    // pipette and liquids
    speed_aspirate: 'Aspirate speed (mm/s)', speed_dispense: 'Dispense speed (mm/s)',
    wait_aspirate_ms: 'Aspirate wait (ms)', wait_dispense_ms: 'Dispense wait (ms)',
    viscosity_cP: 'Viscosity (cP)', density_g_ml: 'Density (g/mL)',
    prewet_cycles: 'Prewet cycles', prewet_vol_ul: 'Prewet volume (µL)',
    pre_air_gap_ul: 'Pre air gap (µL)', post_air_gap_ul: 'Post air gap (µL)',
  };

  // A field that needs more than its label, by its key's last segment.
  const HELP = {
    travel_z: 'Move and Go to raise the tip to this Z before moving in XY. ' +
      '0 is home; larger is lower. Choose a value that clears the tallest labware.',
  };

  function labelFor(key) {
    return LABELS[key.split('.').pop()] || key;
  }

  // Which sections are open, by id; survives a re-render.
  const openSections = { settingsLiquids: true };
  let fieldIds = 0;

  async function post(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    return res.json();
  }

  // A refused write's text: the run-lock gets the same wording as the
  // banner, anything else its own message.
  function resultMessage(result) {
    if (result.data && result.data.reason === 'run_active') return LOCK_REASON;
    // A raised daemon error (e.g. a load_liquid file gone) arrives as
    // FastAPI's {detail}.
    return result.message || result.detail || 'Failed';
  }

  function showMsg(el, text, isError) {
    el.textContent = text;
    el.classList.toggle('error', !!isError);
  }

  // ── data loading ─────────────────────────────────────────────────────
  async function loadSettings() {
    const root = document.getElementById('settingsContent');
    try {
      const res = await fetch('/settings');
      const result = await res.json();
      if (!result.ok) {
        root.innerHTML = '<div class="tips-empty"></div>';
        root.firstChild.textContent = result.message || 'Failed to load settings';
        return;
      }
      render(result.data);
    } catch (e) {
      root.innerHTML = '<div class="tips-empty">Failed to load settings</div>';
    }
  }

  function render(data) {
    const root = document.getElementById('settingsContent');
    root.innerHTML = '';
    root.appendChild(renderSystem(data));
    const pipette = section(`Pipette · ${data.pipette.name}`, 'settingsPipette');
    pipette.body.appendChild(hint('Change the pipette with the pipette button in the header.'));
    pipette.body.appendChild(renderValues('settingsPipetteValues', data.pipette.fields));
    root.appendChild(pipette);
    const gantry = section('Gantry', 'settingsGantry');
    gantry.body.appendChild(hint('Changes with the system profile.'));
    gantry.body.appendChild(renderValues('settingsGantryValues', data.gantry.fields));
    root.appendChild(gantry);
    root.appendChild(renderLiquids(data.liquids));
    applyLock();
  }

  // A collapsible <details>, open as the operator last left it.
  function collapsible(className, title, id) {
    const el = document.createElement('details');
    el.className = className;
    el.id = id;
    el.open = !!openSections[id];
    el.addEventListener('toggle', () => { openSections[id] = el.open; });
    const summary = document.createElement('summary');
    summary.className = 'settings-summary';
    summary.append(App.icon('right'), title);
    el.body = document.createElement('div');
    el.body.className = 'settings-section-body';
    el.append(summary, el.body);
    return el;
  }

  function section(title, id) {
    return collapsible('card settings-section', title, id);
  }

  function hint(text) {
    const el = document.createElement('div');
    el.className = 'hint';
    el.textContent = text;
    return el;
  }

  // The plain name, with the config key in small text below.
  function fieldLabel(field, forId) {
    const label = document.createElement(forId ? 'label' : 'div');
    label.className = 'settings-label';
    if (forId) label.htmlFor = forId;
    const name = document.createElement('span');
    name.textContent = labelFor(field.key);
    const key = document.createElement('span');
    key.className = 'settings-key';
    key.textContent = field.key;
    label.append(name, key);
    return label;
  }

  // A <select> of config files plus an action button, e.g. "Switch".
  function picker(id, files, current, label, onPick, ariaLabel) {
    const row = document.createElement('div');
    row.className = 'settings-picker';
    const select = document.createElement('select');
    select.className = 'input';
    select.id = id;
    select.setAttribute('aria-label', ariaLabel);
    files.forEach(name => {
      const opt = document.createElement('option');
      opt.value = name;
      opt.textContent = name;
      if (name === current) opt.selected = true;
      select.appendChild(opt);
    });
    const btn = document.createElement('button');
    btn.className = 'btn btn-primary';
    btn.textContent = label;
    const msg = document.createElement('div');
    msg.className = 'move-feedback';
    btn.addEventListener('click', () => onPick(select.value, msg));
    row.append(select, btn);
    const wrap = document.createElement('div');
    wrap.append(row, msg);
    return wrap;
  }

  // An action re-renders on success, since the whole payload (values,
  // targets, loaded liquids) can change.
  async function runAction(url, body, msg) {
    try {
      const result = await post(url, body);
      if (!result.ok) {
        showMsg(msg, resultMessage(result), true);
        return;
      }
      await loadSettings();
      PipettePill.refresh();
    } catch (e) {
      showMsg(msg, e.message, true);
    }
  }

  function renderSystem(data) {
    const el = section(`System · ${data.system_profile}`, 'settingsSystem');
    el.body.appendChild(picker('settingsSystemSelect', data.system_profiles, data.system_profile,
      'Switch', (filename, msg) =>
        runAction('/settings/switch_system', { filename }, msg), 'System profile'));
    el.body.appendChild(hint('Switching the profile requires a home.'));
    return el;
  }

  // Read-only machine values, behind "Show machine values".
  function renderValues(id, fields) {
    const el = collapsible('settings-machine', 'Show machine values', id);
    fields.forEach(field => {
      const row = document.createElement('div');
      row.className = 'settings-field settings-readonly';
      row.dataset.key = field.key;
      const value = document.createElement('span');
      value.className = 'settings-value';
      value.textContent = field.value === null ? '—' : field.value;
      row.append(fieldLabel(field, null), value);
      const help = HELP[field.key.split('.').pop()];
      if (help) row.appendChild(hint(help));
      el.body.appendChild(row);
    });
    return el;
  }

  function renderLiquids(liquids) {
    const el = section('Liquids', 'settingsLiquids');
    el.body.appendChild(picker('settingsLiquidSelect', liquids.files, null, 'Load',
      (filename, msg) => runAction('/settings/load_liquid', { filename }, msg),
      'Liquid file to load'));
    el.body.appendChild(hint(
      "A change saves at once. Leave a value empty to use the pipette's default."));
    const grid = document.createElement('div');
    grid.className = 'settings-liquids';
    liquids.loaded.forEach(liquid => {
      const card = document.createElement('div');
      card.className = 'settings-liquid';
      card.dataset.liquid = liquid.name;
      const head = document.createElement('div');
      head.className = 'settings-liquid-head';
      const nameEl = document.createElement('span');
      nameEl.className = 'tipbox-name';
      nameEl.textContent = liquid.name;
      head.appendChild(nameEl);
      if (liquid.active) head.insertAdjacentHTML('beforeend', '<span class="settings-active">active</span>');
      const msg = document.createElement('div');
      msg.className = 'move-feedback';
      const unload = document.createElement('button');
      unload.className = 'btn btn-secondary';
      unload.textContent = 'Unload';
      // The daemon refuses the active liquid anyway; don't offer it.
      if (liquid.active) unload.dataset.keepDisabled = '';
      unload.addEventListener('click', () =>
        runAction('/settings/unload_liquid', { name: liquid.name }, msg));
      head.appendChild(unload);
      card.append(head, msg);
      liquid.fields.forEach(f => card.appendChild(fieldRow(f)));
      grid.appendChild(card);
    });
    el.body.appendChild(grid);
    return el;
  }

  // ── one editable field ───────────────────────────────────────────────
  function fieldRow(field) {
    const row = document.createElement('div');
    row.className = 'settings-field';
    row.dataset.key = field.key;

    const input = document.createElement('input');
    input.id = `settingsField${++fieldIds}`;
    input.type = 'number';
    input.inputMode = 'decimal';
    input.step = 'any';
    input.className = 'input coord-input';
    input.value = field.value === null ? '' : field.value;
    const msg = document.createElement('div');
    msg.className = 'move-feedback';

    const line = document.createElement('div');
    line.className = 'settings-field-line';
    line.appendChild(input);

    // A bounded field (a liquid's syringe-speed override, issue #120) gets
    // the native range hint; the daemon enforces it anyway.
    if (field.min !== null) {
      input.min = field.min;
      input.max = field.max;
    }
    // The value in the file, for Undo; follows each save.
    let saved = field.value;
    input.addEventListener('change', async () => {
      const text = input.value.trim();
      // Empty means "no override": defer to the pipette's default.
      const value = text === '' ? null : Number(text);
      const before = saved;
      if (!await write(field, value, msg)) return;
      saved = value;
      App.notice(`Saved ${labelFor(field.key)}.`, {
        action: {
          label: 'Undo',
          onClick: async () => {
            if (!await write(field, before, msg)) return;
            saved = before;
            input.value = before === null ? '' : before;
            App.notice(`Undone: ${labelFor(field.key)}.`);
          },
        },
      });
    });
    row.append(fieldLabel(field, input.id), line, msg);
    return row;
  }

  async function write(field, value, msg) {
    try {
      const result = await post('/settings/set', {
        category: field.category,
        filename: field.filename,
        key_path: field.key_path,
        value,
      });
      if (!result.ok) {
        showMsg(msg, resultMessage(result), true);
        return false;
      }
      showMsg(msg, '', false);
      return true;
    } catch (e) {
      showMsg(msg, e.message, true);
      return false;
    }
  }

  // ── run-lock: disable everything, say why ────────────────────────────
  function applyLock() {
    const page = document.getElementById('page-settings');
    page.querySelectorAll('input, select, button').forEach(el => {
      el.disabled = locked || 'keepDisabled' in el.dataset;
    });
    document.getElementById('settingsLockBanner').classList.toggle('active', locked);
  }

  // ── safeties (issue #309): off asks first, on doesn't ─────────────────
  const safetyRows = {};
  for (const [name, label] of Object.entries(App.SAFETY_LABELS)) {
    const row = document.createElement('div');
    row.className = 'display-row';
    row.dataset.safety = name;
    const text = document.createElement('span');
    const off = document.createElement('button');
    off.className = 'btn btn-secondary';
    off.textContent = 'Turn off';
    const on = document.createElement('button');
    on.className = 'btn btn-primary';
    on.textContent = 'Turn on';
    App.confirmTap(off, {
      question: `Turn off ${label}?`, yes: 'Yes, turn off', no: 'Keep on',
      onYes: () => setSafety(name, false),
    });
    on.addEventListener('click', () => setSafety(name, true));
    row.append(text, off, on);
    document.getElementById('settingsSafety').append(row);
    safetyRows[name] = { label, text, off, on };
  }

  async function setSafety(name, enabled) {
    try {
      const result = await post('/settings/safety', { name, enabled });
      App.notice(result.ok ? result.message : resultMessage(result), { error: !result.ok });
    } catch (e) {
      App.notice(e.message, { error: true });
    }
  }

  // Unavailable (Klipper without the safety's variable, issues #309, #388):
  // no button, since there is nothing to switch.
  function renderSafeties(offNames, unavailable) {
    for (const [name, { label, text, off, on }] of Object.entries(safetyRows)) {
      const isOff = offNames.includes(name);
      const na = !isOff && unavailable.includes(name);
      text.textContent = `${label}: ${na ? 'unavailable' : isOff ? 'OFF' : 'on'}`;
      // Stays hidden while its "Turn off?" confirm is showing.
      off.hidden = na || isOff || !!off.nextElementSibling?.classList.contains('confirm-group');
      on.hidden = !isOff;
    }
  }

  App.onStatus(data => {
    renderSafeties(data.safeties_off || [], data.safeties_unavailable || []);
    locked = !!data.config_locked;
    applyLock();
    document.getElementById('settingsHomeBanner').classList.toggle('active', !!data.homing_invalidated);
  });

  let shown = false;
  document.addEventListener('pipette-changed', () => { if (shown) loadSettings(); });

  App.registerPage('settings', {
    onShow: () => { shown = true; loadSettings(); BuildSwitch.onSettingsShow(); },
    onHide: () => { shown = false; },
  });
})();
