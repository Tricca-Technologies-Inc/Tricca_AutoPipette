"""Characterization test: the exact G-code text ``AutoPipette`` emits.

Pins the byte-for-byte output of every G-code emission site in
``core/autopipette.py`` as the file ``GCodeManager.write_gcode_file`` would
write it (each buffered entry ``rstrip("\\n")`` + ``"\\n"``), so migrating
those sites onto ``core/gcode_commands.py``'s ``GCodeCommands`` builders
(issue #30) provably changes nothing a Klipper machine would receive.

The golden file was captured from the hand-built f-string emitters before
that migration -- it is the independent source of truth here, not a
recomputation of what the builders do. One deliberate edit since: the old
``move_pipette_stepper`` emitted ``SPEED=`` before ``MOVE=`` while every
other ``MANUAL_STEPPER`` site emitted ``MOVE=`` first; the builder has one
fixed parameter order, so those two lines now read ``MOVE= SPEED=``.
Klipper parses extended parameters by name, so the machine sees no change.

A second deliberate edit, issue #29, *does* change what the machine sees:
``STOP_ON_ENDSTOP`` moved from Klipper's deprecated numeric aliases to the
documented strings (``1`` -> ``home``, ``-1`` -> ``inverted_home``, ``2`` ->
``try_home``, per ``klippy/extras/manual_stepper.py``'s own alias map), and
the homing/``clear_syringe`` distance moved from the volume-derived
``vol_to_steps(2 * max_volume_ul)`` (``499.034...``) to
``2 * max_travel_mm`` (``120.0`` for the shared 60 mm configs).

Also in #29, every syringe-stepper quantity moved from ``rotation_distance:
8`` units (each Klipper "mm" was 1/4 of a real mm) to real millimetres, for
use with ``rotation_distance: 2``. The golden was derived from the pre-#29
golden by pure arithmetic -- every ``MANUAL_STEPPER`` ``MOVE``/``SPEED``/
``ACCEL`` multiplied by exactly 0.25, except the homing/clear distance (now
``2 * max_travel_mm`` by design) -- so this test passing is the check that
physical motion is unchanged once both changes deploy together. The one
direct ``move_pipette_stepper`` input below was rescaled the same way.

The comparison is exact on everything except the *value* of each number,
which is checked with ``math.isclose(rel_tol=1e-9)``. Stepper distances come
from the volume converter's numpy polyfit, whose last few float digits vary
with the numpy build and the platform's BLAS (x86 vs arm64 CI differ in
e.g. ``499.03429068615003`` vs ``499.0342906861499``) -- noise far below
anything a stepper can resolve, and not what this test guards. Each
number's *shape* (integer vs decimal) still has to match exactly, so a
formatting change like ``S100`` -> ``S100.0`` is still caught.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from pathlib import Path

import pytest

from tricca_autopipette.core.autopipette import AutoPipette
from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.core.gcode_commands import GCodeCommands
from tricca_autopipette.core.pipette_models import AbsolutePlunger, TipState
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis

GOLDEN = Path(__file__).parents[1] / "fixtures" / "gcode" / "autopipette_emission.gcode"
EXTRA_AXIS_GOLDEN = GOLDEN.with_name("extra_axis_emission.gcode")
STAGE2_GOLDEN = GOLDEN.with_name("stage2_plunger_emission.gcode")
COORDINATED_GOLDEN = GOLDEN.with_name("stage2_coordinated_air_gap_emission.gcode")
AUTO_DRAWER_GOLDEN = GOLDEN.with_name("auto_drawer_move_emission.gcode")


_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def _as_written(entries: Sequence[str]) -> str:
    return "".join(entry.rstrip("\n") + "\n" for entry in entries)


def _split_numbers(text: str) -> tuple[str, list[float]]:
    """Split G-code text into a number-free skeleton and its numbers.

    Returns:
        The text with each number replaced by ``<int>``/``<dec>``, and the
        numbers themselves in order.
    """
    skeleton = _NUMBER.sub(lambda m: "<dec>" if m.group(1) else "<int>", text)
    return skeleton, [float(m.group(0)) for m in _NUMBER.finditer(text)]


def test_every_emission_site_emits_unchanged_gcode(
    pipette_with_plates: AutoPipette,
) -> None:
    ap = pipette_with_plates
    ap.get_gcode()  # drain anything buffered by setup

    ap.init_pipette()
    ap.set_coor_sys("relative")
    ap.set_speed_factor(150)
    ap.set_max_velocity(5000)
    ap.set_max_accel(3000)
    ap.home_x()
    ap.home_y()
    ap.home_z()
    ap.move_to_z(Coordinate(x=1, y=2, z=3))
    ap.gcode_print("hello world")
    ap.move_pipette_stepper(-1.125)  # was -4.5 in rotation_distance-8 units
    ap.clear_syringe()
    ap.state.tip_state = TipState.ATTACHED  # an unknown tip is ejected first
    ap.pipette(20.0, "plate_a", "plate_a")

    actual_text, actual_numbers = _split_numbers(_as_written(ap.get_gcode()))
    golden_text, golden_numbers = _split_numbers(GOLDEN.read_text(encoding="utf-8"))

    assert actual_text == golden_text
    assert len(actual_numbers) == len(golden_numbers)
    for index, (actual, golden) in enumerate(
        zip(actual_numbers, golden_numbers, strict=True)
    ):
        assert math.isclose(actual, golden, rel_tol=1e-9), (index, actual, golden)


def test_stage2_plunger_emission_sites(pipette_with_plates: AutoPipette) -> None:
    """Every syringe site with the stage-2 plunger model (issue #147).

    Same calls as the stage-1 test above, minus the relative-mode switch
    (stage 2 relies on ``G90``), with Klipper's P axis bound and limited to
    ``-60...0``. S-TAP6-1: no ``SET_POSITION``/``MANUAL_STEPPER`` reaches
    the plunger, only bracketed absolute ``G1 P`` moves. Reviewed by hand:
    bare ``G28`` zeroes the model; the -1.125 mm move lands at ``P-1.125``;
    ``clear_syringe`` returns to ``P0``; ``pipette`` (no air gaps or prewet
    in this config) aspirates 20 μL = 15.253 mm to ``P-15.253167`` at
    ``speed_aspirate`` (25 mm/s = F1500) and dispenses all back to ``P0`` at
    ``speed_dispense`` (F3000). The re-zeros at ``P0`` already are no-ops,
    so they emit nothing. Each move sets ``accel_move``/``accel_home``
    (200) and restores the gantry's 3000.
    """
    ap = pipette_with_plates
    ap.plunger = AbsolutePlunger("P", -60.0, 0.0, None)
    ap.get_gcode()

    ap.init_pipette("P")
    ap.set_max_accel(3000)
    ap.move_pipette_stepper(-1.125)
    ap.clear_syringe()
    ap.state.tip_state = TipState.ATTACHED  # an unknown tip is ejected first
    ap.pipette(20.0, "plate_a", "plate_a")

    text = _as_written(ap.get_gcode())
    assert "MANUAL_STEPPER" not in text
    actual_text, actual_numbers = _split_numbers(text)
    golden_text, golden_numbers = _split_numbers(
        STAGE2_GOLDEN.read_text(encoding="utf-8")
    )
    assert actual_text == golden_text
    for actual, golden in zip(actual_numbers, golden_numbers, strict=True):
        assert math.isclose(actual, golden, rel_tol=1e-9), (actual, golden)


def test_stage2_coordinated_air_gap_emission(pipette_with_plates: AutoPipette) -> None:
    """Both air gaps drawn during Z moves (issue #148).

    A ``pipette`` with a 4 μL pre and 2 μL post air gap and
    ``air_gap_rise_mm=2``, at stage 2 from the homed zero. Reviewed by hand:
    Z stops at 3.0, 2 mm above plate_a's clearance height 5.0; the pre gap
    (5.519353 mm of plunger) rides the 2 mm descent to ``Z5.0`` at
    F543.542 = 1500 x 2/5.519353, so the plunger runs at exactly its
    25 mm/s, with accel 72.472 = 200 x 2/5.519353; the liquid is drawn
    stationary at the dip; the post gap (4.302626 mm) rides the rise back
    to ``Z3.0`` at F697.249 / accel 92.966, scaled the same way. Each
    restores the gantry's 3000. The dispense (issue #205) pushes the post
    gap out first (``P-20.77252``), then the 20 μL of liquid
    (``P-5.519353``), then clears to ``P0``, which pushes out the pre gap
    behind it. plate_a dips to its travel height, so the hover is a no-op.
    """
    ap = pipette_with_plates
    ap.plunger = AbsolutePlunger("P", -60.0, 0.0, 0.0)
    ap.set_max_accel(3000)
    ap.state.tip_state = TipState.ATTACHED  # an unknown tip is ejected first
    ap.get_gcode()

    ap.pipette(
        20.0,
        "plate_a",
        "plate_a",
        pre_air_gap_ul=4.0,
        post_air_gap_ul=2.0,
        air_gap_rise_mm=2.0,
    )

    text = _as_written(ap.get_gcode())
    actual_text, actual_numbers = _split_numbers(text)
    golden_text, golden_numbers = _split_numbers(
        COORDINATED_GOLDEN.read_text(encoding="utf-8")
    )
    assert actual_text == golden_text
    for actual, golden in zip(actual_numbers, golden_numbers, strict=True):
        assert math.isclose(actual, golden, rel_tol=1e-9), (actual, golden)


def test_auto_drawer_move_emission(pipette_with_plates: AutoPipette) -> None:
    """Pipetting moves a linked drawer to its stop first (issue #324).

    ``plate_a`` is linked to plate2's ``work`` stop (120 mm) with the drawer
    out at 0. Reviewed by hand: before any XY travel the tip rises to
    ``z_safe`` (2) in absolute mode, then a single ``PLATE_MOVE`` (never a
    bypass command) takes plate2 to 120; the aspirate then runs as usual.
    """
    ap = pipette_with_plates
    lm = ap.location_manager
    lm.set_axis_config(
        AxisConfig(
            plates=(PlateAxis("plate2", "V", 0.0, 400.0, (0.0, 120.0)),),
            z_safe=2.0,
            park_tol=0.1,
        )
    )
    lm.apply_locations_data(
        {"drawers": {"plate2": {"stops": {"work": 120}, "pipetting": ["work"]}}},
        source="deck.json",
    )
    lm.drawer_links["plate_a"] = ("plate2", "work")
    lm.drawer_positions = {"plate2": 0.0}
    ap.state.tip_state = TipState.ATTACHED
    ap.get_gcode()

    ap.aspirate_volume(
        20.0, "plate_a", 0, 0, pre_air_gap_ul=0.0, post_air_gap_ul=0.0, prewet_cycles=0
    )

    actual_text, actual_numbers = _split_numbers(_as_written(ap.get_gcode()))
    golden_text, golden_numbers = _split_numbers(
        AUTO_DRAWER_GOLDEN.read_text(encoding="utf-8")
    )
    assert actual_text == golden_text
    for actual, golden in zip(actual_numbers, golden_numbers, strict=True):
        assert math.isclose(actual, golden, rel_tol=1e-9), (actual, golden)


def test_extra_axis_builders_emit_the_klipper_contract() -> None:
    """Every extra-axis emission (issue #137), byte for byte.

    No ``AutoPipette`` site emits these yet (TAP-4/TAP-5 add them), so this
    drives the builders directly. The golden was written by hand from the
    Klipper <-> tapd contract (``docs/plans/axis-expansion/00-umbrella-plan.md``
    §6.3, and ``reference/klipper/plate-macros.cfg``'s macro parameters), not
    captured from the builders.
    """
    gc = GCodeCommands()
    emitted = [
        gc.linear_move(z=0, axes={"U": 120.5}, feedrate=3000),
        gc.linear_move(z=2.0, axes={"P": -3.5}, feedrate=600),
        gc.home("U", "V", "W", "A", "B", "C"),
        gc.home("P"),
        gc.home_plate("plate2"),
        gc.home_plates(),
        gc.home_pipette(),
        gc.plate_move("plate2", 120.5),
        gc.plate_move("plate2", 0, speed=50),
        gc.plate_in("plate1"),
        gc.plate_in("plate1", speed=25),
        gc.plate_out("plate6"),
        gc.plate_out("plate6", speed=25),
        gc.plates_out(),
        gc.plate_shake("plate2", 1.5, 5),
        gc.set_velocity_limit(accel=500),
    ]

    assert "".join(emitted) == EXTRA_AXIS_GOLDEN.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "never_send",
    [
        "G1.1",
        "G0.1",
        "_BASE",
        "M84.1",
        "M18.1",
        "_PLATE_INTERNAL",
        "SET_GCODE_VARIABLE",
    ],
)
def test_no_golden_emission_bypasses_the_klipper_interlock(never_send: str) -> None:
    # Umbrella plan §6.3's never-send list: each bypasses the interlock.
    for golden in GOLDEN.parent.glob("*.gcode"):
        assert never_send not in golden.read_text(encoding="utf-8"), golden.name


def test_set_output_drains_motion_then_drives_the_pin_or_fan(
    autopipette: AutoPipette,
) -> None:
    ap = autopipette
    ap.get_gcode()  # drain anything buffered by setup

    ap.set_output("air_valve", 1)
    ap.set_output("shaker", 0)
    ap.set_output("fan", 0.5, fan=True)

    # M400 first: SET_PIN/SET_FAN_SPEED aren't motion commands, so without it
    # the output changes while an already-queued move is still running.
    assert _as_written(ap.get_gcode()) == (
        "M400\nSET_PIN PIN=air_valve VALUE=1\nM400\nSET_PIN PIN=shaker VALUE=0\n"
        "M400\nSET_FAN_SPEED FAN=fan SPEED=0.5\n"
    )
