<!--
  GENERATED FILE -- do not edit by hand.
  Produced by scripts/generate_protocol_reference.py from
  commands/tap_cmd_parsers.py's TAPCmdParsers. Regenerate with:

      python scripts/generate_protocol_reference.py

  tests/docs/test_protocol_reference_freshness.py fails CI if this file
  drifts from the generator's output.
-->

# Protocol command reference

Every command a `.pipette` protocol file may use, one per line, in the
order `tap`'s `run <path>`/the daemon's protocol replay dispatch them.
This is the generated syntax reference; for a task-oriented walkthrough of
writing a protocol file, see
[`protocol-authoring.md`](protocol-authoring.md).

### `init`

```
Usage: init

Initialise the pipette: set the coordinate system and speed, then home every motor. Exempt from the homed-safety interlock -- this is what performs homing.
```

### `home`

```
Usage: home [-h] motors

Home motors on the pipette.

Positional Arguments:
  motors      Motors to home: x, y, z, pipette, servo, or all (gantry,
              plunger, servo and any plates); and, where Klipper configures
              plates, plates or a plate name (plate1...) or its axis letter

Options:
  -h, --help  show this help message and exit
```

### `move`

```
Usage: move [-h] [--jog] x y z

Move to absolute XYZ coordinates. At least one axis is required; '-' leaves an
axis where it is, so 'move 222 - -' moves only X.

Positional Arguments:
  x           X-coordinate in mm, or -
  y           Y-coordinate in mm, or -
  z           Z-coordinate in mm, or -

Options:
  -h, --help  show this help message and exit
  --jog       Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)
```

### `move_loc`

```
Usage: move_loc [-h] [--row ROW] [--col COL] [--well WELL] [--jog] name_loc

Move to a named location.

Positional Arguments:
  name_loc     Location name

Options:
  -h, --help   show this help message and exit
  --row ROW    Row index (for plate locations)
  --col COL    Column index (for plate locations)
  --well WELL  Well name, e.g. A1 (for plate locations; instead of
               --row/--col)
  --jog        Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)
```

### `move_rel`

```
Usage: move_rel [-h] [--x X] [--y Y] [--z Z] [--jog]

Move relative to the current position.

Options:
  -h, --help  show this help message and exit
  --x X       X-axis offset in mm (default: 0)
  --y Y       Y-axis offset in mm (default: 0)
  --z Z       Z-axis offset in mm (default: 0)
  --jog       Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)
```

### `plate_move`

```
Usage: plate_move [-h] [--speed SPEED] [--rel] plate target

Move a plate drawer to a named stop or a position in mm. Needs Z and the plate
homed; raises the tip to z_safe first if it is below it.

Positional Arguments:
  plate          Plate name (plate1...) or its axis letter
  target         A stop from the locations file's drawers block, or mm (0 =
                 out, the load spot)

Options:
  -h, --help     show this help message and exit
  --speed SPEED  Speed in mm/s (default: Klipper's, or plate_jog_speed with
                 --rel)
  --rel          Move by target mm from the current position (negative = in)
```

### `plate_shake`

```
Usage: plate_shake [-h] --freq FREQ --radius RADIUS [--seconds SECONDS]
                   [--minutes MINUTES]
                   plate

Mix by shaking a plate drawer in a sinusoid about the middle of its travel,
then move it back to where it was. Needs Z and the plate homed; raises the tip
to z_safe first. --seconds and --minutes add up; rounded to whole cycles.

Positional Arguments:
  plate              Plate name (plate1...) or its axis letter

Options:
  -h, --help         show this help message and exit
  --freq FREQ        Frequency in Hz
  --radius RADIUS    Amplitude either side of the middle, in mm
  --seconds SECONDS  Duration in seconds
  --minutes MINUTES  Duration in minutes
```

### `plates_out`

```
Usage: plates_out

Move every plate drawer out to 0, the load spot (Klipper's PLATES_OUT). Needs Z and every plate homed; raises the tip to z_safe first if it is below it.
```

### `aspirate`

```
Usage: aspirate [-h] [--src_row SRC_ROW] [--src_col SRC_COL]
                [--pre_air_gap PRE_AIR_GAP_UL]
                [--post_air_gap POST_AIR_GAP_UL] [--prewet PREWET_CYCLES]
                [--prewet_vol PREWET_VOL_UL] [--air_gap_rise AIR_GAP_RISE_MM]
                vol_ul source

Aspirate liquid from a source location.

Positional Arguments:
  vol_ul                Volume to aspirate in microliters
  source                Source location name

Options:
  -h, --help            show this help message and exit
  --src_row SRC_ROW     Source row index (for plate locations)
  --src_col SRC_COL     Source column index (for plate locations)
  --pre_air_gap PRE_AIR_GAP_UL
                        Air drawn before the liquid in μL (default: active
                        liquid profile)
  --post_air_gap POST_AIR_GAP_UL
                        Air drawn after the liquid in μL (default: active
                        liquid profile)
  --prewet PREWET_CYCLES
                        Prewet cycles before aspirating (default: active
                        liquid profile)
  --prewet_vol PREWET_VOL_UL
                        Volume per prewet cycle in μL (default: active liquid
                        profile)
  --air_gap_rise AIR_GAP_RISE_MM
                        Stage-2 plunger only: draw the air gaps while Z moves
                        this many mm above the well's clearance height, as one
                        G1 Z P move each (0 = stationary; default: active
                        liquid profile)
```

### `plunger_jog`

```
Usage: plunger_jog [-h] volume_ul

Move the plunger by a volume, in place (no X/Y/Z move): positive aspirates,
negative dispenses. The travel is the active pipette's curve for that volume.
Afterwards the tip's contents are unknown.

Positional Arguments:
  volume_ul   Volume in μL (positive aspirates, negative dispenses)

Options:
  -h, --help  show this help message and exit
```

### `dispense`

```
Usage: dispense [-h] [--volume VOLUME] [--dest_row DEST_ROW]
                [--dest_col DEST_COL] [--wiggle] [--splits SPLITS]
                dest

Dispense liquid to a destination location.

Positional Arguments:
  dest                 Destination location name

Options:
  -h, --help           show this help message and exit
  --volume, -v VOLUME  Volume to dispense in μL (default: all remaining
                       liquid)
  --dest_row DEST_ROW  Destination row index (for plate locations)
  --dest_col DEST_COL  Destination column index (for plate locations)
  --wiggle             Wiggle tip during dispensing to dislodge residual
                       droplets
  --splits SPLITS      Dispense to several destinations in turn:
                       'DEST:VOL[@WELL];...', e.g.
                       'plate_a:12@A1;plate_b:8@C3'. Overrides the dest
                       argument.
```

### `pipette`

```
Usage: pipette [-h] [--dispense_vol DISP_VOL_UL] [--src_row SRC_ROW]
               [--src_col SRC_COL] [--dest_row DEST_ROW] [--dest_col DEST_COL]
               [--tipbox TIPBOX_NAME] [--pre_air_gap PRE_AIR_GAP_UL]
               [--post_air_gap POST_AIR_GAP_UL] [--prewet PREWET_CYCLES]
               [--prewet_vol PREWET_VOL_UL] [--air_gap_rise AIR_GAP_RISE_MM]
               [--wiggle] [--keep_tip] [--tip_end {keep,waste,return}]
               [--splits SPLITS]
               vol_ul source dest

Transfer liquid from source to destination.

Positional Arguments:
  vol_ul                Volume to aspirate in microliters
  source                Source location name
  dest                  Destination location name

Options:
  -h, --help            show this help message and exit
  --dispense_vol, -d DISP_VOL_UL
                        Volume to dispense if different from the aspirate
                        volume
  --src_row SRC_ROW     Source row index (for plate locations)
  --src_col SRC_COL     Source column index (for plate locations)
  --dest_row DEST_ROW   Destination row index (for plate locations)
  --dest_col DEST_COL   Destination column index (for plate locations)
  --tipbox TIPBOX_NAME  Name of the tipbox to draw from (e.g. tipbox, tipbox2)
  --pre_air_gap PRE_AIR_GAP_UL
                        Air drawn before the liquid in μL (default: active
                        liquid profile)
  --post_air_gap POST_AIR_GAP_UL
                        Air drawn after the liquid in μL (default: active
                        liquid profile)
  --prewet PREWET_CYCLES
                        Prewet cycles before aspirating (default: active
                        liquid profile)
  --prewet_vol PREWET_VOL_UL
                        Volume per prewet cycle in μL (default: active liquid
                        profile)
  --air_gap_rise AIR_GAP_RISE_MM
                        Stage-2 plunger only: draw the air gaps while Z moves
                        this many mm above the well's clearance height, as one
                        G1 Z P move each (0 = stationary; default: active
                        liquid profile)
  --wiggle              Wiggle tip during dispensing to dislodge residual
                        droplets
  --keep_tip            Deprecated: same as --tip_end keep
  --tip_end {keep,waste,return}
                        Where the tip goes afterwards: keep it on, waste it
                        (default; returned to its slot if no waste container),
                        or return it to the slot it came from
  --splits SPLITS       Multi-dispense from one aspirate:
                        'DEST:VOL[@WELL];...', e.g.
                        'plate_a:12@A1;plate_b:8@C3'. Overrides the dest
                        argument.
```

### `next_tip`

```
Usage: next_tip

Pick up the next available tip from the configured tipbox(es), drawing in registration order.
```

### `eject_tip`

```
Usage: eject_tip

Eject the current tip in place -- unlike dispose_tip, this does not move to the waste container first.
```

### `dispose_tip`

```
Usage: dispose_tip

Move to the configured waste container and eject the current tip into it.
```

### `change_tip`

```
Usage: change_tip [-h] [--tip_end {waste,return}]

Put away the current tip (if any) and pick up a fresh one.

Options:
  -h, --help            show this help message and exit
  --tip_end {waste,return}
                        Where the old tip goes: waste (default; returned to
                        its slot if no waste container) or return to the slot
                        it came from
```

### `switch_liquid`

```
Usage: switch_liquid <liquid_name>

Switch the active liquid profile to an already-loaded one (see load_liquid). Affects the technique -- speeds, waits, prewet, air gaps -- used by subsequent aspirate/dispense/pipette commands.
```

### `load_liquid`

```
Usage: load_liquid <filename>

Load a new liquid profile from config/liquids/. Does not activate it -- follow with switch_liquid.
```

### `load_pipette`

```
Usage: load_pipette <filename>

Swap the active pipette for another from config/pipettes/, e.g. a dual-pipette head's P100 for its P1000. Invalidates homing: follow with home all (or init) before anything moves. If the protocol fails before uploading, or is only validated, the original pipette is put back.
```

### `set`

```
Usage: set [-h] var value

Set a configuration variable to a new value.

Positional Arguments:
  var         Variable name: SPEED_FACTOR, VELOCITY_MAX, ACCEL_MAX
  value       Numeric value to assign

Options:
  -h, --help  show this help message and exit
```

### `coor`

```
Usage: coor [-h] name x y z

Define a named coordinate location.

Positional Arguments:
  name        Name for the location
  x           X-coordinate in mm
  y           Y-coordinate in mm
  z           Z-coordinate in mm

Options:
  -h, --help  show this help message and exit
```

### `plate`

```
Usage: plate [-h] [--dip_top DIP_TOP] [--dip_btm DIP_BTM]
             [--dip_func DIP_FUNC] [--well_diameter WELL_DIAMETER]
             [--spacing_row SPACING_ROW] [--spacing_col SPACING_COL]
             name plate_type num_row num_col x y z

Define a plate at a named location.

Positional Arguments:
  name                  Name for the plate location
  plate_type            Plate type: array, singleton, tipbox, waste_container
  num_row               Number of rows
  num_col               Number of columns
  x                     X-coordinate of first well in mm
  y                     Y-coordinate of first well in mm
  z                     Z-coordinate of first well in mm

Options:
  -h, --help            show this help message and exit
  --dip_top DIP_TOP     Z distance above well to begin dipping in mm (default:
                        0.0)
  --dip_btm DIP_BTM     Z distance for full-depth dip in mm (enables linear
                        strategy)
  --dip_func DIP_FUNC   Dipping strategy: simple, linear (default: simple)
  --well_diameter WELL_DIAMETER
                        Well diameter in mm (required for some dipping
                        strategies)
  --spacing_row SPACING_ROW
                        Row-to-row spacing in mm (default: 9.0)
  --spacing_col SPACING_COL
                        Column-to-column spacing in mm (default: 9.0)
```

### `reset_dip`

```
Usage: reset_dip [-h] name

Reset a plate's cylinder dip tracker to dip_top.

Positional Arguments:
  name        Plate or singleton name

Options:
  -h, --help  show this help message and exit
```

### `reset_plate`

```
Usage: reset_plate [-h] name

Reset a plate's current position to the origin well.

Positional Arguments:
  name        Plate name

Options:
  -h, --help  show this help message and exit
```

### `reset_plates`

```
Usage: reset_plates

Reset every plate's traversal cursor to its first well.
```

### `del_loc`

```
Usage: del_loc [-h] name

Delete a named location or plate.

Positional Arguments:
  name        Name of the location to delete

Options:
  -h, --help  show this help message and exit
```

### `clear_locs`

```
Usage: clear_locs

Delete every location on the deck.
```

### `load_locations`

```
Usage: load_locations [-h] [--replace] filename

Load locations from a file. Adds to the deck by default so groups compose; use
--replace to clear it first.

Positional Arguments:
  filename    Locations file under config/locations/

Options:
  -h, --help  show this help message and exit
  --replace   Clear all existing locations before loading
```

### `unload_locations`

```
Usage: unload_locations [-h] name

Unload a single location from the deck by name.

Positional Arguments:
  name        Name of the location to unload

Options:
  -h, --help  show this help message and exit
```

### `save_locations`

```
Usage: save_locations [filename]

Save the current deck to the local config root's locations/, atomically; file-loaded entries are written back as loaded. filename defaults to 'custom_locations.json' when omitted on a protocol-file line.
```

### `reset_tips`

```
Usage: reset_tips [-h] name

Mark a tipbox as full, after physically reloading it.

Positional Arguments:
  name        Tipbox location name

Options:
  -h, --help  show this help message and exit
```

### `disable_tipbox`

```
Usage: disable_tipbox [-h] name

Stop drawing tips from a box (e.g. one not on the deck), keeping its place in
the draw order and its tip state.

Positional Arguments:
  name        Tipbox location name

Options:
  -h, --help  show this help message and exit
```

### `enable_tipbox`

```
Usage: enable_tipbox [-h] name

Draw tips from a disabled box again.

Positional Arguments:
  name        Tipbox location name

Options:
  -h, --help  show this help message and exit
```

### `reset_tips_all`

```
Usage: reset_tips_all

Mark every configured tipbox as full.
```

### `set_tips`

```
Usage: set_tips [-h] [--available] name ranges [ranges ...]

Declare which tip positions of a box are consumed (or, with --available, which
still hold a tip). Replaces the box's current state rather than adding to it.

Positional Arguments:
  name         Tipbox location name
  ranges       Well IDs and/or ranges, e.g. A1 or A1:D6

Options:
  -h, --help   show this help message and exit
  --available  Treat the ranges as the positions that still hold a tip
```

### `tips`

```
Usage: tips [-h] [--db] [name]

Show tip availability, as a per-box map.

Positional Arguments:
  name        Tipbox to report on (default: all)

Options:
  -h, --help  show this help message and exit
  --db        Also show the state persisted in Moonraker's database
```

### `wait`

```
Usage: wait [-h] ms

Insert a timed pause into the G-code output.

Positional Arguments:
  ms          Duration to wait in milliseconds

Options:
  -h, --help  show this help message and exit
```

### `trigger`

```
Usage: trigger [-h] channel state

Set a Klipper output pin on or off, or a fan on, off or to a fraction 0 to 1.
Names are those 'outputs' lists, or a system config 'trigger_pins' alias.

Positional Arguments:
  channel     Output or fan name (see 'outputs'), or a trigger_pins alias
  state       Desired state: on, off, or 0 to 1 for a fan

Options:
  -h, --help  show this help message and exit
```

### `gcode_print`

```
Usage: gcode_print [-h] msg

Send a message to be displayed on the pipette screen.

Positional Arguments:
  msg         Message to display

Options:
  -h, --help  show this help message and exit
```

### `vol_to_mm`

```
Usage: vol_to_mm [-h] vol

Convert a volume in μL to plunger travel in mm.

Positional Arguments:
  vol         Volume in microliters

Options:
  -h, --help  show this help message and exit
```

### `break`

```
Usage: break

Stop the machine here (Klipper's PAUSE) until an operator presses Resume (the kiosk banner, or tap's resume); Cancel ends the run. Not a real AutoPipetteService method: the protocol dispatch loop emits the pause into the G-code.
```
