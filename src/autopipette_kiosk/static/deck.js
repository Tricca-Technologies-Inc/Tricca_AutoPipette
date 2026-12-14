// Deck page (issue #87): a read-only map of the configured deck, for
// verifying the physical setup (plate/tipbox/waste-container positions, tip
// occupancy) against config before a run. A rig whose system file sets
// `deck_grid` gets a grid of its physical slots, each listing the locations
// in it (Scott's 5" redesign); any other rig gets the spatial map. Every
// location is a labelled button; tapping one opens its details in the panel
// on the right, where a tipbox also shows its tips and "Edit tips" (#286).
//
// Three data sources, all already exposed elsewhere -- no new deck logic
// lives in daemon/service.py, matching the Client parity rule:
//   - GET /locations (new, issue #87): a thin proxy over config.list_locations,
//     the same data cli/report_tables.py's build_locations_table renders as
//     an ASCII table for `tap`'s `ls locs`. This is a second, spatial
//     renderer of that data, not a second implementation.
//   - GET /tips (issue #17, already used by tips.js): TipBoxManager.describe's
//     per-box payload, reused here as a second, smaller, non-interactive
//     renderer (no tap-to-toggle -- the Tips page owns editing).
//   - GET /plates (issue #215, shared with move.js): each plate's live
//     position and nearest stop (worked out by tapd), for a drawer-linked
//     location (#152). Refetched whenever /ws/status's plate_axes changes.
(() => {
  // The physical deck is roughly centered inside a 40cm x 40cm square, with
  // the machine's coordinate origin (0,0) at the square's top-right corner
  // (operator-provided sketch, issue #87). X increases and Y increases
  // moving away from that corner -- so a location's real mm coordinates
  // map onto the square as straight-line distance from the top-right,
  // increasing X moving left and increasing Y moving down. Confirmed
  // against the shared repo's own config/locations/examples_deck.json
  // (real x values 20-150, all of which must land inside 0-100%); a
  // previous X-decreases-away guess, extrapolated from core/plates.py's
  // PlateArray._gen_wells (which describes wells *within* one plate's own
  // local frame, not a plate's placement relative to the deck origin),
  // put every one of those real positions off the square's right edge.
  const SQUARE_MM = 400;

  // ── coordinate transform (pure) ─────────────────────────────────────────
  function toPercent(xMm, yMm) {
    return {
      leftPct: 100 - (xMm / SQUARE_MM) * 100,
      topPct: (yMm / SQUARE_MM) * 100,
    };
  }

  // GET /plates rows by plate name; a drawer is named after its plate.
  let platesByName = {};
  let shown = false;
  let lastAxes = '';

  // ── data loading ─────────────────────────────────────────────────────────
  async function loadDeck() {
    shown = true;
    const [locationsResult, tipsByName] = await Promise.all([
      loadLocations(),
      loadTipsByName(),
      loadPlates(),
    ]);

    const placed = locationsResult.locations.filter(loc => loc.x != null && loc.y != null);
    // A load failure and an empty deck (the daemon reports that as ok=false,
    // "No locations defined.") both get a plain message and no map.
    const empty = document.getElementById('deckEmpty');
    const message = !locationsResult.ok ? locationsResult.message
      : placed.length ? '' : 'No locations defined.';
    empty.textContent = message;
    empty.hidden = !message;
    document.getElementById('deckMain').hidden = !!message;
    if (message) return;

    const grid = locationsResult.grid;
    document.getElementById('deckGrid').hidden = !grid;
    document.getElementById('deckSquare').hidden = !!grid;
    const container = document.getElementById(grid ? 'deckGrid' : 'deckTiles');
    container.replaceChildren();
    showPlaceholder();
    if (grid) renderGrid(container, grid, placed, tipsByName);
    else placed.forEach(loc => container.appendChild(renderTile(loc, tipsByName[loc.name])));
  }

  async function loadLocations() {
    try {
      const res = await fetch('/locations');
      const result = await res.json();
      if (!res.ok || !result.ok) {
        return {
          ok: false,
          message: result.message || result.detail || 'Failed to load locations',
          locations: [],
        };
      }
      return {
        ok: true,
        locations: result.data.locations || [],
        grid: result.data.deck_grid || null,
      };
    } catch (e) {
      return { ok: false, message: 'Failed to load locations', locations: [] };
    }
  }

  async function loadTipsByName() {
    const byName = {};
    try {
      const res = await fetch('/tips');
      const result = await res.json();
      if (result.ok) {
        (result.data.boxes || []).forEach(box => { byName[box.name] = box; });
      }
    } catch (e) {
      // leave byName empty -- tipbox tiles just render without their grid
    }
    return byName;
  }

  async function loadPlates() {
    try {
      const res = await fetch('/plates');
      const result = await res.json();
      const rows = (res.ok && result.ok && result.data.plates) || [];
      platesByName = Object.fromEntries(rows.map(p => [p.name, p]));
    } catch (e) {
      platesByName = {};
    }
  }

  // A drawer-linked location's drawer (#152): its plate row (undefined if
  // tapd reports none), whether its position is known (plate homed), and
  // whether the drawer sits at the location's stop.
  function drawerState(loc) {
    if (!loc.drawer) return null;
    const plate = platesByName[loc.drawer];
    const known = !!plate && plate.homed && typeof plate.position === 'number';
    return { plate, known, atStop: known && plate.stop === loc.stop };
  }

  // Written, not colour alone: "Not at stop", or "Position unknown" for an
  // unhomed plate, on the tile (#152).
  function renderFlag(button, loc) {
    button.querySelector('.deck-tile-flag')?.remove();
    const state = drawerState(loc);
    if (!state || !state.plate || state.atStop) return;
    const flag = document.createElement('span');
    flag.className = 'deck-tile-flag';
    flag.textContent = state.known ? 'Not at stop' : 'Position unknown';
    button.appendChild(flag);
  }

  // A plate moved or (un)homed: refresh the marks and any open details.
  async function refreshDrawers() {
    await loadPlates();
    document.querySelectorAll('.deck-tile, .deck-slot-content').forEach(button => {
      const loc = button.deckLocation;
      if (!loc || !loc.drawer) return;
      renderFlag(button, loc);
      if (button.classList.contains('selected')) selectTile(loc, button.deckTipbox);
    });
  }

  App.onStatus(data => {
    const axes = JSON.stringify(data.plate_axes || {});
    if (axes === lastAxes) return;
    lastAxes = axes;
    if (shown) refreshDrawers();
  });

  // ── slot grid (deck_grid) ────────────────────────────────────────────────
  // n edges make n + 1 bands; a location is in the band its origin lies in.
  const band = (edges, mm) => edges.filter(edge => mm >= edge).length;

  // Drawn the way the map is: X0 is the right edge, Y0 the back (top), so
  // the highest-X column is leftmost and the lowest-Y row is on top.
  function renderGrid(container, grid, locations, tipsByName) {
    const cols = grid.x_edges.length + 1;
    const rows = grid.y_edges.length + 1;
    container.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
    container.style.gridTemplateRows = `repeat(${rows}, 1fr)`;
    const slots = new Map();
    locations.forEach(loc => {
      const key = `${band(grid.y_edges, loc.y)},${cols - 1 - band(grid.x_edges, loc.x)}`;
      if (!slots.has(key)) slots.set(key, []);
      slots.get(key).push(loc);
    });
    for (let row = 0; row < rows; row++) {
      for (let col = 0; col < cols; col++) {
        container.appendChild(renderSlot(row, col, slots.get(`${row},${col}`) || [], tipsByName));
      }
    }
  }

  function renderSlot(row, col, locs, tipsByName) {
    const slot = document.createElement('div');
    slot.className = 'deck-slot';
    slot.dataset.slot = `${row},${col}`;
    const label = document.createElement('div');
    label.className = 'deck-slot-label';
    label.textContent = `Row ${row + 1} · Col ${col + 1}`;
    slot.appendChild(label);
    if (!locs.length) {
      const empty = document.createElement('div');
      empty.className = 'deck-slot-empty';
      empty.textContent = '—';
      slot.appendChild(empty);
      return slot;
    }
    locs.forEach(loc => {
      slot.appendChild(locationButton('deck-slot-content', loc, tipsByName[loc.name]));
    });
    return slot;
  }

  // ── tile rendering ───────────────────────────────────────────────────────
  // A labelled button (#286): the name, and for a tipbox its tips left.
  function locationButton(className, loc, tipbox) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className;
    button.classList.toggle('is-tipbox', loc.type === 'TipBox');
    button.dataset.name = loc.name;
    button.setAttribute('aria-pressed', 'false');
    const name = document.createElement('span');
    name.className = 'deck-tile-name';
    name.textContent = loc.name;
    button.appendChild(name);
    if (loc.type === 'TipBox' && tipbox) {
      const sub = document.createElement('span');
      sub.className = 'deck-tile-sub';
      sub.textContent = tipsLeft(tipbox);
      button.appendChild(sub);
    }
    renderFlag(button, loc);
    button.deckLocation = loc;
    button.deckTipbox = tipbox;
    button.addEventListener('click', () => selectTile(loc, tipbox));
    return button;
  }

  const tipsLeft = box => (box.enabled === false
    ? 'disabled' : `${box.remaining} of ${box.capacity} tips`);

  // Placed at its origin in percent; style.css clamps the tile inside the
  // square, so one near an edge stays whole. ponytail: tiles closer than a
  // tile's width overlap; a rig with a crowded deck should set deck_grid.
  function renderTile(loc, tipbox) {
    const { leftPct, topPct } = toPercent(loc.x, loc.y);
    const tile = locationButton('deck-tile', loc, tipbox);
    tile.style.setProperty('--left', `${leftPct}%`);
    tile.style.setProperty('--top', `${topPct}%`);
    return tile;
  }

  // Read-only tip grid for the details panel, in the Tips page's terms
  // (#290): available a filled dot, used a "u" (amber), empty an outline.
  function renderMiniGrid(box) {
    const grid = document.createElement('div');
    grid.className = 'deck-mini-grid';
    grid.style.gridTemplateColumns = `repeat(${box.num_col}, minmax(12px, 28px))`;
    const counts = { present: 0, used: 0, empty: 0 };
    const eligible = new Set(box.eligible || []);
    for (let index = 0; index < box.num_row * box.num_col; index++) {
      const cell = document.createElement('span');
      cell.className = 'deck-mini-cell';
      if (!eligible.has(index)) {
        cell.classList.add('masked');
      } else {
        const used = box.slots && box.slots[index] === 'used';
        const state = box.present[index] ? 'present' : used ? 'used' : 'empty';
        cell.classList.add(state);
        if (used) cell.textContent = 'u';
        counts[state] += 1;
      }
      grid.appendChild(cell);
    }
    grid.setAttribute('role', 'img');
    grid.setAttribute('aria-label',
      `${counts.present} available, ${counts.used} used, ${counts.empty} empty`);
    return grid;
  }

  function showPlaceholder() {
    const info = document.getElementById('deckInfo');
    info.innerHTML = '<div class="deck-info-placeholder">Tap a location to see its details.</div>';
  }

  // ── tap interaction: details in the side panel ───────────────────────────
  function selectTile(loc, tipbox) {
    document.querySelectorAll('.deck-tile, .deck-slot-content').forEach(t => {
      const on = t.dataset.name === loc.name;
      t.classList.toggle('selected', on);
      t.setAttribute('aria-pressed', String(on));
    });

    // textContent throughout: names and details come from config files.
    const info = document.getElementById('deckInfo');
    const line = (cls, text) => {
      const el = document.createElement('div');
      el.className = cls;
      el.textContent = text;
      return el;
    };
    const row = (key, value) => {
      const el = document.createElement('div');
      el.className = 'deck-info-row';
      const k = document.createElement('span');
      k.textContent = key;
      const v = document.createElement('span');
      v.textContent = String(value);
      el.append(k, v);
      return el;
    };
    info.replaceChildren(
      line('deck-info-name', loc.name),
      row('Type', loc.type), row('X', loc.x), row('Y', loc.y), row('Z', loc.z),
    );
    if (loc.details) info.appendChild(line('deck-info-details', loc.details));

    // Read-only (#152): pipetting moves the drawer to the stop itself (#324).
    const drawer = drawerState(loc);
    if (drawer) {
      const plate = drawer.plate;
      const mm = plate && plate.stops ? plate.stops[loc.stop] : undefined;
      info.append(
        row('Drawer', loc.drawer),
        row('Stop', mm == null ? loc.stop : `${loc.stop} (${mm} mm)`),
        row('Now', drawer.known
          ? `${+plate.position.toFixed(2)} mm (${plate.stop || 'no stop'})`
          : 'unknown'),
      );
      if (plate && !drawer.known) {
        info.appendChild(line('deck-drawer-note',
          'Position unknown: home the plates before pipetting here.'));
      } else if (plate && !drawer.atStop) {
        info.appendChild(line('deck-drawer-note',
          'Not at its stop: pipetting here moves it there first.'));
      }
    }

    if (loc.type === 'TipBox') {
      // Edit tips sits under the name, so it is on screen without scrolling.
      const edit = document.createElement('button');
      edit.type = 'button';
      edit.className = 'btn btn-secondary';
      edit.textContent = 'Edit tips';
      edit.addEventListener('click', () => App.switchTo('tips'));
      info.firstChild.after(edit);
      if (tipbox) info.append(row('Tips', tipsLeft(tipbox)), renderMiniGrid(tipbox));
    }
  }

  App.registerPage('deck', { onShow: loadDeck, onHide: () => { shown = false; } });
})();
