"""Command-line argument parsers for Tricca AutoPipette Shell commands.

This module defines all argument parsers used by the TAP shell commands,
along with corresponding dataclasses that provide type safety for parsed
arguments.

Each parser in TAPCmdParsers has a matching dataclass above it that
documents the exact attribute names produced after parsing. The dataclass
field names must always match the argparse ``dest`` values so that
``@with_argparser`` type annotations work correctly.
"""

from __future__ import annotations

import argparse
import dataclasses
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cmd2 import Cmd2ArgumentParser

if TYPE_CHECKING:
    # Type-only: pipette_models pulls in pydantic, which `tap` never needs
    # (issue #327).
    from tricca_autopipette.core.pipette_models import TipEnd

_AIR_GAP_RISE_HELP = (
    "Stage-2 plunger only: draw the air gaps while Z moves this many mm above "
    "the well's clearance height, as one G1 Z P move each (0 = stationary; "
    "default: active liquid profile)"
)


def finite_float(text: str) -> float:
    """Argparse type: a float that is not NaN or infinite.

    Plain ``float`` accepts ``nan``/``inf``, and a NaN passes every ``<``/``>``
    bounds check after it, so every numeric argument goes through this.

    Args:
        text: The argument as typed.

    Returns:
        The parsed value.

    Raises:
        ArgumentTypeError: If ``text`` isn't a finite number.

    Example:
        >>> finite_float("1.5")
        1.5
    """
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be a finite number: {text!r}")
    return value


def axis_or_stay(text: str) -> float | None:
    """Argparse type: a finite axis target, or ``-`` to leave the axis where it is.

    Args:
        text: The argument as typed.

    Returns:
        The parsed value, or None for ``-``.

    Raises:
        ArgumentTypeError: If ``text`` is neither ``-`` nor a finite number.

    Example:
        >>> axis_or_stay("222"), axis_or_stay("-")
        (222.0, None)
    """  # ruff: ignore[extraneous-docstring-exception]
    return None if text == "-" else finite_float(text)


def args_from_namespace[ArgsT](
    args_cls: type[ArgsT],
    ns: Any,  # ruff:ignore[any-type]
) -> ArgsT:
    """Build one of this module's ``*Args`` dataclasses from a parsed Namespace.

    Single shared helper for every place that needs to turn cmd2's/argparse's
    parsed ``Namespace`` into the matching typed dataclass -- the interactive
    shell's ``@with_argparser`` decorator does this implicitly, but
    ``RemoteTapShell`` and the daemon's protocol-file dispatch
    (``AutoPipetteService``) both do it explicitly, and previously
    duplicated the same field-copy logic.

    Args:
        args_cls: One of the ``*Args`` dataclasses in this module.
        ns: A parsed ``argparse.Namespace`` (or anything else exposing the
            same attributes) whose field names line up with ``args_cls``'s,
            since both are built from the same ``Cmd2ArgumentParser``.

    Returns:
        An instance of ``args_cls``.
    """
    field_names = [field.name for field in dataclasses.fields(args_cls)]  # type: ignore[arg-type]
    return args_cls(**{name: getattr(ns, name) for name in field_names})


# ===========================================================================
# Movement
# ===========================================================================


@dataclass
class HomeArgs:
    """Arguments for the ``home`` command.

    Attributes:
        motors: Which motors to home (x, y, z, pipette, all, servo,
            plates, or a plate name/axis letter).
    """

    motors: str


@dataclass
class MoveArgs:
    """Arguments for the ``move`` command.

    Attributes:
        x: X-coordinate in millimeters, or None to leave X where it is.
        y: Y-coordinate in millimeters, or None to leave Y where it is.
        z: Z-coordinate in millimeters, or None to leave Z where it is.
        jog: Move at the gantry's jog speeds rather than its protocol speeds,
            the travel-height raise included (the kiosk's Go, issue #368).
    """

    x: float | None
    y: float | None
    z: float | None
    jog: bool = False


@dataclass
class MoveLocArgs:
    """Arguments for the ``move_loc`` command.

    Attributes:
        name_loc: Name of the location to move to.
        row: Optional row index for plate locations.
        col: Optional column index for plate locations.
        well: Optional well name (``A1``) for plate locations, instead of
            row/col (issue #292).
        jog: Move at the gantry's jog speeds rather than its protocol speeds,
            the travel-height raise included (the kiosk's Go, issue #368).
    """

    name_loc: str
    row: int | None
    col: int | None
    well: str | None = None
    jog: bool = False


@dataclass
class MoveRelArgs:
    """Arguments for the ``move_rel`` command.

    Attributes:
        x: X-axis offset in millimeters.
        y: Y-axis offset in millimeters.
        z: Z-axis offset in millimeters.
        jog: Move at the gantry's jog speeds rather than its protocol speeds,
            for hand jogging (the kiosk D-pad).
    """

    x: float
    y: float
    z: float
    jog: bool = False


@dataclass
class PlateMoveArgs:
    """Arguments for the ``plate_move`` command (issue #143).

    Attributes:
        plate: Plate name (``plate1``...) or its axis letter.
        target: A named stop from the ``drawers`` block, or a position in mm;
            with ``rel``, an offset in mm (negative = in).
        speed: Move speed in mm/s, or None for Klipper's plate limit (with
            ``rel``, the gantry's ``plate_jog_speed``).
        rel: Move by ``target`` mm from the current position (issue #215).
    """

    plate: str
    target: str
    speed: float | None
    rel: bool = False


@dataclass
class PlateShakeArgs:
    """Arguments for the ``plate_shake`` command (issue #379).

    Attributes:
        plate: Plate name (``plate1``...) or its axis letter.
        freq: Frequency in Hz.
        radius: Amplitude either side of the drawer's middle, in mm.
        seconds: Duration in seconds, added to ``minutes``.
        minutes: Duration in minutes, added to ``seconds``.
    """

    plate: str
    freq: float
    radius: float
    seconds: float | None = None
    minutes: float | None = None


@dataclass
class PlungerJogArgs:
    """Arguments for the ``plunger_jog`` command (issue #377).

    Attributes:
        volume_ul: Volume to move the plunger by, in μL, on the active
            pipette's curve: positive aspirates, negative dispenses.
    """

    volume_ul: float


# ===========================================================================
# Pipetting
# ===========================================================================


@dataclass
class AspirateArgs:
    """Arguments for the ``aspirate`` command.

    Attributes:
        vol_ul: Volume to aspirate in microliters.
        source: Source location name.
        src_row: Source row index for plate locations.
        src_col: Source column index for plate locations.
        pre_air_gap_ul: Air before the liquid (μL), or None for the active
            liquid profile's value.
        post_air_gap_ul: Air after the liquid (μL), or None for the active
            liquid profile's value.
        prewet_cycles: Prewet cycles, or None for the profile's value.
        prewet_vol_ul: Volume per prewet cycle (μL), or None for the profile's.
        air_gap_rise_mm: Z travel (mm) over which the air gaps are drawn at
            stage 2, or None for the profile's (issue #148).
    """

    vol_ul: float
    source: str
    src_row: int | None
    src_col: int | None
    pre_air_gap_ul: float | None
    post_air_gap_ul: float | None
    prewet_cycles: int | None
    prewet_vol_ul: float | None
    air_gap_rise_mm: float | None = None


@dataclass
class DispenseArgs:
    """Arguments for the ``dispense`` command.

    Attributes:
        dest: Destination location name.
        dest_row: Destination row index for plate locations.
        dest_col: Destination column index for plate locations.
        volume: Volume to dispense in μL, or None to dispense all.
        wiggle: If True, wiggle tip during dispensing.
        splits: Several destinations (``DEST:VOL[@WELL];...``), or None to
            dispense to `dest` alone. Takes over from `dest`, the
            row/column pair and `volume` when given.
    """

    dest: str
    dest_row: int | None
    dest_col: int | None
    volume: float | None
    wiggle: bool
    splits: str | None = None


@dataclass
class PipetteArgs:
    """Arguments for the ``pipette`` command.

    Attributes:
        vol_ul: Volume to aspirate in microliters.
        source: Source location name.
        dest: Destination location name.
        disp_vol_ul: Volume to dispense if different from aspirate volume.
        src_row: Source row index for plate locations.
        src_col: Source column index for plate locations.
        dest_row: Destination row index for plate locations.
        dest_col: Destination column index for plate locations.
        tipbox_name: Name of specific tipbox to use.
        pre_air_gap_ul: Air before the liquid (μL), or None for the active
            liquid profile's value.
        post_air_gap_ul: Air after the liquid (μL), or None for the active
            liquid profile's value.
        prewet_cycles: Prewet cycles, or None for the profile's value.
        prewet_vol_ul: Volume per prewet cycle (μL), or None for the profile's.
        wiggle: If True, wiggle tip during dispensing.
        keep_tip: Deprecated alias for ``tip_end="keep"``, kept permanently
            because committed protocol files use it.
        splits: Multi-dispense spec (``DEST:VOL[@WELL];...``), or None for a
            plain single-destination transfer. Takes over from ``dest`` and
            the ``dest_row``/``dest_col`` pair when given.
        tip_end: Where the tip goes afterwards -- ``keep``, ``waste``, or
            ``return`` (to the slot it came from) -- or None for the
            default (``waste``, or ``keep`` under ``--keep_tip``).
        air_gap_rise_mm: Z travel (mm) over which the air gaps are drawn at
            stage 2, or None for the profile's (issue #148).
    """

    vol_ul: float
    source: str
    dest: str
    disp_vol_ul: float | None
    src_row: int | None
    src_col: int | None
    dest_row: int | None
    dest_col: int | None
    tipbox_name: str | None
    pre_air_gap_ul: float | None
    post_air_gap_ul: float | None
    prewet_cycles: int | None
    prewet_vol_ul: float | None
    wiggle: bool
    keep_tip: bool
    splits: str | None
    tip_end: TipEnd | None = None
    air_gap_rise_mm: float | None = None


@dataclass
class ChangeTipArgs:
    """Arguments for the ``change_tip`` command.

    Attributes:
        tip_end: Where the old tip goes -- ``waste`` (returned to its slot if
            there is no waste container) or ``return`` to its slot.
    """

    tip_end: Literal["waste", "return"] = "waste"


# ===========================================================================
# Configuration & locations
# ===========================================================================


@dataclass
class SetArgs:
    """Arguments for the ``set`` command.

    Attributes:
        var: Configuration variable name (e.g. SPEED_FACTOR).
        value: Numeric value to assign to the variable.
    """

    var: str
    value: float


@dataclass
class CoorArgs:
    """Arguments for the ``coor`` command.

    Attributes:
        name: Name to assign to the coordinate location.
        x: X-coordinate in millimeters.
        y: Y-coordinate in millimeters.
        z: Z-coordinate in millimeters.
    """

    name: str
    x: float
    y: float
    z: float


@dataclass
class PlateArgs:
    """Arguments for the ``plate`` command.

    Attributes:
        name: Name to assign to the plate location.
        plate_type: Plate type (array, singleton, tipbox, waste_container).
        num_row: Number of rows.
        num_col: Number of columns.
        x: X-coordinate of the first well in millimeters.
        y: Y-coordinate of the first well in millimeters.
        z: Z-coordinate of the first well in millimeters.
        dip_top: Z distance above the well to begin dipping (mm).
        dip_btm: Z distance for full-depth dip, or None for simple strategy.
        dip_func: Dipping strategy type (simple, linear, etc.).
        well_diameter: Well diameter in mm, required for some strategies.
        spacing_row: Row-to-row spacing in mm.
        spacing_col: Column-to-column spacing in mm.
    """

    name: str
    plate_type: str
    num_row: int
    num_col: int
    x: float
    y: float
    z: float
    dip_top: float
    dip_btm: float | None
    dip_func: str
    well_diameter: float | None
    spacing_row: float
    spacing_col: float


@dataclass
class ResetPlateArgs:
    """Arguments for the ``reset_plate`` command.

    Attributes:
        name: Name of the plate to reset to origin position.
    """

    name: str


@dataclass
class DelLocArgs:
    """Arguments for the ``del_loc`` command.

    Attributes:
        name: Name of the location to delete.
    """

    name: str


@dataclass
class UnloadLocationsArgs:
    """Arguments for the ``unload_locations`` command.

    Attributes:
        name: Name of the location to unload from the deck.
    """

    name: str


@dataclass
class LoadLocationsArgs:
    """Arguments for the ``load_locations`` command.

    Attributes:
        filename: Locations file to load from ``config/locations/``.
        replace: Whether to clear the deck first. Defaults to False, so
            loading composes groups rather than replacing the deck.
    """

    filename: str
    replace: bool = False


@dataclass
class ResetTipsArgs:
    """Arguments for the ``reset_tips`` command.

    Attributes:
        name: Name of the tipbox to mark full.
    """

    name: str


@dataclass
class SetTipsArgs:
    """Arguments for the ``set_tips`` command.

    Attributes:
        name: Name of the tipbox to update.
        ranges: Well IDs and/or ranges (e.g. ``A1``, ``A1:D6``).
        available: If True, `ranges` lists the positions that still hold a
            tip; otherwise they list the consumed ones.
    """

    name: str
    ranges: list[str]
    available: bool = False


@dataclass
class TipsArgs:
    """Arguments for the ``tips`` command.

    Attributes:
        name: Tipbox to report on, or None for every registered box.
        db: Whether to also show the state persisted in Moonraker's database
            alongside the live state, so drift is visible.
    """

    name: str | None = None
    db: bool = False


@dataclass
class LsArgs:
    """Arguments for the ``ls`` command.

    Attributes:
        var: Category to list (locs, plates, liquids, system).
    """

    var: str


@dataclass
class LoadConfArgs:
    """Arguments for the ``load_conf`` command.

    Attributes:
        filename: Path to the configuration file to load.
    """

    filename: str


# ===========================================================================
# Protocol execution
# ===========================================================================


@dataclass
class RunArgs:
    """Arguments for the ``run`` command.

    Attributes:
        filename: Name of the protocol file to execute.
    """

    filename: str


@dataclass
class WaitArgs:
    """Arguments for the ``wait`` command.

    Attributes:
        ms: Duration to wait in milliseconds.
    """

    ms: float


# ===========================================================================
# Utility / diagnostics
# ===========================================================================


@dataclass
class GcodePrintArgs:
    """Arguments for the ``gcode_print`` command.

    Attributes:
        msg: Message to send to the pipette display via G-code.
    """

    msg: str


@dataclass
class VolToMmArgs:
    """Arguments for the ``vol_to_mm`` command.

    Attributes:
        vol: Volume in microliters to convert to plunger travel (mm).
    """

    vol: float


@dataclass
class TriggerArgs:
    """Arguments for the ``trigger`` command.

    Attributes:
        channel: A Klipper ``[output_pin]``/``[fan_generic]`` name, or a
            system config ``trigger_pins`` alias for one.
        state: ``on``, ``off``, or for a fan a fraction 0 to 1.
    """

    channel: str
    state: str


@dataclass
class SeeCalibrationArgs:
    """Arguments for the ``see_calibration`` command.

    Attributes:
        liquid: Liquid profile to inspect, or None to use whatever liquid
            is currently active.
    """

    liquid: str | None


@dataclass
class CalibrateStartArgs:
    """Arguments for ``calibrate start`` (issue #26).

    Attributes:
        source: Location water is aspirated from.
        dest: Location dispensed into -- the vessel on the balance.
        volumes_ul: Target volumes in μL, or None for 10/30/50/70/90% of
            usable capacity.
    """

    source: str
    dest: str
    volumes_ul: list[float] | None = None


# ===========================================================================
# WebSocket / networking
# ===========================================================================


@dataclass
class SendArgs:
    """Arguments for the ``send`` command.

    Attributes:
        method: JSON-RPC method to call.
        params: Optional JSON string of parameters.
    """

    method: str
    params: str | None


@dataclass
class NotifyArgs:
    """Arguments for the ``notify`` command.

    Attributes:
        method: JSON-RPC method to notify.
        params: Optional JSON string of parameters.
    """

    method: str
    params: str | None


@dataclass
class UploadArgs:
    """Arguments for the ``upload`` command.

    Attributes:
        file_name: Name to assign to the file on the server.
        file_path: Local path to the G-code file to upload.
    """

    file_name: str
    file_path: Path


# ===========================================================================
# Parser definitions
# ===========================================================================


class TAPCmdParsers:
    """Container for all Tricca AutoPipette Shell command parsers.

    Each class-level parser corresponds to a ``do_*`` method in one of the
    command modules (with one historical exception, ``parser_load_conf``/
    ``LoadConfArgs``, which has no corresponding ``do_*`` method -- dead
    code, not yet removed). The argument ``dest`` names produced by each
    parser must match the field names in the associated dataclass above.
    """

    # -----------------------------------------------------------------------
    # Movement
    # -----------------------------------------------------------------------

    parser_home: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Home motors on the pipette."
    )
    parser_home.add_argument(
        "motors",
        type=str,
        help=(
            "Motors to home: x, y, z, pipette, servo, or all (gantry, "
            "plunger, servo and any plates); and, where Klipper configures "
            "plates, plates or a plate name (plate1...) or its axis letter"
        ),
    )

    parser_move: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Move to absolute XYZ coordinates. At least one axis is required; "
            "'-' leaves an axis where it is, so 'move 222 - -' moves only X."
        )
    )
    parser_move.add_argument("x", type=axis_or_stay, help="X-coordinate in mm, or -")
    parser_move.add_argument("y", type=axis_or_stay, help="Y-coordinate in mm, or -")
    parser_move.add_argument("z", type=axis_or_stay, help="Z-coordinate in mm, or -")
    parser_move.add_argument(
        "--jog",
        action="store_true",
        help="Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)",
    )

    parser_move_loc: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Move to a named location."
    )
    parser_move_loc.add_argument("name_loc", type=str, help="Location name")
    parser_move_loc.add_argument(
        "--row", default=None, type=int, help="Row index (for plate locations)"
    )
    parser_move_loc.add_argument(
        "--col", default=None, type=int, help="Column index (for plate locations)"
    )
    parser_move_loc.add_argument(
        "--well",
        default=None,
        type=str,
        help="Well name, e.g. A1 (for plate locations; instead of --row/--col)",
    )
    parser_move_loc.add_argument(
        "--jog",
        action="store_true",
        help="Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)",
    )

    parser_move_rel: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Move relative to the current position."
    )
    parser_move_rel.add_argument(
        "--x", default=0.0, type=finite_float, help="X-axis offset in mm (default: 0)"
    )
    parser_move_rel.add_argument(
        "--y", default=0.0, type=finite_float, help="Y-axis offset in mm (default: 0)"
    )
    parser_move_rel.add_argument(
        "--z", default=0.0, type=finite_float, help="Z-axis offset in mm (default: 0)"
    )
    parser_move_rel.add_argument(
        "--jog",
        action="store_true",
        help="Move at the gantry's jog speeds (jog_speed_xy/jog_speed_z)",
    )

    parser_plate_move: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Move a plate drawer to a named stop or a position in mm. Needs Z "
            "and the plate homed; raises the tip to z_safe first if it is below it."
        )
    )
    parser_plate_move.add_argument(
        "plate", type=str, help="Plate name (plate1...) or its axis letter"
    )
    parser_plate_move.add_argument(
        "target",
        type=str,
        help=(
            "A stop from the locations file's drawers block, or mm "
            "(0 = out, the load spot)"
        ),
    )
    parser_plate_move.add_argument(
        "--speed",
        default=None,
        type=finite_float,
        help="Speed in mm/s (default: Klipper's, or plate_jog_speed with --rel)",
    )
    parser_plate_move.add_argument(
        "--rel",
        action="store_true",
        help="Move by target mm from the current position (negative = in)",
    )

    parser_plate_shake: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Mix by shaking a plate drawer in a sinusoid about the middle of its "
            "travel, then move it back to where it was. Needs Z and the plate "
            "homed; raises the tip to z_safe first. --seconds and --minutes "
            "add up; rounded to whole cycles."
        )
    )
    parser_plate_shake.add_argument(
        "plate", type=str, help="Plate name (plate1...) or its axis letter"
    )
    parser_plate_shake.add_argument(
        "--freq", required=True, type=finite_float, help="Frequency in Hz"
    )
    parser_plate_shake.add_argument(
        "--radius",
        required=True,
        type=finite_float,
        help="Amplitude either side of the middle, in mm",
    )
    parser_plate_shake.add_argument(
        "--seconds", default=None, type=finite_float, help="Duration in seconds"
    )
    parser_plate_shake.add_argument(
        "--minutes", default=None, type=finite_float, help="Duration in minutes"
    )

    parser_plunger_jog: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Move the plunger by a volume, in place (no X/Y/Z move): positive "
            "aspirates, negative dispenses. The travel is the active pipette's "
            "curve for that volume. Not a protocol command; afterwards the "
            "tip's contents are unknown."
        )
    )
    parser_plunger_jog.add_argument(
        "volume_ul",
        type=finite_float,
        help="Volume in μL (positive aspirates, negative dispenses)",
    )

    # -----------------------------------------------------------------------
    # Pipetting
    # -----------------------------------------------------------------------

    parser_aspirate: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Aspirate liquid from a source location."
    )
    parser_aspirate.add_argument(
        "vol_ul", type=finite_float, help="Volume to aspirate in microliters"
    )
    parser_aspirate.add_argument("source", type=str, help="Source location name")
    parser_aspirate.add_argument(
        "--src_row",
        default=None,
        type=int,
        help="Source row index (for plate locations)",
    )
    parser_aspirate.add_argument(
        "--src_col",
        default=None,
        type=int,
        help="Source column index (for plate locations)",
    )
    parser_aspirate.add_argument(
        "--pre_air_gap",
        dest="pre_air_gap_ul",
        default=None,
        type=finite_float,
        help="Air drawn before the liquid in μL (default: active liquid profile)",
    )
    parser_aspirate.add_argument(
        "--post_air_gap",
        dest="post_air_gap_ul",
        default=None,
        type=finite_float,
        help="Air drawn after the liquid in μL (default: active liquid profile)",
    )
    parser_aspirate.add_argument(
        "--prewet",
        dest="prewet_cycles",
        default=None,
        type=int,
        help="Prewet cycles before aspirating (default: active liquid profile)",
    )
    parser_aspirate.add_argument(
        "--prewet_vol",
        dest="prewet_vol_ul",
        default=None,
        type=finite_float,
        help="Volume per prewet cycle in μL (default: active liquid profile)",
    )
    parser_aspirate.add_argument(
        "--air_gap_rise",
        dest="air_gap_rise_mm",
        default=None,
        type=finite_float,
        help=_AIR_GAP_RISE_HELP,
    )

    parser_dispense: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Dispense liquid to a destination location."
    )
    parser_dispense.add_argument("dest", type=str, help="Destination location name")
    parser_dispense.add_argument(
        "--volume",
        "-v",
        default=None,
        type=finite_float,
        help="Volume to dispense in μL (default: all remaining liquid)",
    )
    parser_dispense.add_argument(
        "--dest_row",
        default=None,
        type=int,
        help="Destination row index (for plate locations)",
    )
    parser_dispense.add_argument(
        "--dest_col",
        default=None,
        type=int,
        help="Destination column index (for plate locations)",
    )
    parser_dispense.add_argument(
        "--wiggle",
        action="store_true",
        help="Wiggle tip during dispensing to dislodge residual droplets",
    )
    parser_dispense.add_argument(
        "--splits",
        default=None,
        type=str,
        help=(
            "Dispense to several destinations in turn: 'DEST:VOL[@WELL];...', "
            "e.g. 'plate_a:12@A1;plate_b:8@C3'. Overrides the dest argument."
        ),
    )

    parser_pipette: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Transfer liquid from source to destination."
    )
    parser_pipette.add_argument(
        "vol_ul", type=finite_float, help="Volume to aspirate in microliters"
    )
    parser_pipette.add_argument("source", type=str, help="Source location name")
    parser_pipette.add_argument("dest", type=str, help="Destination location name")
    parser_pipette.add_argument(
        "--dispense_vol",
        "-d",
        dest="disp_vol_ul",
        default=None,
        type=finite_float,
        help="Volume to dispense if different from the aspirate volume",
    )
    parser_pipette.add_argument(
        "--src_row",
        default=None,
        type=int,
        help="Source row index (for plate locations)",
    )
    parser_pipette.add_argument(
        "--src_col",
        default=None,
        type=int,
        help="Source column index (for plate locations)",
    )
    parser_pipette.add_argument(
        "--dest_row",
        default=None,
        type=int,
        help="Destination row index (for plate locations)",
    )
    parser_pipette.add_argument(
        "--dest_col",
        default=None,
        type=int,
        help="Destination column index (for plate locations)",
    )
    parser_pipette.add_argument(
        "--tipbox",
        dest="tipbox_name",
        default=None,
        type=str,
        help="Name of the tipbox to draw from (e.g. tipbox, tipbox2)",
    )
    parser_pipette.add_argument(
        "--pre_air_gap",
        dest="pre_air_gap_ul",
        default=None,
        type=finite_float,
        help="Air drawn before the liquid in μL (default: active liquid profile)",
    )
    parser_pipette.add_argument(
        "--post_air_gap",
        dest="post_air_gap_ul",
        default=None,
        type=finite_float,
        help="Air drawn after the liquid in μL (default: active liquid profile)",
    )
    parser_pipette.add_argument(
        "--prewet",
        dest="prewet_cycles",
        default=None,
        type=int,
        help="Prewet cycles before aspirating (default: active liquid profile)",
    )
    parser_pipette.add_argument(
        "--prewet_vol",
        dest="prewet_vol_ul",
        default=None,
        type=finite_float,
        help="Volume per prewet cycle in μL (default: active liquid profile)",
    )
    parser_pipette.add_argument(
        "--air_gap_rise",
        dest="air_gap_rise_mm",
        default=None,
        type=finite_float,
        help=_AIR_GAP_RISE_HELP,
    )
    parser_pipette.add_argument(
        "--wiggle",
        action="store_true",
        help="Wiggle tip during dispensing to dislodge residual droplets",
    )
    parser_pipette.add_argument(
        "--keep_tip",
        action="store_true",
        help="Deprecated: same as --tip_end keep",
    )
    parser_pipette.add_argument(
        "--tip_end",
        default=None,
        choices=("keep", "waste", "return"),
        help=(
            "Where the tip goes afterwards: keep it on, waste it (default; "
            "returned to its slot if no waste container), or return it to "
            "the slot it came from"
        ),
    )
    parser_pipette.add_argument(
        "--splits",
        default=None,
        type=str,
        help=(
            "Multi-dispense from one aspirate: 'DEST:VOL[@WELL];...', e.g. "
            "'plate_a:12@A1;plate_b:8@C3'. Overrides the dest argument."
        ),
    )

    parser_change_tip: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Put away the current tip (if any) and pick up a fresh one."
    )
    parser_change_tip.add_argument(
        "--tip_end",
        default="waste",
        choices=("waste", "return"),
        help=(
            "Where the old tip goes: waste (default; returned to its slot if "
            "no waste container) or return to the slot it came from"
        ),
    )

    # -----------------------------------------------------------------------
    # Configuration & locations
    # -----------------------------------------------------------------------

    parser_set: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Set a configuration variable to a new value."
    )
    parser_set.add_argument(
        "var",
        type=str,
        help="Variable name: SPEED_FACTOR, VELOCITY_MAX, ACCEL_MAX",
    )
    parser_set.add_argument("value", type=finite_float, help="Numeric value to assign")

    parser_coor: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Define a named coordinate location."
    )
    parser_coor.add_argument("name", type=str, help="Name for the location")
    parser_coor.add_argument("x", type=finite_float, help="X-coordinate in mm")
    parser_coor.add_argument("y", type=finite_float, help="Y-coordinate in mm")
    parser_coor.add_argument("z", type=finite_float, help="Z-coordinate in mm")

    parser_plate: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Define a plate at a named location."
    )
    parser_plate.add_argument("name", type=str, help="Name for the plate location")
    parser_plate.add_argument(
        "plate_type",
        type=str,
        help="Plate type: array, singleton, tipbox, waste_container",
    )
    parser_plate.add_argument("num_row", type=int, help="Number of rows")
    parser_plate.add_argument("num_col", type=int, help="Number of columns")
    parser_plate.add_argument(
        "x", type=finite_float, help="X-coordinate of first well in mm"
    )
    parser_plate.add_argument(
        "y", type=finite_float, help="Y-coordinate of first well in mm"
    )
    parser_plate.add_argument(
        "z", type=finite_float, help="Z-coordinate of first well in mm"
    )
    parser_plate.add_argument(
        "--dip_top",
        default=0.0,
        type=finite_float,
        help="Z distance above well to begin dipping in mm (default: 0.0)",
    )
    parser_plate.add_argument(
        "--dip_btm",
        default=None,
        type=finite_float,
        help="Z distance for full-depth dip in mm (enables linear strategy)",
    )
    parser_plate.add_argument(
        "--dip_func",
        default="simple",
        type=str,
        help="Dipping strategy: simple, linear (default: simple)",
    )
    parser_plate.add_argument(
        "--well_diameter",
        default=None,
        type=finite_float,
        help="Well diameter in mm (required for some dipping strategies)",
    )
    parser_plate.add_argument(
        "--spacing_row",
        default=9.0,
        type=finite_float,
        help="Row-to-row spacing in mm (default: 9.0)",
    )
    parser_plate.add_argument(
        "--spacing_col",
        default=9.0,
        type=finite_float,
        help="Column-to-column spacing in mm (default: 9.0)",
    )

    parser_reset_dip: Cmd2ArgumentParser = Cmd2ArgumentParser(
        prog="reset_dip",
        description="Reset a plate's cylinder dip tracker to dip_top.",
    )
    parser_reset_dip.add_argument("name", type=str, help="Plate or singleton name")

    parser_reset_plate: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Reset a plate's current position to the origin well."
    )
    parser_reset_plate.add_argument("name", type=str, help="Plate name")

    parser_del_loc: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Delete a named location or plate."
    )
    parser_del_loc.add_argument("name", type=str, help="Name of the location to delete")

    parser_unload_locations: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Unload a single location from the deck by name."
    )
    parser_unload_locations.add_argument(
        "name", type=str, help="Name of the location to unload"
    )

    parser_load_locations: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Load locations from a file. Adds to the deck by default so "
            "groups compose; use --replace to clear it first."
        )
    )
    parser_load_locations.add_argument(
        "filename", type=str, help="Locations file under config/locations/"
    )
    parser_load_locations.add_argument(
        "--replace",
        action="store_true",
        help="Clear all existing locations before loading",
    )

    parser_reset_tips: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Mark a tipbox as full, after physically reloading it."
    )
    parser_reset_tips.add_argument("name", type=str, help="Tipbox location name")

    parser_disable_tipbox: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Stop drawing tips from a box (e.g. one not on the deck), keeping "
            "its place in the draw order and its tip state."
        )
    )
    parser_disable_tipbox.add_argument("name", type=str, help="Tipbox location name")

    parser_enable_tipbox: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Draw tips from a disabled box again."
    )
    parser_enable_tipbox.add_argument("name", type=str, help="Tipbox location name")

    parser_set_tips: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Declare which tip positions of a box are consumed (or, with "
            "--available, which still hold a tip). Replaces the box's current "
            "state rather than adding to it."
        )
    )
    parser_set_tips.add_argument("name", type=str, help="Tipbox location name")
    parser_set_tips.add_argument(
        "ranges",
        type=str,
        nargs="+",
        help="Well IDs and/or ranges, e.g. A1 or A1:D6",
    )
    parser_set_tips.add_argument(
        "--available",
        action="store_true",
        help="Treat the ranges as the positions that still hold a tip",
    )

    parser_tips: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Show tip availability, as a per-box map."
    )
    parser_tips.add_argument(
        "name",
        type=str,
        nargs="?",
        default=None,
        help="Tipbox to report on (default: all)",
    )
    parser_tips.add_argument(
        "--db",
        action="store_true",
        help="Also show the state persisted in Moonraker's database",
    )

    parser_ls: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="List configuration state by category."
    )
    parser_ls.add_argument(
        "var",
        type=str,
        help="Category: locs, plates, liquids, system",
    )

    parser_load_conf: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Load a configuration file."
    )
    parser_load_conf.add_argument("filename", type=str, help="Configuration filename")

    # -----------------------------------------------------------------------
    # Protocol execution
    # -----------------------------------------------------------------------

    parser_run: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Execute a protocol script file."
    )
    parser_run.add_argument("filename", type=str, help="Protocol filename")

    parser_wait: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Insert a timed pause into the G-code output."
    )
    parser_wait.add_argument(
        "ms", type=finite_float, help="Duration to wait in milliseconds"
    )

    # -----------------------------------------------------------------------
    # Utility / diagnostics
    # -----------------------------------------------------------------------

    parser_gcode_print: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Send a message to be displayed on the pipette screen."
    )
    parser_gcode_print.add_argument("msg", type=str, help="Message to display")

    parser_vol_to_mm: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Convert a volume in μL to plunger travel in mm."
    )
    parser_vol_to_mm.add_argument(
        "vol", type=finite_float, help="Volume in microliters"
    )

    parser_trigger: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Set a Klipper output pin on or off, or a fan on, off or to a "
            "fraction 0 to 1. Names are those 'outputs' lists, or a system "
            "config 'trigger_pins' alias."
        )
    )
    parser_trigger.add_argument(
        "channel",
        type=str,
        help="Output or fan name (see 'outputs'), or a trigger_pins alias",
    )
    parser_trigger.add_argument(
        "state",
        type=str,
        help="Desired state: on, off, or 0 to 1 for a fan",
    )

    parser_see_calibration: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Show a liquid's calibration curve and its fitted line."
    )
    parser_see_calibration.add_argument(
        "liquid",
        nargs="?",
        default=None,
        type=str,
        help="Liquid profile to inspect (default: the active liquid)",
    )

    parser_calibrate: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description=(
            "Gravimetric calibration of the active pipette's base curve, "
            "against water. Run in order: start, then dispense + record for "
            "each target, then preview, then commit (or abort at any point). "
            "The curve is saved to this machine's local copy of the active "
            "pipette's config file, keyed by filename, not by physical unit: "
            "recalibrate after swapping a syringe."
        )
    )
    _calibrate_actions = parser_calibrate.add_subparsers(dest="action", required=True)
    _calibrate_start = _calibrate_actions.add_parser(
        "start", help="Begin a session (needs homing, a tip on, and water loaded)"
    )
    _calibrate_start.add_argument("source", help="Location to aspirate water from")
    _calibrate_start.add_argument(
        "dest", help="Location to dispense into (the vessel on the balance)"
    )
    _calibrate_start.add_argument(
        "--volumes",
        dest="volumes_ul",
        type=finite_float,
        nargs="+",
        default=None,
        help="Target volumes in uL (default: 10/30/50/70/90%% of usable capacity)",
    )
    _calibrate_actions.add_parser("dispense", help="Dispense the next target volume")
    _calibrate_record = _calibrate_actions.add_parser(
        "record", help="Record the weighed mass of the last dispense"
    )
    _calibrate_record.add_argument(
        "mass_g", type=finite_float, help="Measured mass in grams"
    )
    _calibrate_actions.add_parser("status", help="Show the session's progress")
    _calibrate_actions.add_parser(
        "preview", help="Show the fitted line against the current curve"
    )
    _calibrate_actions.add_parser("commit", help="Save the fitted curve and end")
    _calibrate_actions.add_parser("abort", help="Discard the session")

    # -----------------------------------------------------------------------
    # WebSocket / networking
    # -----------------------------------------------------------------------

    parser_send: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Send a JSON-RPC request and await a response."
    )
    parser_send.add_argument("method", help="JSON-RPC method to call")
    parser_send.add_argument(
        "params",
        nargs="?",
        default=None,
        help="Optional JSON string of parameters",
    )

    parser_notify: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Send a JSON-RPC notification (fire-and-forget)."
    )
    parser_notify.add_argument("method", help="JSON-RPC method to notify")
    parser_notify.add_argument(
        "params",
        nargs="?",
        default=None,
        help="Optional JSON string of parameters",
    )

    parser_upload: Cmd2ArgumentParser = Cmd2ArgumentParser(
        description="Upload a G-code file to the pipette server."
    )
    parser_upload.add_argument("file_name", help="Name to assign on the server")
    parser_upload.add_argument(
        "file_path", type=Path, help="Local path to the G-code file"
    )
