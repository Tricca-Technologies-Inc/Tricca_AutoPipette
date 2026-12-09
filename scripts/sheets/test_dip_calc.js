// Run: node scripts/sheets/test_dip_calc.js
const assert = require('assert');
const m = require('./NickConfigExport.gs');
const pt = [['file_name', 'type', 'dip_func', 'well_diameter', 'well_depth', 'dip_btm'],
  ['v4.json', 'singleton', 'cylinder', 16.6, 45, '']];
const dr = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop'], ['plate1', 'in', 50, 'yes']];
const sl = [['slot', 'x', 'y', 'z', 'plate_file', 'rim_z'], ['s1', 10, 20, 5, 'v4.json', 70], ['s2', 10, 40, 5, 'v4.json', '']];
const run = rows => m.buildLocations_('t', [['name', 'slot', 'start_ul', 'dip_top', 'dip_func', 'immersion_mm']].concat(rows), dr, pt, sl);

let r = run([['A', 's1', 2000, '', '', ''], ['B', 's1', 'bottom', '', '', ''], ['G', 's1', 2000, '', '', 5]]);
assert.deepStrictEqual(r.errors, []);
const p = Object.fromEntries(JSON.parse(r.json).plates.map(x => [x.name, x]));
assert.strictEqual(p.A.dip_top, 107.8);   // 115 - 2000/216.4 + 2
assert.strictEqual(p.A.dip_btm, 114);     // 115 - 1
assert.strictEqual(p.B.dip_top, 114);     // bottom: start at the floor
assert.strictEqual(p.G.dip_top, 110.8);   // immersion override
assert.ok(!('start_ul' in p.A) && !('rim_z' in p.A));
assert.ok(run([['C', 's1', 100000, '', '', '']]).errors[0].includes('more than'));
assert.ok(run([['D', 's2', 500, '', '', '']]).errors[0].includes('rim_z'));
assert.ok(run([['E', 's1', 500, 3, '', '']]).errors[0].includes('must be blank'));
console.log('ok');

// ---- p1000 twins
{
  const drw = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop'],
    ['plate1', 'in', 50, 'yes'], ['plate1', 'col_a', 90, 'yes'], ['plate1', 'cover', 300, 'no']];
  const slt = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'],
    ['bayslot', 100, 20, 0, 'plate1', 'col_a', 'v4.json'], ['front', 60, 50, 0, '', '', '']];
  const run2 = rows => m.buildLocations_('t', [['name', 'slot', 'p1000']].concat(rows), drw, pt, slt);
  const r2 = run2([['PITC', 'bayslot', 'YES'], ['TIPS', 'front', '']]);
  assert.deepStrictEqual(r2.errors, []);
  const o = JSON.parse(r2.json);
  const names = o.plates.map(x => x.name);
  assert.deepStrictEqual(names, ['PITC', 'PITC_p1000', 'TIPS']);
  const tw = o.plates[1];
  assert.strictEqual(tw.x, 63.3);               // 100 - 36.7
  assert.strictEqual(tw.stop, 'col_a_p1000');
  assert.strictEqual(o.drawers.plate1.stops.col_a_p1000, 126.7); // 90 + 36.7
  assert.ok(o.drawers.plate1.pipetting.includes('col_a_p1000'));
  assert.ok(!('p1000' in o.plates[0]));
  // right-side drawer: twin stop moves the other way
  const drw4 = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop'], ['plate4', 'in', 100, 'yes']];
  const slt4 = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'], ['b4', 250, 20, 0, 'plate4', 'in', 'v4.json']];
  const r4 = m.buildLocations_('t', [['name', 'slot', 'p1000'], ['X', 'b4', 'YES']], drw4, pt, slt4);
  assert.deepStrictEqual(r4.errors, []);
  assert.strictEqual(JSON.parse(r4.json).drawers.plate4.stops.in_p1000, 63.3);
  assert.ok(run2([['TIPS', 'front', 'YES']]).errors[0].includes('needs a drawer'));
  assert.ok(run2([['PITC', 'bayslot', 'YES'], ['PITC_p1000', 'bayslot', '']]).errors.length > 0);
  console.log('ok twins');
}

// ---- measured large-pipette positions
{
  const drw = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop', 'p1000_position_mm'],
    ['plate1', 'in', 326, 'yes', 390], ['plate1', 'col_a', 340, 'yes', ''],
    ['plate4', 'in', 407, 'yes', 378]];
  const slt = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'],
    ['l_in', 100, 20, 0, 'plate1', 'in', 'v4.json'], ['l_col', 100, 20, 0, 'plate1', 'col_a', 'v4.json'],
    ['r_in', 250, 20, 0, 'plate4', 'in', 'v4.json']];
  const r = m.buildLocations_('t', [['name', 'slot', 'p1000'], ['A', 'l_in', 'YES'], ['B', 'l_col', 'YES'], ['C', 'r_in', 'YES']], drw, pt, slt);
  assert.deepStrictEqual(r.errors, []);
  const o = JSON.parse(r.json);
  const byName = Object.fromEntries(o.plates.map(x => [x.name, x]));
  assert.strictEqual(o.drawers.plate1.stops.in_p1000, 390);       // measured
  assert.strictEqual(o.drawers.plate1.stops.col_a_p1000, 404);    // 340 + (390 - 326)
  assert.strictEqual(o.drawers.plate4.stops.in_p1000, 378);
  assert.strictEqual(byName.A_p1000.x, 36);                       // 100 - 64 (left: +p moves hole -x)
  assert.strictEqual(byName.C_p1000.x, 221);                      // 250 + (-29) (right)
  assert.ok(!('p1000' in o.drawers.plate1));
  console.log('ok measured');
}

// ---- per-drawer p1000 x trim
{
  const drw = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop', 'p1000_position_mm', 'p1000_x_trim_mm'],
    ['plate1', 'in', 326, 'yes', 390, 1.5], ['plate1', 'col_a', 340, 'yes', '', ''],
    ['plate4', 'in', 407, 'yes', 378, -2], ['plate2', 'in', 300, 'yes', 364, '']];
  const slt = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'],
    ['l_in', 100, 20, 0, 'plate1', 'in', 'v4.json'], ['l_col', 100, 20, 0, 'plate1', 'col_a', 'v4.json'],
    ['r_in', 250, 20, 0, 'plate4', 'in', 'v4.json'], ['m_in', 100, 20, 0, 'plate2', 'in', 'v4.json']];
  const r = m.buildLocations_('t', [['name', 'slot', 'p1000'], ['A', 'l_in', 'YES'], ['B', 'l_col', 'YES'], ['C', 'r_in', 'YES'], ['D', 'm_in', 'YES']], drw, pt, slt);
  assert.deepStrictEqual(r.errors, []);
  const o = JSON.parse(r.json);
  const byName = Object.fromEntries(o.plates.map(x => [x.name, x]));
  assert.strictEqual(byName.A_p1000.x, 37.5);   // 100 - 64 + 1.5
  assert.strictEqual(byName.B_p1000.x, 37.5);   // same drawer, same trim
  assert.strictEqual(byName.C_p1000.x, 219);    // 250 - 29 - 2
  assert.strictEqual(byName.D_p1000.x, 36);     // no trim given: 100 - 64
  assert.ok(!JSON.stringify(o.drawers).includes('trim'));
  // two different trims for one drawer is an error
  const bad = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop', 'p1000_position_mm', 'p1000_x_trim_mm'],
    ['plate1', 'in', 326, 'yes', 390, 1.5], ['plate1', 'col_a', 340, 'yes', '', 2]];
  const rb = m.buildLocations_('t', [['name', 'slot', 'p1000'], ['A', 'l_in', 'YES']], bad, pt, slt);
  assert.ok(rb.errors.some(e => /trim/.test(e)), rb.errors.join('|'));
  // a non-number trim is an error
  const bad2 = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop', 'p1000_position_mm', 'p1000_x_trim_mm'],
    ['plate1', 'in', 326, 'yes', 390, 'abc']];
  const rb2 = m.buildLocations_('t', [['name', 'slot', 'p1000'], ['A', 'l_in', 'YES']], bad2, pt, slt);
  assert.ok(rb2.errors.some(e => /trim/.test(e)), rb2.errors.join('|'));
  console.log('ok trim');
}

// ---- editable nozzle spacing (settings tab)
{
  const drw = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop'],
    ['plate1', 'col_a', 90, 'yes'], ['plate4', 'in', 100, 'yes']];
  const slt = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'],
    ['l', 100, 20, 0, 'plate1', 'col_a', 'v4.json'], ['r', 250, 20, 0, 'plate4', 'in', 'v4.json']];
  const rows = [['name', 'slot', 'p1000'], ['A', 'l', 'YES'], ['C', 'r', 'YES']];
  const st = v => [['setting', 'value', 'notes'], ['nozzle_spacing_mm', v, 'x']];
  const go = (settings, drawers) => m.buildLocations_('t', rows, drawers || drw, pt, slt, settings);

  // the value on the settings tab replaces the built-in 36.7
  let r = go(st(40));
  assert.deepStrictEqual(r.errors, []);
  let o = JSON.parse(r.json);
  const by = Object.fromEntries(o.plates.map(x => [x.name, x]));
  assert.strictEqual(by.A_p1000.x, 60);                         // left: 100 - 40
  assert.strictEqual(o.drawers.plate1.stops.col_a_p1000, 130);  // 90 + 40
  assert.strictEqual(by.C_p1000.x, 210);                        // right: also 250 - 40 (hole shifts the same way)
  assert.strictEqual(o.drawers.plate4.stops.in_p1000, 60);      // 100 - 40
  // typed as text still works; a blank value, a missing row or no tab keep 36.7
  assert.strictEqual(JSON.parse(go(st('40')).json).plates[1].x, 60);
  for (const s of [st(''), [['setting', 'value']], [], undefined, null]) {
    assert.strictEqual(JSON.parse(go(s).json).plates[1].x, 63.3, JSON.stringify(s));
  }
  // measured large-pipette positions still win over the spacing
  const meas = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop', 'p1000_position_mm'],
    ['plate1', 'col_a', 90, 'yes', 150], ['plate4', 'in', 100, 'yes', '']];
  r = go(st(99), meas);
  o = JSON.parse(r.json);
  assert.strictEqual(o.drawers.plate1.stops.col_a_p1000, 150);
  assert.strictEqual(o.plates[1].x, 40);                        // 100 - (150 - 90)
  // bad values are errors that name the setting
  for (const bad of ['abc', 0, -5]) {
    const e = go(st(bad)).errors;
    assert.ok(e.some(x => /nozzle_spacing_mm/.test(x) && /settings/.test(x)), `${bad}: ${e.join('|')}`);
  }
  // reading the tab directly
  assert.strictEqual(m.parseSettingsValues_(st(38.5)).nozzleSpacing, 38.5);
  assert.strictEqual(m.parseSettingsValues_(undefined).nozzleSpacing, 36.7);
  assert.deepStrictEqual(m.parseSettingsValues_(undefined).errors, []);
  assert.ok(m.parseSettingsValues_([['name', 'val'], ['nozzle_spacing_mm', 40]]).errors.length > 0); // wrong headers
  const typo = m.parseSettingsValues_([['setting', 'value'], ['nozle_spacing_mm', 40]]);
  assert.strictEqual(typo.nozzleSpacing, 36.7);
  assert.ok(typo.warnings.some(w => /nozle_spacing_mm/.test(w)));
  console.log('ok nozzle spacing');
}

// ---- p1000 y / z offsets (settings tab)
{
  const drw = [['drawer', 'stop_name', 'position_mm', 'is_pipetting_stop'], ['plate1', 'col_a', 90, 'yes']];
  const slt = [['slot', 'x', 'y', 'z', 'drawer', 'stop', 'plate_file'], ['l', 100, 20, 0, 'plate1', 'col_a', 'v4.json']];
  const rows = [['name', 'slot', 'p1000', 'dip_top', 'dip_btm'], ['A', 'l', 'YES', 10, 14]];
  const st = (...kv) => [['setting', 'value', 'notes']].concat(kv.map(([k, v]) => [k, v, '']));
  const go = s => m.buildLocations_('t', rows, drw, pt, slt, s);
  const get = (s, n) => JSON.parse(go(s).json).plates.find(p => p.name === n);

  // default: twins are untouched in y and z
  let a = get(undefined, 'A_p1000');
  assert.strictEqual(a.y, 20); assert.strictEqual(a.dip_top, 10); assert.strictEqual(a.dip_btm, 14);
  // offsets move the twin only (y; dip depths for z), never the small-pipette entry
  const s = st(['p1000_y_offset_mm', 1.5], ['p1000_z_offset_mm', -2]);
  assert.deepStrictEqual(go(s).errors, []);
  a = get(s, 'A_p1000');
  assert.strictEqual(a.y, 21.5); assert.strictEqual(a.dip_top, 8); assert.strictEqual(a.dip_btm, 12);
  const small = get(s, 'A');
  assert.strictEqual(small.y, 20); assert.strictEqual(small.dip_top, 10);
  // zero, blank and negative y are fine; text that isn't a number is an error
  assert.strictEqual(get(st(['p1000_y_offset_mm', 0]), 'A_p1000').y, 20);
  assert.strictEqual(get(st(['p1000_y_offset_mm', '']), 'A_p1000').y, 20);
  assert.strictEqual(get(st(['p1000_y_offset_mm', -0.4]), 'A_p1000').y, 19.6);
  for (const k of ['p1000_y_offset_mm', 'p1000_z_offset_mm']) {
    assert.ok(go(st([k, 'abc'])).errors.some(e => e.includes(k)), k);
  }
  // spacing and offsets are independent
  assert.strictEqual(get(st(['nozzle_spacing_mm', 40], ['p1000_y_offset_mm', 1]), 'A_p1000').x, 60);
  const p = m.parseSettingsValues_(s);
  assert.strictEqual(p.offsetY, 1.5); assert.strictEqual(p.offsetZ, -2);
  assert.strictEqual(m.parseSettingsValues_(undefined).offsetY, 0);
  console.log('ok p1000 y/z offsets');
}
