/**
 * Nick Plate Config Maker: export each stage tab as a tapd locations JSON.
 *
 * Every tab except the ones in SKIP_TABS is one locations file, named after
 * the tab (nick_panelA_1A -> nick_panelA_1A.json). Each row is one plate
 * entry. Rows that name a drawer pull that drawer's stops from the "drawers"
 * tab into the file's "drawers" block, so one table of stops serves every
 * stage.
 *
 * The "plate_types" tab holds the shared plate/tube templates
 * (config/plates/*.json in the repo): one row per file. Stage rows refer to
 * them by file name in their plate_file column.
 *
 * The "rack_slots" tab holds Nick's physical positions: one row per slot
 * (a tube holder in the reagent rack, a bay's plate position, a front slot).
 * A stage row names its slot and inherits x, y, z, drawer, stop and
 * plate_file from it; any of those typed into the row overrides the slot.
 * A position that's a fixed shift from another (e.g. a tray's supernatant
 * pickup) is its own slot whose x / y are sheet formulas on the base slot;
 * the script just reads the calculated values.
 *
 * Dip depths can be computed instead of typed. A stage row with a start_ul
 * value (a volume in uL, or the word "bottom") gets dip_top and dip_btm from
 * the tube's geometry: the slot's rim_z (rim height on the rack_slots tab) plus
 * the plate type's well_depth gives the inside bottom; start_ul sets how far
 * the liquid sits above it. "bottom" sends the tip to the bottom for the first
 * draw too (for vials whose starting volume isn't known, like the manu vials).
 * Rows without start_ul keep whatever dip_top / dip_btm they have typed.
 *
 * Two pipettes, two stops. The small and large nozzles sit one nozzle spacing
 * apart along the drawer axis and the gantry can't reach every spot with both,
 * so the large (P1000) pipette uses its own drawer stops. A stage row with
 * p1000 = YES also gets a twin entry named <name>_p1000, linked to the stop
 * <stop>_p1000. The twin's x is shifted by the nozzle spacing (signed per
 * drawer side) and the twin
 * stop sits along the drawer by the measured difference between the large and
 * small pipette's "in" positions (drawers tab, p1000_position_mm column), or by
 * the nozzle spacing when none is measured. The nozzle spacing is the
 * nozzle_spacing_mm row on the optional _settings tab (columns setting | value |
 * notes); without that tab or row it is P1000_NOZZLE_SHIFT_MM (36.7).
 * The same tab can hold p1000_y_offset_mm (added to every twin's y) and
 * p1000_z_offset_mm (added to every twin's dip_top / dip_btm, except tipboxes;
 * z grows downward), both default 0. They are trims on top of tapd's
 * deck_offset y / z for the large pipette, so don't enter the same offset in both. The twin's x is the hole's gantry
 * position at the large stop, and tapd's deck_offset adds the nozzle spacing
 * on top, so the stops don't have to differ by exactly the nozzle spacing.
 * An optional p1000_x_trim_mm per drawer (drawers tab) is added to every twin
 * on that drawer, to absorb nozzle-spacing and drawer-scale error. Only the
 * stops a twin uses are added to the file's drawers block.
 *
 * Pipette files. A "pipettes" tab (row 1: setting | one column per pipette file | notes)
 * lists one setting per row as a dotted key, e.g. syringe.lead_mm or deck_offset.x. The
 * column header is the file name (nick_p100 -> nick_p100.json). Blank cells are left out so
 * the model default applies. "Export pipette files" writes whole files, so the calibration
 * curve (syringe.calibration_volumes / calibration_mm, comma-separated) lives in the sheet too.
 *
 * Install: Extensions > Apps Script, paste this file in, save, reload the
 * sheet. A "Nick Config" menu appears.
 */

const CONFIG = {
  DRAWER_SHEET: 'drawers',
  PLATE_SHEET: 'plate_types',
  SLOT_SHEET: 'rack_slots',
  // Optional tab of global settings (setting | value | notes). The underscore
  // keeps it out of the exported locations files.
  SETTINGS_SHEET: '_settings',
  // One row per pipette setting, one column per pipette file (see buildPipettes_).
  PIPETTE_SHEET: 'pipettes',
  // Subfolder of EXPORT_FOLDER for pipette files (config/pipettes/ on the machine).
  PIPETTE_FOLDER: 'pipettes',
  // What a stage row inherits from its slot when the row leaves it blank.
  SLOT_FIELDS: ['x', 'y', 'z', 'drawer', 'stop', 'plate_file', 'rim_z'],
  // Inherited fields where a different value in the row gets a warning
  // (overriding stop or plate_file is normal; moving a position usually isn't).
  SLOT_POSITION_FIELDS: ['x', 'y', 'z', 'drawer'],
  EXPORT_FOLDER: 'Nick Config Exports',
  // Subfolder of EXPORT_FOLDER for plate type files (config/plates/ in the repo).
  PLATE_FOLDER: 'plates',
  // Tabs that are never exported as a locations file.
  SKIP_TABS: ['drawers', 'plate_types', 'rack_slots', 'pipettes'],
  // Columns kept in the sheet for people but left out of the JSON.
  IGNORED_COLUMNS: ['notes'],
  // Inputs to the dip calculation: read from the sheet, never written to the JSON.
  CALC_FIELDS: ['start_ul', 'rim_z', 'immersion_mm', 'clearance_mm', 'p1000'],
  // Nozzle spacing along the drawer axis (mm), from the Nick toolhead model.
  // PLACEHOLDER: the sign and the exact value are calibrated on Nick. Tyson's
  // P1000 deck_offset x is 36.7.
  P1000_NOZZLE_SHIFT_MM: 36.7,
  P1000_SUFFIX: '_p1000',
  // Which way the twin stop moves along the drawer, per drawer: +1 on the left
  // side (drawers extend toward -x), -1 on the right (they extend toward +x), so
  // the hole shifts the same way in x for both. PLACEHOLDER: confirm on Nick.
  P1000_STOP_SIGN: { plate1: 1, plate2: 1, plate3: 1, plate4: -1, plate5: -1, plate6: -1 },
  // How far the hole moves in x per mm of drawer position: left drawers extend
  // toward -x (so +p moves the hole -x), right drawers toward +x.
  DRAWER_X_PER_MM: { plate1: -1, plate2: -1, plate3: -1, plate4: 1, plate5: 1, plate6: 1 },
  // Optional drawers-tab column: the large pipette's measured position for that
  // stop. Stops without one are the small pipette's position plus the drawer's
  // measured in -> in_p1000 difference (or the nozzle spacing if 'in' has none).
  P1000_POSITION_COL: 'p1000_position_mm',
  // Optional drawers-tab column: a per-drawer x correction (mm) added to every
  // p1000 twin on that drawer. Measure it once per drawer: touch one well with
  // the large pipette at its stop and enter how far x was off. It absorbs the
  // nozzle-spacing and drawer-scale error, which are shared by the whole drawer.
  P1000_TRIM_COL: 'p1000_x_trim_mm',
  // Tip sits this far below the liquid surface at the start of a draw.
  DEFAULT_IMMERSION_MM: 2,
  // Tip stops this far above the inside bottom of the tube.
  DEFAULT_CLEARANCE_MM: 1,
  // Everything else is written as a number.
  STRING_FIELDS: ['name', 'slot', 'type', 'plate_file', 'dip_func', 'drawer', 'stop', 'p1000'],
  INTEGER_FIELDS: ['num_row', 'num_col'],
  // dip_func values tapd accepts (lowercase; Tyson-era "FStube" is fixed up).
  DIP_FUNCS: ['simple', 'cylinder', 'fstube'],
  PLATE_TYPES: ['array', 'singleton', 'tipbox', 'waste_container'],
  // Text columns on the plate_types tab; file_name names the file, not a key.
  PLATE_STRING_FIELDS: ['name', 'description', 'type', 'dip_func'],
  // Key order in each exported entry; unlisted columns follow in sheet order.
  KEY_ORDER: [
    'name', 'plate_file', 'type', 'x', 'y', 'z',
    'num_row', 'num_col', 'spacing_row', 'spacing_col',
    'dip_top', 'dip_btm', 'dip_func', 'well_diameter',
    'drawer', 'stop',
  ],
  // Drawer tab headers.
  DRAWER_COLS: {
    drawer: 'drawer',
    stop: 'stop_name',
    mm: 'position_mm',
    pipetting: 'is_pipetting_stop',
  },
};

// ---------------------------------------------------------------- menu ----

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Nick Config')
    .addItem('Export this tab', 'exportActiveTab')
    .addItem('Export all tabs', 'exportAllTabs')
    .addItem('Export plate types', 'exportPlateTypes')
    .addItem('Export pipette files', 'exportPipettes')
    .addSeparator()
    .addItem('Check this tab (no export)', 'checkActiveTab')
    .addToUi();
}

function exportActiveTab() {
  const sheet = SpreadsheetApp.getActiveSheet();
  if (isSkipped_(sheet.getName())) {
    SpreadsheetApp.getUi().alert(
      `"${sheet.getName()}" isn't a locations tab. Open a stage tab and try again.`);
    return;
  }
  const result = buildFromSheet_(sheet);
  if (result.errors.length) {
    showReport_(sheet.getName(), result, null);
    return;
  }
  const file = writeToDrive_(sheet.getName() + '.json', result.json);
  showReport_(sheet.getName(), result, file);
}

function exportPlateTypes() {
  const result = buildPlateTypes_(plateTypeValues_());
  if (result.errors.length) {
    showReport_(CONFIG.PLATE_SHEET, result, null);
    return;
  }
  const lines = result.files.map(f => {
    const file = writeToDrive_(f.fileName, f.json, CONFIG.PLATE_FOLDER);
    return `<li><a href="${file.getUrl()}" target="_blank">${esc_(f.fileName)}</a></li>`;
  });
  showList_('Plate types exported',
    `${result.files.length} files in "${esc_(CONFIG.EXPORT_FOLDER)}/${esc_(CONFIG.PLATE_FOLDER)}". ` +
    `These go in config/plates/ in the repo.`, lines, result.warnings);
}

function exportPipettes() {
  const values = tabValues_(CONFIG.PIPETTE_SHEET);
  const result = buildPipettes_(values || []);
  if (result.errors.length) {
    result.json = result.files.map(f => `// ${f.fileName}\n${f.json}`).join('\n');
    showReport_(CONFIG.PIPETTE_SHEET, result, null);
    return;
  }
  const lines = result.files.map(f => {
    const file = writeToDrive_(f.fileName, f.json, CONFIG.PIPETTE_FOLDER);
    return `<li><a href="${file.getUrl()}" target="_blank">${esc_(f.fileName)}</a></li>`;
  });
  showList_('Pipette files exported',
    `${result.files.length} files in "${esc_(CONFIG.EXPORT_FOLDER)}/${esc_(CONFIG.PIPETTE_FOLDER)}". ` +
    `These go in config/pipettes/ on the machine. They replace the whole file, so the calibration ` +
    `curve rows on the pipettes tab must be filled in.`, lines, result.warnings);
}

function exportAllTabs() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const lines = [];
  const plates = buildPlateTypes_(plateTypeValues_());
  if (plates.errors.length) {
    lines.push(`<li><b>${esc_(CONFIG.PLATE_SHEET)}</b>: not exported, ${plates.errors.length} ` +
      `problem(s). Use "Check this tab" on it to see them.</li>`);
  } else {
    plates.files.forEach(f => writeToDrive_(f.fileName, f.json, CONFIG.PLATE_FOLDER));
    lines.push(`<li>${plates.files.length} plate types exported to the ` +
      `"${esc_(CONFIG.PLATE_FOLDER)}" subfolder</li>`);
  }
  ss.getSheets().forEach(sheet => {
    const name = sheet.getName();
    if (isSkipped_(name)) return;
    const result = buildFromSheet_(sheet);
    if (result.errors.length) {
      lines.push(`<li><b>${esc_(name)}</b>: not exported, ${result.errors.length} problem(s). ` +
        `Use "Check this tab" on it to see them.</li>`);
      return;
    }
    const file = writeToDrive_(name + '.json', result.json);
    const warn = result.warnings.length ? ` (${result.warnings.length} warning(s))` : '';
    lines.push(`<li><a href="${file.getUrl()}" target="_blank">${esc_(name)}.json</a>` +
      ` exported: ${result.count} locations${esc_(warn)}</li>`);
  });
  showList_('Nick Config export',
    `Files are in the Drive folder "${esc_(CONFIG.EXPORT_FOLDER)}".`, lines, []);
}

function checkActiveTab() {
  const sheet = SpreadsheetApp.getActiveSheet();
  if (sheet.getName() === CONFIG.SLOT_SHEET) {
    const result = checkSlots_(sheet.getDataRange().getValues(), drawerValues_(), plateTypeValues_());
    showReport_(sheet.getName(), result, null);
    return;
  }
  if (sheet.getName() === CONFIG.PIPETTE_SHEET) {
    const result = buildPipettes_(sheet.getDataRange().getValues());
    result.json = result.files.map(f => `// ${f.fileName}\n${f.json}`).join('\n');
    result.count = result.files.length;
    showReport_(sheet.getName(), result, null);
    return;
  }
  if (sheet.getName() === CONFIG.PLATE_SHEET) {
    const result = buildPlateTypes_(sheet.getDataRange().getValues());
    result.json = result.files.map(f => `// ${f.fileName}\n${f.json}`).join('\n');
    showReport_(sheet.getName(), result, null);
    return;
  }
  if (sheet.getName() === CONFIG.SETTINGS_SHEET) {
    const parsed = parseSettingsValues_(sheet.getDataRange().getValues());
    showReport_(sheet.getName(), {
      errors: parsed.errors, warnings: parsed.warnings, count: 1,
      json: JSON.stringify({ nozzle_spacing_mm: parsed.nozzleSpacing,
        p1000_y_offset_mm: parsed.offsetY, p1000_z_offset_mm: parsed.offsetZ }, null, 2),
    }, null);
    return;
  }
  if (isSkipped_(sheet.getName())) {
    // On the drawers tab, check the drawer table itself.
    const parsed = parseDrawerValues_(sheet.getDataRange().getValues());
    showReport_(sheet.getName(), {
      errors: parsed.errors, warnings: [], count: Object.keys(parsed.drawers).length,
      json: JSON.stringify(parsed.drawers, null, 2),
    }, null);
    return;
  }
  showReport_(sheet.getName(), buildFromSheet_(sheet), null);
}

// --------------------------------------------------------------- build ----

function buildFromSheet_(sheet) {
  return buildLocations_(sheet.getName(), sheet.getDataRange().getValues(), drawerValues_(),
    plateTypeValues_(), slotValues_(), settingsValues_());
}

function tabValues_(name) {
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName(name);
  return sheet ? sheet.getDataRange().getValues() : null;
}
function drawerValues_() { return tabValues_(CONFIG.DRAWER_SHEET) || []; }
function plateTypeValues_() { return tabValues_(CONFIG.PLATE_SHEET); }
function slotValues_() { return tabValues_(CONFIG.SLOT_SHEET); }
function settingsValues_() { return tabValues_(CONFIG.SETTINGS_SHEET); }

/**
 * Turn one tab's values (and the drawers tab's values) into a locations file.
 * Pure: no Sheets or Drive calls, so it can be tested outside Apps Script.
 * Returns {json, count, errors, warnings}.
 */
function buildLocations_(tabName, values, drawerValues, plateTypeValues, slotValues, settingsValues) {
  const errors = [];
  const warnings = [];
  const settings = parseSettingsValues_(settingsValues);
  settings.errors.forEach(e => errors.push(`${CONFIG.SETTINGS_SHEET} tab: ` + e));
  settings.warnings.forEach(w => warnings.push(`${CONFIG.SETTINGS_SHEET} tab: ` + w));
  const nozzleSpacing = settings.nozzleSpacing;
  const round2_ = v => Math.round(v * 100) / 100;
  const drawerTable = parseDrawerValues_(drawerValues);
  drawerTable.errors.forEach(e => errors.push('drawers tab: ' + e));
  // File names on the plate_types tab, to check plate_file against (if the tab exists).
  const plateTypes = plateTypeValues ? buildPlateTypes_(plateTypeValues) : null;
  const knownPlateFiles = plateTypes ? plateTypes.names : null;
  const slotTable = slotValues ? parseSlots_(slotValues) : null;
  if (slotTable) slotTable.errors.forEach(e => errors.push(`${CONFIG.SLOT_SHEET} tab: ` + e));

  if (values.length < 2) {
    errors.push('This tab has no rows under the header.');
    return { json: '', count: 0, errors, warnings };
  }

  const headers = values[0].map(h => String(h).trim());
  const plates = [];
  const seen = {};
  const usedDrawers = [];

  for (let r = 1; r < values.length; r++) {
    const rowNum = r + 1;
    const entry = {};
    headers.forEach((h, c) => {
      if (!h || h.charAt(0) === '_' || CONFIG.IGNORED_COLUMNS.indexOf(h) !== -1) return;
      const raw = values[r][c];
      if (raw === '' || raw === null || raw === undefined) return;
      if (CONFIG.STRING_FIELDS.indexOf(h) !== -1) {
        entry[h] = String(raw).trim();
        if (h === 'dip_func') {
          entry[h] = entry[h].toLowerCase();
          if (CONFIG.DIP_FUNCS.indexOf(entry[h]) === -1) {
            errors.push(`Row ${rowNum}: dip_func "${raw}" isn't one of ${CONFIG.DIP_FUNCS.join(', ')}.`);
          }
        }
        return;
      }
      if (h === 'start_ul' && String(raw).trim().toLowerCase() === 'bottom') {
        entry[h] = 'bottom';
        return;
      }
      const num = typeof raw === 'number' ? raw : Number(String(raw).trim());
      if (!isFinite(num)) {
        errors.push(`Row ${rowNum}: ${h} must be a number, not "${raw}".`);
        return;
      }
      if (CONFIG.INTEGER_FIELDS.indexOf(h) !== -1 && (num < 1 || num !== Math.floor(num))) {
        errors.push(`Row ${rowNum}: ${h} must be a whole number of 1 or more, not ${num}.`);
        return;
      }
      entry[h] = num;
    });

    if (!entry.name) {
      if (Object.keys(entry).length) warnings.push(`Row ${rowNum} has values but no name, so it was skipped.`);
      continue;
    }
    const name = entry.name;
    const where = `Row ${rowNum} (${name})`;

    if (seen[name]) errors.push(`${where}: the name is also used on row ${seen[name]}.`);
    seen[name] = rowNum;

    // Fill blanks from the slot; anything typed in the row wins.
    if (entry.slot !== undefined) {
      const slot = slotTable ? slotTable.slots[entry.slot] : undefined;
      if (!slotTable) {
        errors.push(`${where}: uses slot "${entry.slot}" but there's no ${CONFIG.SLOT_SHEET} tab.`);
      } else if (!slot) {
        errors.push(`${where}: slot "${entry.slot}" isn't on the ${CONFIG.SLOT_SHEET} tab.`);
      } else {
        CONFIG.SLOT_FIELDS.forEach(k => {
          if (slot[k] === undefined) return;
          if (entry[k] === undefined) {
            entry[k] = slot[k];
          } else if (entry[k] !== slot[k] && CONFIG.SLOT_POSITION_FIELDS.indexOf(k) !== -1) {
            warnings.push(`${where}: ${k} ${entry[k]} overrides slot ${entry.slot}'s ${slot[k]}.`);
          }
        });
      }
      delete entry.slot;
    }

    ['x', 'y', 'z'].forEach(k => {
      if (entry[k] === undefined) errors.push(`${where}: ${k} is missing.`);
    });

    if (entry.plate_file && knownPlateFiles && knownPlateFiles.indexOf(entry.plate_file) === -1) {
      errors.push(`${where}: plate_file "${entry.plate_file}" isn't on the ${CONFIG.PLATE_SHEET} tab.`);
    }

    // Geometry the loader requires when no template supplies it.
    if (!entry.plate_file) {
      if (!entry.type) warnings.push(`${where}: no type and no plate_file, so it loads as an array.`);
      if (entry.dip_func === 'cylinder' && (entry.dip_btm === undefined || entry.well_diameter === undefined)) {
        errors.push(`${where}: dip_func cylinder needs dip_btm and well_diameter (or a plate_file).`);
      }
      if (entry.dip_func === 'fstube' && entry.dip_btm === undefined) {
        errors.push(`${where}: dip_func fstube needs dip_btm (or a plate_file).`);
      }
    }

    applyDipCalc_(entry, where, plateTypes, errors, warnings);

    // Drawer links: both or neither, and the stop must be a pipetting stop.
    const hasDrawer = entry.drawer !== undefined;
    const hasStop = entry.stop !== undefined;
    if (hasDrawer && !hasStop) {
      errors.push(`${where}: is in drawer ${entry.drawer} but has no stop. Fill in the stop column ` +
        `(for a manu rack, the column to expose, e.g. col1).`);
    } else if (hasStop && !hasDrawer) {
      errors.push(`${where}: has a stop but no drawer.`);
    } else if (hasDrawer) {
      const d = drawerTable.drawers[entry.drawer];
      if (!d) {
        errors.push(`${where}: drawer "${entry.drawer}" isn't on the drawers tab.`);
      } else if (!(entry.stop in d.stops)) {
        errors.push(`${where}: drawer ${entry.drawer} has no stop "${entry.stop}" on the drawers tab.`);
      } else if (d.pipetting.indexOf(entry.stop) === -1) {
        errors.push(`${where}: stop "${entry.stop}" of ${entry.drawer} isn't marked as a pipetting stop.`);
      }
      if (usedDrawers.indexOf(entry.drawer) === -1) usedDrawers.push(entry.drawer);
    }

    const wantsTwin = ['yes', 'y', 'true'].indexOf(String(entry.p1000 || '').toLowerCase()) !== -1;
    CONFIG.CALC_FIELDS.forEach(k => { delete entry[k]; });
    plates.push(orderKeys_(entry));

    if (wantsTwin) {
      const twinName = name + CONFIG.P1000_SUFFIX;
      if (!hasDrawer || !hasStop) {
        errors.push(`${where}: p1000 twin needs a drawer and stop (static slots don't need one).`);
      } else if (seen[twinName]) {
        errors.push(`${where}: its p1000 twin ${twinName} is also a row of its own (row ${seen[twinName]}). ` +
          `Delete that row or clear p1000.`);
      } else {
        const d = drawerTable.drawers[entry.drawer];
        const twinStop = entry.stop + CONFIG.P1000_SUFFIX;
        if (d && entry.stop in d.stops) {
          const sign = CONFIG.P1000_STOP_SIGN[entry.drawer] === undefined ? 1 : CONFIG.P1000_STOP_SIGN[entry.drawer];
          const measured = d.p1000 || {};
          let deltaP;
          if (measured[entry.stop] !== undefined) {
            deltaP = measured[entry.stop] - d.stops[entry.stop];
          } else if (measured.in !== undefined && d.stops.in !== undefined) {
            deltaP = measured.in - d.stops.in;
          } else {
            deltaP = sign * nozzleSpacing;
          }
          if (!(twinStop in d.stops)) {
            d.stops[twinStop] = measured[entry.stop] !== undefined
              ? measured[entry.stop]
              : Math.round((d.stops[entry.stop] + deltaP) * 10) / 10;
            if (d.pipetting.indexOf(twinStop) === -1) d.pipetting.push(twinStop);
          }
          const dxPerMm = CONFIG.DRAWER_X_PER_MM[entry.drawer] === undefined ? -sign : CONFIG.DRAWER_X_PER_MM[entry.drawer];
          const twin = Object.assign({}, entry);
          twin.name = twinName;
          const trim = d.trim === undefined ? 0 : d.trim;
          twin.x = Math.round((entry.x + dxPerMm * deltaP + trim) * 10) / 10;
          twin.stop = twinStop;
          // Extra trims for the large pipette, on top of tapd's deck_offset.
          if (settings.offsetY !== 0 && twin.y !== undefined) twin.y = round2_(twin.y + settings.offsetY);
          if (settings.offsetZ !== 0 && entry.type !== 'tipbox') {
            // Z grows downward, so a positive offset dips deeper. tapd doesn't shift tipbox dips either.
            ['dip_top', 'dip_btm'].forEach(k => {
              if (twin[k] !== undefined) twin[k] = round2_(twin[k] + settings.offsetZ);
            });
          }
          if (twin.x < 0) errors.push(`${where}: p1000 twin x would be ${twin.x}, below 0.`);
          seen[twinName] = rowNum;
          plates.push(orderKeys_(twin));
        }
      }
    }
  }

  // Only the drawers this tab uses, in plate1..plate6 order.
  const drawers = {};
  usedDrawers.slice().sort().forEach(name => {
    if (drawerTable.drawers[name]) {
      drawers[name] = { stops: drawerTable.drawers[name].stops, pipetting: drawerTable.drawers[name].pipetting };
    }
  });

  const out = {
    _comment: `Generated from the "${tabName}" tab of Nick Plate Config Maker on ` +
      `${new Date().toISOString().slice(0, 10)}. Edit the sheet and re-export rather than this file.`,
  };
  if (Object.keys(drawers).length) out.drawers = drawers;
  out.plates = plates;

  return { json: JSON.stringify(out, null, 2) + '\n', count: plates.length, errors, warnings };
}

/**
 * Fill in dip_top / dip_btm from the row's start_ul, in place.
 *
 * Z here is the gantry's: it grows downward, so the inside bottom of a tube is
 * the largest number and the liquid surface is bottom - level.
 *   bottom_z = rim_z + well_depth
 *   dip_btm  = bottom_z - clearance
 *   dip_top  = bottom_z - start_ul / (pi r^2) + immersion   (not past dip_btm)
 * start_ul "bottom" sets dip_top = dip_btm. No start_ul: nothing changes.
 */
function applyDipCalc_(entry, where, plateTypes, errors, warnings) {
  if (entry.start_ul === undefined) return;
  const tpl = plateTypes && entry.plate_file ? plateTypes.templates[entry.plate_file] : undefined;
  const depth = entry.well_depth !== undefined ? entry.well_depth : tpl && tpl.well_depth;
  const dia = entry.well_diameter !== undefined ? entry.well_diameter : tpl && tpl.well_diameter;
  const kind = entry.dip_func || (tpl && tpl.dip_func);
  const bad = msg => errors.push(`${where}: start_ul ${msg}`);

  if (entry.dip_top !== undefined || entry.dip_btm !== undefined) {
    return bad('is set, so dip_top and dip_btm must be blank (they\'re calculated). Clear one or the other.');
  }
  if (entry.rim_z === undefined) return bad('needs a rim_z (on the slot or in the row).');
  if (depth === undefined) return bad('needs a well_depth on the plate type.');
  const immersion = entry.immersion_mm !== undefined ? entry.immersion_mm : CONFIG.DEFAULT_IMMERSION_MM;
  const clearance = entry.clearance_mm !== undefined ? entry.clearance_mm : CONFIG.DEFAULT_CLEARANCE_MM;
  if (clearance >= depth) return bad(`clearance ${clearance} mm isn't less than the well depth ${depth} mm.`);

  const bottomZ = entry.rim_z + depth;
  const dipBtm = bottomZ - clearance;
  let dipTop;
  if (entry.start_ul === 'bottom') {
    dipTop = dipBtm;
  } else {
    if (entry.start_ul < 0) return bad('can\'t be negative.');
    if (dia === undefined || dia <= 0) return bad('needs a well_diameter (the tube\'s inside diameter) on the plate type.');
    if (kind === 'fstube') {
      warnings.push(`${where}: start_ul assumes a straight-sided tube but this is fstube (conical bottom). ` +
        `Treat the result as approximate, or type dip_top / dip_btm.`);
    }
    const level = entry.start_ul / (Math.PI * dia * dia / 4); // 1 uL = 1 mm^3
    if (level > depth) {
      return bad(`${entry.start_ul} uL fills ${level.toFixed(1)} mm, more than the ${depth} mm well depth.`);
    }
    dipTop = Math.min(bottomZ - level + immersion, dipBtm);
    if (!entry.dip_func) entry.dip_func = 'cylinder'; // so the tip follows the level down
    if (entry.dip_func === 'simple') {
      warnings.push(`${where}: dip_func is simple, so the tip won't follow the liquid down as it's used.`);
    }
  }
  entry.dip_top = Math.round(dipTop * 10) / 10;
  entry.dip_btm = Math.round(dipBtm * 10) / 10;
  if (entry.start_ul === 'bottom' && !entry.dip_func) entry.dip_func = 'simple';
}

/**
 * Turn the plate_types tab into one template file per row.
 * Pure, like buildLocations_. Returns {files: [{fileName, json}], names, errors, warnings}.
 */
function buildPlateTypes_(values) {
  const files = [];
  const names = [];
  const templates = {};
  const errors = [];
  const warnings = [];
  if (!values || values.length < 2) {
    errors.push(`The ${CONFIG.PLATE_SHEET} tab is missing or empty.`);
    return { files, names, templates, errors, warnings };
  }
  const headers = values[0].map(h => String(h).trim());
  const fileCol = headers.indexOf('file_name');
  if (fileCol === -1) {
    errors.push(`The ${CONFIG.PLATE_SHEET} tab needs a file_name column.`);
    return { files, names, templates, errors, warnings };
  }

  for (let r = 1; r < values.length; r++) {
    const rowNum = r + 1;
    let fileName = cell_(values[r], fileCol);
    const tpl = {};
    headers.forEach((h, c) => {
      if (!h || c === fileCol || h.charAt(0) === '_' || CONFIG.IGNORED_COLUMNS.indexOf(h) !== -1) return;
      if (CONFIG.CALC_FIELDS.indexOf(h) !== -1) return;
      const raw = values[r][c];
      if (raw === '' || raw === null || raw === undefined) return;
      if (CONFIG.PLATE_STRING_FIELDS.indexOf(h) !== -1) {
        tpl[h] = String(raw).trim();
        if (h === 'dip_func') tpl[h] = tpl[h].toLowerCase();
        return;
      }
      const num = typeof raw === 'number' ? raw : Number(String(raw).trim());
      if (!isFinite(num)) {
        errors.push(`Row ${rowNum}: ${h} must be a number, not "${raw}".`);
        return;
      }
      if (CONFIG.INTEGER_FIELDS.indexOf(h) !== -1 && (num < 1 || num !== Math.floor(num))) {
        errors.push(`Row ${rowNum}: ${h} must be a whole number of 1 or more, not ${num}.`);
        return;
      }
      tpl[h] = num;
    });

    if (!fileName) {
      if (Object.keys(tpl).length) warnings.push(`Row ${rowNum} has values but no file_name, so it was skipped.`);
      continue;
    }
    if (!/\.json$/i.test(fileName)) fileName += '.json';
    const where = `Row ${rowNum} (${fileName})`;
    if (/[\/\\\s]/.test(fileName)) errors.push(`${where}: file_name can't contain spaces or slashes.`);
    if (names.indexOf(fileName) !== -1) errors.push(`${where}: the file_name is used twice.`);
    names.push(fileName);

    const type = tpl.type || 'array';
    if (CONFIG.PLATE_TYPES.indexOf(type) === -1) {
      errors.push(`${where}: type "${type}" isn't one of ${CONFIG.PLATE_TYPES.join(', ')}.`);
    }
    if (tpl.dip_func && CONFIG.DIP_FUNCS.indexOf(tpl.dip_func) === -1) {
      errors.push(`${where}: dip_func "${tpl.dip_func}" isn't one of ${CONFIG.DIP_FUNCS.join(', ')}.`);
    }
    if (tpl.dip_func === 'cylinder' && (tpl.dip_btm === undefined || tpl.well_diameter === undefined)) {
      errors.push(`${where}: dip_func cylinder needs dip_btm and well_diameter.`);
    }
    if (tpl.dip_func === 'fstube' && tpl.dip_btm === undefined) {
      errors.push(`${where}: dip_func fstube needs dip_btm.`);
    }
    ['x', 'y', 'z', 'drawer', 'stop'].forEach(k => {
      if (k in tpl) warnings.push(`${where}: ${k} belongs on the stage tabs, not in a plate type.`);
    });

    files.push({ fileName, json: JSON.stringify(tpl, null, 2) + '\n' });
    templates[fileName] = tpl;
  }
  return { files, names, templates, errors, warnings };
}

/**
 * Read the rack_slots tab into {slotName: {x, y, z, drawer?, stop?, plate_file?}}.
 * Returns {slots, errors}.
 */
function parseSlots_(values) {
  const slots = {};
  const errors = [];
  if (!values || values.length < 2) {
    errors.push('the tab is missing or empty.');
    return { slots, errors };
  }
  const headers = values[0].map(h => String(h).trim());
  const col = name => headers.indexOf(name);
  if (col('slot') === -1) {
    errors.push('missing the "slot" column.');
    return { slots, errors };
  }
  for (let r = 1; r < values.length; r++) {
    const row = values[r];
    const name = cell_(row, col('slot'));
    if (!name) continue;
    const where = `row ${r + 1} (${name})`;
    if (slots[name]) {
      errors.push(`${where}: the slot name is used twice.`);
      continue;
    }
    const slot = {};
    ['x', 'y', 'z'].forEach(k => {
      const raw = col(k) === -1 ? '' : cell_(row, col(k));
      const num = Number(raw);
      if (raw === '' || !isFinite(num)) errors.push(`${where}: ${k} must be a number.`);
      else slot[k] = num;
    });
    ['drawer', 'stop', 'plate_file'].forEach(k => {
      const v = col(k) === -1 ? '' : cell_(row, col(k));
      if (v) slot[k] = v;
    });
    const rim = col('rim_z') === -1 ? '' : cell_(row, col('rim_z'));
    if (rim !== '') {
      if (isFinite(Number(rim))) slot.rim_z = Number(rim);
      else errors.push(`${where}: rim_z must be a number.`);
    }
    if (slot.stop && !slot.drawer) errors.push(`${where}: has a stop but no drawer.`);
    slots[name] = slot;
  }
  return { slots, errors };
}

/**
 * Check the rack_slots tab against the drawers and plate_types tabs.
 * Returns a report like buildLocations_.
 */
function checkSlots_(slotValues, drawerValues, plateTypeValues) {
  const parsed = parseSlots_(slotValues);
  const errors = parsed.errors.slice();
  const drawers = parseDrawerValues_(drawerValues).drawers;
  const plateNames = plateTypeValues ? buildPlateTypes_(plateTypeValues).names : null;
  Object.keys(parsed.slots).forEach(name => {
    const s = parsed.slots[name];
    if (s.drawer && !drawers[s.drawer]) {
      errors.push(`${name}: drawer "${s.drawer}" isn't on the ${CONFIG.DRAWER_SHEET} tab.`);
    } else if (s.drawer && s.stop && drawers[s.drawer].pipetting.indexOf(s.stop) === -1) {
      errors.push(`${name}: stop "${s.stop}" isn't a pipetting stop of ${s.drawer}.`);
    }
    if (s.plate_file && plateNames && plateNames.indexOf(s.plate_file) === -1) {
      errors.push(`${name}: plate_file "${s.plate_file}" isn't on the ${CONFIG.PLATE_SHEET} tab.`);
    }
  });
  return { errors, warnings: [], count: Object.keys(parsed.slots).length, json: '' };
}

/**
 * Read the drawers tab into {drawerName: {stops: {stop: mm}, pipetting: [..]}}.
 * Blank rows are skipped. Returns {drawers, errors}.
 */
/**
 * Read the _settings tab (setting | value | notes). Missing tab, row or blank
 * value keep the built-in defaults. Returns {nozzleSpacing, errors, warnings}.
 */
function parseSettingsValues_(values) {
  const out = { nozzleSpacing: CONFIG.P1000_NOZZLE_SHIFT_MM, offsetY: 0, offsetZ: 0, errors: [], warnings: [] };
  if (!values || values.length === 0) return out;
  const headers = values[0].map(h => String(h).trim().toLowerCase());
  const sc = headers.indexOf('setting');
  const vc = headers.indexOf('value');
  if (sc === -1 || vc === -1) {
    out.errors.push('row 1 needs the headers "setting" and "value".');
    return out;
  }
  for (let r = 1; r < values.length; r++) {
    const key = String(values[r][sc]).trim();
    if (!key) continue;
    if (['nozzle_spacing_mm', 'p1000_y_offset_mm', 'p1000_z_offset_mm'].indexOf(key) === -1) {
      out.warnings.push(`row ${r + 1}: unknown setting "${key}" (ignored).`);
      continue;
    }
    const raw = values[r][vc];
    if (raw === '' || raw === null || raw === undefined) continue;
    const n = typeof raw === 'number' ? raw : Number(String(raw).trim());
    if (!isFinite(n) || (key === 'nozzle_spacing_mm' && n <= 0)) {
      const need = key === 'nozzle_spacing_mm' ? 'a positive number' : 'a number';
      out.errors.push(`row ${r + 1}: ${key} must be ${need} (got "${raw}").`);
    } else if (key === 'nozzle_spacing_mm') {
      out.nozzleSpacing = n;
    } else if (key === 'p1000_y_offset_mm') {
      out.offsetY = n;
    } else {
      out.offsetZ = n;
    }
  }
  return out;
}

// What a pipette file may hold, in output order: [key, type]. Types: str, num, int,
// enum:<a|b> (numbers or text), nlist (numbers), slist (text), tipbox (one name or a list).
const PIPETTE_FIELDS = [
  ['name', 'str'], ['manufacturer', 'str'], ['description', 'str'], ['design_type', 'enum:vertical|horizontal'],
  ['syringe.syringe_model', 'str'], ['syringe.stepper_name', 'str'], ['syringe.motor_orientation', 'enum:1|-1'],
  ['syringe.max_volume_ul', 'num'], ['syringe.min_volume_ul', 'num'], ['syringe.capacity_margin_ul', 'num'],
  ['syringe.max_travel_mm', 'num'], ['syringe.lead_mm', 'num'],
  ['syringe.calibration_volumes', 'nlist'], ['syringe.calibration_mm', 'nlist'],
  ['syringe.speed_aspirate', 'num'], ['syringe.speed_dispense', 'num'], ['syringe.speed_home', 'num'],
  ['syringe.accel_home', 'num'], ['syringe.accel_move', 'num'],
  ['syringe.wait_aspirate_ms', 'int'], ['syringe.wait_dispense_ms', 'int'],
  ['syringe.prewet_cycles', 'int'], ['syringe.prewet_vol_ul', 'num'], ['syringe.prewet_raise_mm', 'num'],
  ['syringe.pre_air_gap_ul', 'num'], ['syringe.post_air_gap_ul', 'num'], ['syringe.min_pre_air_gap_ul', 'num'],
  ['syringe.air_gap_rise_mm', 'num'],
  ['servo.name', 'str'], ['servo.angle_retract', 'int'], ['servo.angle_eject', 'int'], ['servo.wait_ms', 'int'],
  ['tip_press_mm', 'num'], ['tip_press_feedrate', 'num'], ['tip_press_wait_ms', 'int'], ['dispense_hover_mm', 'num'],
  ['compatible_tips', 'slist'],
  ['deck_offset.x', 'num'], ['deck_offset.y', 'num'], ['deck_offset.z', 'num'],
  ['tipbox', 'tipbox'], ['location_suffix', 'str'],
];

function isBlank_(v) { return v === '' || v === null || v === undefined; }

/**
 * Turn the pipettes tab into pipette files. Row 1: "setting", then one column per
 * pipette file (the header is the file name), then an optional "notes" column. Each
 * row is a dotted key (syringe.lead_mm); a blank cell leaves that key out so the
 * model default applies. Lists are separated by commas or semicolons.
 * Pure, so it can be tested with Node. Returns {files: [{fileName, json}], errors, warnings}.
 */
function buildPipettes_(values) {
  const errors = [];
  const warnings = [];
  const files = [];
  const header = (values[0] || []).map(h => String(h).trim());
  const lower = header.map(h => h.toLowerCase());
  const sc = lower.indexOf('setting');
  const cols = [];
  header.forEach((h, c) => {
    if (c !== sc && h && lower[c] !== 'notes') cols.push(c);
  });
  if (sc === -1 || cols.length === 0) {
    errors.push('row 1 needs the headers "setting" and one column per pipette file (e.g. nick_p100).');
    return { files, errors, warnings };
  }
  const types = {};
  PIPETTE_FIELDS.forEach(f => { types[f[0]] = f[1]; });
  const rowOf = {};
  const rows = [];
  for (let r = 1; r < values.length; r++) {
    const key = cell_(values[r], sc);
    if (!key) continue;
    if (!(key in types)) {
      errors.push(`row ${r + 1}: unknown setting "${key}".`);
      continue;
    }
    if (key in rowOf) {
      errors.push(`row ${r + 1}: "${key}" is listed twice (also row ${rowOf[key]}).`);
      continue;
    }
    rowOf[key] = r + 1;
    rows.push({ key, r });
  }

  cols.forEach(c => {
    const fileStem = header[c].replace(/\.json$/i, '');
    const fileName = fileStem + '.json';
    const out = {};
    const flat = {};
    let any = false;
    rows.forEach(({ key, r }) => {
      const raw = values[r][c];
      if (isBlank_(raw) || (typeof raw === 'string' && raw.trim() === '')) return;
      any = true;
      const where = `row ${r + 1}: ${key} in ${fileStem}`;
      const type = types[key];
      const text = String(raw).trim();
      let v;
      if (type === 'str') {
        v = text;
      } else if (type === 'num' || type === 'int') {
        const n = typeof raw === 'number' ? raw : Number(text);
        if (!isFinite(n)) { errors.push(`${where} must be a number (got "${raw}").`); return; }
        if (type === 'int' && Math.floor(n) !== n) { errors.push(`${where} must be a whole number (got ${n}).`); return; }
        v = n;
      } else if (type.indexOf('enum:') === 0) {
        const opts = type.slice(5).split('|');
        if (opts.indexOf(text) === -1) { errors.push(`${where} must be ${opts.join(' or ')} (got "${raw}").`); return; }
        v = isFinite(Number(text)) ? Number(text) : text;
      } else {
        const parts = text.split(/[,;]/).map(x => x.trim()).filter(x => x !== '');
        if (type === 'nlist') {
          v = parts.map(Number);
          if (v.some(n => !isFinite(n))) { errors.push(`${where} must be a list of numbers (got "${raw}").`); return; }
        } else if (type === 'tipbox') {
          v = parts.length === 1 ? parts[0] : parts;
        } else {
          v = parts;
        }
      }
      flat[key] = v;
    });
    if (!any) return;

    const need = k => { if (flat[k] === undefined) errors.push(`${fileStem}: ${k} is required.`); };
    need('name'); need('syringe.max_travel_mm'); need('syringe.lead_mm');
    const cv = flat['syringe.calibration_volumes'];
    const cm = flat['syringe.calibration_mm'];
    if ((cv === undefined) !== (cm === undefined)) {
      errors.push(`${fileStem}: the calibration curve needs both calibration_volumes and calibration_mm.`);
    } else if (cv !== undefined && (cv.length !== cm.length || cv.length < 2)) {
      errors.push(`${fileStem}: calibration_volumes (${cv.length} values) and calibration_mm (${cm.length}) ` +
        `must have the same number of values, at least 2.`);
    }
    if (cv === undefined && cm === undefined) {
      warnings.push(`${fileStem}: no calibration curve. The exported file replaces the one on the machine, ` +
        `so its current curve would be lost. Fill in calibration_volumes and calibration_mm first.`);
    }
    const lead = flat['syringe.lead_mm'];
    if (lead !== undefined && (lead < 1 || lead > 8)) {
      warnings.push(`${fileStem}: lead_mm ${lead} is outside 1 to 8 mm, the range set_config accepts.`);
    }

    PIPETTE_FIELDS.forEach(([key]) => {
      if (flat[key] === undefined) return;
      const parts = key.split('.');
      if (parts.length === 1) out[key] = flat[key];
      else {
        if (!out[parts[0]]) out[parts[0]] = {};
        out[parts[0]][parts[1]] = flat[key];
      }
    });
    // Reorder so syringe and servo sit in model order even when only some keys are set.
    if (!out.syringe) out.syringe = {};
    if (!out.servo) out.servo = {};
    const ordered = {};
    ['name', 'manufacturer', 'description', 'design_type', 'syringe', 'servo', 'tip_press_mm',
      'tip_press_feedrate', 'tip_press_wait_ms', 'dispense_hover_mm', 'compatible_tips', 'deck_offset',
      'tipbox', 'location_suffix'].forEach(k => { if (out[k] !== undefined) ordered[k] = out[k]; });
    files.push({ fileName, json: JSON.stringify(ordered, null, 2) + '\n' });
  });
  if (files.length === 0 && errors.length === 0) {
    errors.push('No pipette column has any values.');
  }
  return { files, errors, warnings };
}

function parseDrawerValues_(values) {
  const drawers = {};
  const errors = [];
  if (!values || values.length < 2) {
    errors.push('the drawers tab is missing or empty.');
    return { drawers, errors };
  }
  const headers = values[0].map(h => String(h).trim());
  const col = {};
  Object.keys(CONFIG.DRAWER_COLS).forEach(k => {
    col[k] = headers.indexOf(CONFIG.DRAWER_COLS[k]);
    if (col[k] === -1) errors.push(`missing the "${CONFIG.DRAWER_COLS[k]}" column.`);
  });
  if (errors.length) return { drawers, errors };
  col.p1000 = headers.indexOf(CONFIG.P1000_POSITION_COL);
  col.trim = headers.indexOf(CONFIG.P1000_TRIM_COL);

  for (let r = 1; r < values.length; r++) {
    const row = values[r];
    const drawer = cell_(row, col.drawer);
    const stop = cell_(row, col.stop);
    if (!drawer && !stop) continue;
    const where = `row ${r + 1}`;
    if (!drawer || !stop) {
      errors.push(`${where}: needs both a drawer and a stop_name.`);
      continue;
    }
    const rawMm = row[col.mm];
    const mm = typeof rawMm === 'number' ? rawMm : Number(String(rawMm).trim());
    if (rawMm === '' || !isFinite(mm)) {
      errors.push(`${where}: position_mm for ${drawer} ${stop} must be a number.`);
      continue;
    }
    if (!drawers[drawer]) drawers[drawer] = { stops: {}, pipetting: [] };
    if (stop in drawers[drawer].stops) {
      errors.push(`${where}: ${drawer} already has a stop called "${stop}".`);
      continue;
    }
    drawers[drawer].stops[stop] = mm;
    if (col.p1000 !== -1) {
      const rawP = row[col.p1000];
      if (rawP !== '' && rawP !== null && rawP !== undefined) {
        const pm = typeof rawP === 'number' ? rawP : Number(String(rawP).trim());
        if (!isFinite(pm)) {
          errors.push(`${where}: ${CONFIG.P1000_POSITION_COL} for ${drawer} ${stop} must be a number.`);
        } else {
          if (!drawers[drawer].p1000) drawers[drawer].p1000 = {};
          drawers[drawer].p1000[stop] = pm;
        }
      }
    }
    if (col.trim !== -1) {
      const rawT = row[col.trim];
      if (rawT !== '' && rawT !== null && rawT !== undefined) {
        const tm = typeof rawT === 'number' ? rawT : Number(String(rawT).trim());
        if (!isFinite(tm)) {
          errors.push(`${where}: ${CONFIG.P1000_TRIM_COL} for ${drawer} must be a number.`);
        } else if (drawers[drawer].trim !== undefined && drawers[drawer].trim !== tm) {
          errors.push(`${where}: ${CONFIG.P1000_TRIM_COL} for ${drawer} is ${tm} but an earlier row says ` +
            `${drawers[drawer].trim}. A drawer has one trim; leave the other rows blank.`);
        } else {
          drawers[drawer].trim = tm;
        }
      }
    }
    const flag = cell_(row, col.pipetting).toLowerCase();
    if (flag === 'yes' || flag === 'y' || flag === 'true') drawers[drawer].pipetting.push(stop);
  }
  return { drawers, errors };
}

// ------------------------------------------------------------- helpers ----

/** A cell as trimmed text, treating missing cells as blank. */
function cell_(row, c) {
  const v = row[c];
  return v === undefined || v === null ? '' : String(v).trim();
}

function orderKeys_(entry) {
  const ordered = {};
  CONFIG.KEY_ORDER.forEach(k => { if (entry[k] !== undefined) ordered[k] = entry[k]; });
  Object.keys(entry).forEach(k => { if (!(k in ordered)) ordered[k] = entry[k]; });
  return ordered;
}

function isSkipped_(name) {
  return CONFIG.SKIP_TABS.indexOf(name) !== -1 || name.charAt(0) === '_';
}

function writeToDrive_(fileName, content, subfolder) {
  const folders = DriveApp.getFoldersByName(CONFIG.EXPORT_FOLDER);
  let folder = folders.hasNext() ? folders.next() : DriveApp.createFolder(CONFIG.EXPORT_FOLDER);
  if (subfolder) {
    const subs = folder.getFoldersByName(subfolder);
    folder = subs.hasNext() ? subs.next() : folder.createFolder(subfolder);
  }
  const existing = folder.getFilesByName(fileName);
  if (existing.hasNext()) {
    const file = existing.next();
    file.setContent(content);
    return file;
  }
  return folder.createFile(fileName, content, 'application/json');
}

function showList_(title, intro, lines, warnings) {
  let html = `<div style="font-family:Arial;font-size:14px"><p>${intro}</p><ul>${lines.join('')}</ul>`;
  if (warnings.length) {
    html += '<p><b>Warnings</b></p><ul>' + warnings.map(w => `<li>${esc_(w)}</li>`).join('') + '</ul>';
  }
  SpreadsheetApp.getUi().showModalDialog(
    HtmlService.createHtmlOutput(html + '</div>').setWidth(520).setHeight(380), title);
}

function showReport_(tabName, result, file) {
  let html = '<div style="font-family:Arial;font-size:14px">';
  if (result.errors.length) {
    html += `<p style="color:#b00020"><b>Not exported.</b> Fix these and try again:</p><ul>` +
      result.errors.map(e => `<li>${esc_(e)}</li>`).join('') + '</ul>';
  } else if (file) {
    html += `<p>Exported ${result.count} locations to ` +
      `<a href="${file.getUrl()}" target="_blank">${esc_(file.getName())}</a> ` +
      `in the Drive folder "${esc_(CONFIG.EXPORT_FOLDER)}".</p>`;
  } else {
    const n = result.count !== undefined ? result.count : result.files.length;
    html += `<p>No problems found (${n} entries).</p>`;
  }
  if (result.warnings.length) {
    html += '<p><b>Warnings</b></p><ul>' +
      result.warnings.map(w => `<li>${esc_(w)}</li>`).join('') + '</ul>';
  }
  if (result.json) {
    html += `<textarea id="j" style="width:100%;height:300px;font-family:monospace;font-size:12px">` +
      `${esc_(result.json)}</textarea>` +
      `<button onclick="var t=document.getElementById('j');t.select();document.execCommand('copy');` +
      `this.innerText='Copied'">Copy JSON</button>`;
  }
  html += '</div>';
  SpreadsheetApp.getUi().showModalDialog(
    HtmlService.createHtmlOutput(html).setWidth(640).setHeight(520), tabName);
}

function esc_(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// Lets the pure functions be tested with Node; ignored by Apps Script.
if (typeof module !== 'undefined') {
  module.exports = { buildLocations_, buildPlateTypes_, parseDrawerValues_, parseSlots_, checkSlots_, parseSettingsValues_, buildPipettes_ };
}
