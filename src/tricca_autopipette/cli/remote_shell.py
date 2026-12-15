"""Thin interactive client shell that talks to the `tapd` control daemon.

This owns no `AutoPipette` and no *Moonraker-connected* `WebSocketClient`
of its own — it does own a `WebSocketClient` pointed at the daemon's
control plane, but all domain logic, config loading, and the actual
Moonraker connection live in the daemon's `AutoPipetteService` (see
`tricca_autopipette.daemon`). There is no `CommandSet` here (unlike the
standalone `TriccaAutoPipetteShell` this shell replaced with full parity —
see issue #39) and no `shell.exec` escape hatch either — every `do_*` is a
distinct, hand-written method with
a real docstring, thin enough to be a few lines: parse args (via
`@with_argparser`/a bare `Statement`), build a `ControlRequests` request,
and dispatch it through `_call_and_print`/`_send`. Commands were briefly
generated from a declarative table instead, but that made `help -v`'s
one-line summaries (and, for the handful of no-argument commands, `help
<cmd>` too) show a generic templated string rather than real text — cmd2
renders full detail from a command's `Cmd2ArgumentParser` description only
for `help <cmd>` on argparse-backed commands; every other help surface
reads the `do_*` function's own docstring directly. Hand-writing each
method costs a few dozen near-duplicate lines but keeps every command's
help genuinely useful, matching the hand-written commands (`do_run`,
`do_cancel`, ...) that were never generated in the first place. An
unrecognized command falls through to cmd2's own default "unknown
command" handling.
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Literal, cast

from cmd2 import Cmd, Statement, with_argparser

from tricca_autopipette.cli.report_tables import (
    build_calibration_table,
    build_drawer_status_table,
    build_endstops_table,
    build_liquids_table,
    build_locations_table,
    build_outputs_table,
    build_plates_table,
    build_system_table,
    build_tipbox_map,
    plunger_status_line,
)
from tricca_autopipette.commands.tap_cmd_parsers import (
    AspirateArgs,
    CalibrateStartArgs,
    ChangeTipArgs,
    CoorArgs,
    DelLocArgs,
    DispenseArgs,
    GcodePrintArgs,
    HomeArgs,
    LoadLocationsArgs,
    LsArgs,
    MoveArgs,
    MoveLocArgs,
    MoveRelArgs,
    NotifyArgs,
    PipetteArgs,
    PlateArgs,
    PlateMoveArgs,
    PlateShakeArgs,
    PlungerJogArgs,
    ResetPlateArgs,
    ResetTipsArgs,
    SeeCalibrationArgs,
    SendArgs,
    SetArgs,
    SetTipsArgs,
    TAPCmdParsers,
    TipsArgs,
    TriggerArgs,
    UnloadLocationsArgs,
    UploadArgs,
    VolToMmArgs,
    WaitArgs,
    args_from_namespace,
)
from tricca_autopipette.daemon.control_requests import ControlRequests
from tricca_autopipette.moonraker.websocket_client import WebSocketClient, as_dict
from tricca_autopipette.resources.string_constants import TAP_CLR_BANNER

logger = logging.getLogger(__name__)

#: Seconds to wait for `branch list`: tapd runs `tap-branch --list`, which
#: gives up on the network after 30 s (issue #329).
_BRANCH_TIMEOUT = 45.0

WEBSOCKET_TIMEOUT_SECONDS = 10


def _run_message(status: dict[str, Any]) -> str:
    """A run status's message, naming its protocol (issue #275).

    Args:
        status: A ``run.*`` reply or ``notify_run_status`` push.

    Returns:
        The message, with `` (<filename>)`` added unless it already names it.
    """
    message = str(status.get("message", ""))
    filename = status.get("filename")
    if filename and filename not in message:
        return f"{message} ({filename})"
    return message


class RemoteTapShell(Cmd):
    """Interactive shell that proxies commands to a running `tapd` daemon.

    Attributes:
        control_uri: WebSocket URI of the daemon's control plane.
        requests: Pure-function builder for control-plane JSON-RPC requests.
        client: WebSocket client connected to the daemon's control plane.
    """

    def __init__(self, control_uri: str) -> None:
        """Initialize the remote shell.

        Args:
            control_uri: WebSocket URI of the daemon's control plane, e.g.
                "ws://127.0.0.1:8765/control".
        """
        super().__init__(allow_cli_args=False)
        self.intro = ""
        self.prompt = "tap >> "
        self.control_uri = control_uri
        self.requests = ControlRequests()
        self.client = WebSocketClient(control_uri)
        self.client.register_handler("notify_run_status", self._on_run_status)
        # The run line last alerted, so a push that changes nothing about
        # the run (every immediate job ends in one) stays quiet.
        self._last_run_alert: tuple[Any, Any] | None = None
        self._last_job: dict[str, Any] = {}
        # Klippy's last state (issue #258); "ready" so startup stays quiet.
        self._last_klippy_state: Any = "ready"
        # Safeties last reported off (issue #309); none so startup stays quiet.
        self._last_safeties_off: Any = []

    # ==================== lifecycle ====================

    def preloop(self) -> None:
        """Show the splash banner, then connect to the daemon's control plane."""
        self.poutput("\033c", end="")
        self.poutput(TAP_CLR_BANNER, markup=True)
        self.poutput(f"Connecting to tapd at {self.control_uri}...")
        self.client.start()
        if not self.client.wait_for_connection(timeout=WEBSOCKET_TIMEOUT_SECONDS):
            self.perror(
                "Failed to connect to tapd. Is the daemon running? "
                "(see `tapd`/systemd/tapd.service)"
            )
        else:
            self.poutput("Connected.")
            # One-time identity so the daemon's RPC log can attribute
            # subsequent calls on this connection to "tap" (issue #53) --
            # an audit-trail label, not access control, so a failure here
            # is logged rather than treated as fatal to the shell.
            try:
                self.client.send_jsonrpc(self.requests.identify("tap"))
            except RuntimeError:
                logger.warning("Failed to identify this connection to tapd.")
            self._print_pipette_status()

    def postloop(self) -> None:
        """Disconnect from the daemon's control plane on exit."""
        self.poutput("Disconnecting...")
        self.client.stop()

    # ==================== notification handlers ====================

    def _on_run_status(self, params: Any) -> None:  # ruff:ignore[any-type]
        """Show a live run-status update without disrupting the prompt.

        Also shows a failed ``last_job`` (an immediate job, e.g. ``home all``,
        that Klipper ended in ``error``/``cancelled``) with Klipper's message,
        Klippy leaving or regaining ``ready`` (``klippy_state``), and a
        safety turned off or back on (``safeties_off``).

        Args:
            params: `{"status", "message", "run_id", "filename", "last_job",
                ...}` as sent by `AutoPipetteService._broadcast_status`.
        """
        notification = as_dict(params)
        if not notification:
            return
        status = notification.get("status")
        message = _run_message(notification)
        if (status, message) != self._last_run_alert:
            self._last_run_alert = (status, message)
            self.add_alert(msg=f"[run:{status}] {message}")
        klippy = notification.get("klippy_state")
        if klippy is not None and klippy != self._last_klippy_state:
            self._last_klippy_state = klippy
            reason = notification.get("klippy_message") or ""
            self.add_alert(msg=f"[klipper:{klippy}] {reason}".rstrip())
        off = notification.get("safeties_off")
        if off is not None and off != self._last_safeties_off:
            self._last_safeties_off = off
            text = f"OFF: {', '.join(off)}" if off else "all on"
            self.add_alert(msg=f"[safety] {text}")
        job = as_dict(notification.get("last_job"))
        if job == self._last_job:
            return
        self._last_job = job
        if job and job.get("state") != "completed":
            self.add_alert(
                msg=f"[job] {job.get('filename')} {job.get('state')}: "
                f"{job.get('message')}"
            )

    # ==================== movement ====================

    def do_init(self, _: Statement) -> None:
        """Initialise the pipette: set coordinate system, speed, and home all motors.

        Runs once after connecting, before any other command. ``home all``
        is an alias for this.
        """
        self._call_and_print(self.requests.init())

    @with_argparser(TAPCmdParsers.parser_home)  # type: ignore[arg-type]
    def do_home(self, args: HomeArgs) -> None:
        """Home one or more motors on the pipette."""
        self._call_and_print(self.requests.home(args_from_namespace(HomeArgs, args)))

    @with_argparser(TAPCmdParsers.parser_move)  # type: ignore[arg-type]
    def do_move(self, args: MoveArgs) -> None:
        """Move to absolute XYZ coordinates; '-' leaves an axis where it is."""
        self._call_and_print(self.requests.move(args_from_namespace(MoveArgs, args)))

    @with_argparser(TAPCmdParsers.parser_move_loc)  # type: ignore[arg-type]
    def do_move_loc(self, args: MoveLocArgs) -> None:
        """Move to a named location."""
        self._call_and_print(
            self.requests.move_loc(args_from_namespace(MoveLocArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_move_rel)  # type: ignore[arg-type]
    def do_move_rel(self, args: MoveRelArgs) -> None:
        """Move relative to the current position."""
        self._call_and_print(
            self.requests.move_rel(args_from_namespace(MoveRelArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_plate_move)  # type: ignore[arg-type]
    def do_plate_move(self, args: PlateMoveArgs) -> None:
        """Move a plate drawer to a named stop or a position in mm."""
        self._call_and_print(
            self.requests.plate_move(args_from_namespace(PlateMoveArgs, args))
        )

    def do_plates_out(self, _: Statement) -> None:
        """Move every plate drawer out. Needs Z and every plate homed."""
        self._call_and_print(self.requests.plates_out())

    @with_argparser(TAPCmdParsers.parser_plate_shake)  # type: ignore[arg-type]
    def do_plate_shake(self, args: PlateShakeArgs) -> None:
        """Mix by shaking a plate drawer in a sinusoid about its middle."""
        self._call_and_print(
            self.requests.plate_shake(args_from_namespace(PlateShakeArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_plunger_jog)  # type: ignore[arg-type]
    def do_plunger_jog(self, args: PlungerJogArgs) -> None:
        """Move the plunger by a volume in μL (positive aspirates)."""
        self._call_and_print(
            self.requests.plunger_jog(args_from_namespace(PlungerJogArgs, args))
        )

    def do_plates(self, _: Statement) -> None:
        """Show each plate drawer, then the plunger: homed, position, limits."""
        response = self._send(self.requests.plates())
        if response is None:
            return
        data = self._result_data(response) or {}
        rows: list[dict[str, Any]] = data.get("plates") or []
        plunger: dict[str, Any] | None = data.get("plunger")
        if rows:
            self.poutput(build_drawer_status_table(rows))
        if plunger is not None:
            self.poutput(plunger_status_line(plunger))
        if not rows and plunger is None:  # "not configured"
            self.poutput(str(as_dict(response.get("result")).get("message", "")))

    # ==================== pipette ====================

    @with_argparser(TAPCmdParsers.parser_aspirate)  # type: ignore[arg-type]
    def do_aspirate(self, args: AspirateArgs) -> None:
        """Aspirate liquid from a source location."""
        self._call_and_print(
            self.requests.aspirate(args_from_namespace(AspirateArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_dispense)  # type: ignore[arg-type]
    def do_dispense(self, args: DispenseArgs) -> None:
        """Dispense liquid to a destination location."""
        self._call_and_print(
            self.requests.dispense(args_from_namespace(DispenseArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_pipette)  # type: ignore[arg-type]
    def do_pipette(self, args: PipetteArgs) -> None:
        """Transfer liquid from source to destination."""
        self._call_and_print(
            self.requests.transfer(args_from_namespace(PipetteArgs, args))
        )

    def do_next_tip(self, _: Statement) -> None:
        """Pick up the next available tip from the tipbox."""
        self._call_and_print(self.requests.next_tip())

    def do_eject_tip(self, _: Statement) -> None:
        """Eject the current tip in place, without moving to waste.

        Use ``dispose_tip`` for normal tip disposal during a protocol.
        """
        self._call_and_print(self.requests.eject_tip())

    def do_dispose_tip(self, _: Statement) -> None:
        """Move to the waste container and eject the current tip."""
        self._call_and_print(self.requests.dispose_tip())

    @with_argparser(TAPCmdParsers.parser_change_tip)  # type: ignore[arg-type]
    def do_change_tip(self, args: ChangeTipArgs) -> None:
        """Put away the current tip and pick up a fresh one."""
        self._call_and_print(
            self.requests.change_tip(args_from_namespace(ChangeTipArgs, args))
        )

    # ==================== configuration & locations ====================

    @with_argparser(TAPCmdParsers.parser_set)  # type: ignore[arg-type]
    def do_set(self, args: SetArgs) -> None:
        """Set a configuration variable to a new value."""
        self._call_and_print(self.requests.set(args_from_namespace(SetArgs, args)))

    @with_argparser(TAPCmdParsers.parser_coor)  # type: ignore[arg-type]
    def do_coor(self, args: CoorArgs) -> None:
        """Define a named coordinate location."""
        self._call_and_print(self.requests.coor(args_from_namespace(CoorArgs, args)))

    @with_argparser(TAPCmdParsers.parser_plate)  # type: ignore[arg-type]
    def do_plate(self, args: PlateArgs) -> None:
        """Define a plate at a named location."""
        self._call_and_print(self.requests.plate(args_from_namespace(PlateArgs, args)))

    @with_argparser(TAPCmdParsers.parser_reset_dip)  # type: ignore[arg-type]
    def do_reset_dip(self, args: ResetPlateArgs) -> None:
        """Reset a plate's cylinder dip tracker to dip_top (e.g. after a top-up)."""
        self._call_and_print(
            self.requests.reset_dip(args_from_namespace(ResetPlateArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_reset_plate)  # type: ignore[arg-type]
    def do_reset_plate(self, args: ResetPlateArgs) -> None:
        """Reset a plate's current position to the origin well."""
        self._call_and_print(
            self.requests.reset_plate(args_from_namespace(ResetPlateArgs, args))
        )

    def do_reset_plates(self, _: Statement) -> None:
        """Reset every plate's current position back to its origin well."""
        self._call_and_print(self.requests.reset_plates())

    @with_argparser(TAPCmdParsers.parser_del_loc)  # type: ignore[arg-type]
    def do_del_loc(self, args: DelLocArgs) -> None:
        """Delete a named location or plate."""
        self._call_and_print(
            self.requests.del_loc(args_from_namespace(DelLocArgs, args))
        )

    def do_clear_locs(self, _: Statement) -> None:
        """Delete all locations and plates.

        Cannot be undone without reloading from a file.
        """
        self._call_and_print(self.requests.clear_locs())

    def do_switch_liquid(self, statement: Statement) -> None:
        """Switch to a different liquid profile: switch_liquid <name>."""
        liquid_name = statement.arg_list[0] if statement.arg_list else None
        if not liquid_name:
            self.perror("Usage: switch_liquid <liquid_name>")
            return
        self._call_and_print(self.requests.switch_liquid(liquid_name))

    def do_load_liquid(self, statement: Statement) -> None:
        """Load a new liquid profile from a JSON file: load_liquid <filename>."""
        filename = statement.arg_list[0] if statement.arg_list else None
        if not filename:
            self.perror("Usage: load_liquid <filename.json>")
            return
        self._call_and_print(self.requests.load_liquid(filename))

    def do_unload_liquid(self, statement: Statement) -> None:
        """Unload a liquid profile (its file is kept): unload_liquid <name>."""
        liquid_name = statement.arg_list[0] if statement.arg_list else None
        if not liquid_name:
            self.perror("Usage: unload_liquid <liquid_name>")
            return
        self._call_and_print(self.requests.unload_liquid(liquid_name))

    def do_safety(self, statement: Statement) -> None:
        """Turn a safety off for maintenance, or on: safety <name> on|off.

        ``descent_check`` is Klipper's I2 descent interlock, ``drawer_check``
        the drawer-stop check, ``z_max`` the Z travel bound,
        ``xy_travel_height`` the raise to ``travel_z`` before ``move``/
        ``move_loc`` and the refusal of an XY ``move_rel`` below it,
        ``plate_raise`` the raise to ``z_safe`` before a plate move and
        Klipper's tip-height checks on plate moves and homing (I1/I4).
        Runtime only (a ``tapd`` restart, or a Klipper restart for
        ``descent_check``/``plate_raise``, turns it back on); ``run`` is
        refused while any is off.
        """
        args = statement.arg_list
        if len(args) != 2 or args[1] not in {"on", "off"}:
            self.perror(
                "Usage: safety <descent_check|drawer_check|plate_raise|z_max|"
                "xy_travel_height> on|off"
            )
            return
        self._call_and_print(self.requests.set_safety(args[0], args[1] == "on"))

    def do_load_pipette(self, statement: Statement) -> None:
        """Make a pipette profile active, live: load_pipette <filename>.

        Invalidates homing: run ``init`` before moving again.
        """
        filename = statement.arg_list[0] if statement.arg_list else None
        if not filename:
            self.perror("Usage: load_pipette <filename.json>")
            return
        self._call_and_print(self.requests.load_pipette(filename))

    def do_switch_system(self, statement: Statement) -> None:
        """Switch the active system profile, live: switch_system <filename>.

        Re-points ``system/active.json`` and invalidates homing: run ``init``
        before moving again.
        """
        filename = statement.arg_list[0] if statement.arg_list else None
        if not filename:
            self.perror("Usage: switch_system <filename.json>")
            return
        self._call_and_print(self.requests.switch_system(filename))

    def do_save_locations(self, statement: Statement) -> None:
        """Save current locations to a JSON file: save_locations [filename]."""
        filename = (
            statement.arg_list[0] if statement.arg_list else "custom_locations.json"
        )
        self._call_and_print(self.requests.save_locations(filename))

    def do_set_config(self, statement: Statement) -> None:
        """Set one config value, saved locally: set_config <cat> <file> <key> <value>.

        ``<key>`` is a dotted path (``syringe.max_volume_ul``, ``plates.0.x``).
        ``<value>`` is parsed as JSON (``1.2``, ``true``, ``null``,
        ``[1, 2]``); anything that isn't JSON is taken as a plain string.
        """
        args = statement.arg_list
        if len(args) < 4:
            self.perror("Usage: set_config <category> <filename> <key_path> <value>")
            return
        category, filename, key_path = args[:3]
        text = " ".join(args[3:])
        try:
            value: object = json.loads(text)
        except json.JSONDecodeError:
            value = text
        self._call_and_print(
            self.requests.set_config_value(category, filename, key_path, value)
        )

    def do_settings(self, _: Statement) -> None:
        """List editable settings, each with the set_config command that changes it.

        High-risk (pipette, gantry) fields show their allowed range; a
        ``set_config`` outside it is refused.
        """
        data = self._result_data(self._send(self.requests.settings()))
        if data is None:
            return
        self.poutput(f"System profile: {data.get('system_profile')}")
        sections: list[tuple[str, list[dict[str, Any]]]] = [
            (f"Pipette {data['pipette']['name']}", data["pipette"]["fields"]),
            ("Gantry", data["gantry"]["fields"]),
        ]
        sections += [
            (f"Liquid {row['name']}", row["fields"])
            for row in data["liquids"]["loaded"]
        ]
        for title, fields in sections:
            self.poutput(f"\n{title}:")
            for f in fields:
                bounds = (
                    f"  [{f['min']:g}..{f['max']:g}]" if f["min"] is not None else ""
                )
                self.poutput(
                    f"  {f['key']} = {f['value']}{bounds}    "
                    f"set_config {f['category']} {f['filename']} {f['key_path']}"
                )

    @with_argparser(TAPCmdParsers.parser_load_locations)  # type: ignore[arg-type]
    def do_load_locations(self, args: LoadLocationsArgs) -> None:
        """Load locations from a file, adding to the deck by default."""
        self._call_and_print(
            self.requests.load_locations(args_from_namespace(LoadLocationsArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_unload_locations)  # type: ignore[arg-type]
    def do_unload_locations(self, args: UnloadLocationsArgs) -> None:
        """Unload a single location from the deck by name."""
        self._call_and_print(
            self.requests.unload_locations(
                args_from_namespace(UnloadLocationsArgs, args)
            )
        )

    @with_argparser(TAPCmdParsers.parser_tips)  # type: ignore[arg-type]
    def do_tips(self, args: TipsArgs) -> None:
        """Show tip availability per tipbox, as an ASCII map."""
        response = self._send(self.requests.tips(args_from_namespace(TipsArgs, args)))
        data = self._result_data(response)
        if data is None:
            return

        boxes: list[dict[str, Any]] = data.get("boxes") or []
        if not boxes:
            self.poutput("No tipboxes are loaded.")
            return

        persisted: dict[str, Any] = data.get("persisted") or {}
        for box in boxes:
            self.poutput(build_tipbox_map(box, persisted.get(box["name"])))

    @with_argparser(TAPCmdParsers.parser_reset_tips)  # type: ignore[arg-type]
    def do_reset_tips(self, args: ResetTipsArgs) -> None:
        """Mark a tipbox as full, after physically reloading it."""
        self._call_and_print(
            self.requests.reset_tips(args_from_namespace(ResetTipsArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_disable_tipbox)  # type: ignore[arg-type]
    def do_disable_tipbox(self, args: ResetTipsArgs) -> None:
        """Stop drawing tips from a box, keeping its place and tip state."""
        self._call_and_print(
            self.requests.disable_tipbox(args_from_namespace(ResetTipsArgs, args))
        )

    @with_argparser(TAPCmdParsers.parser_enable_tipbox)  # type: ignore[arg-type]
    def do_enable_tipbox(self, args: ResetTipsArgs) -> None:
        """Draw tips from a disabled box again."""
        self._call_and_print(
            self.requests.enable_tipbox(args_from_namespace(ResetTipsArgs, args))
        )

    def do_reset_tips_all(self, _: Statement) -> None:
        """Mark every loaded tipbox as full, after physically reloading them."""
        self._call_and_print(self.requests.reset_tips_all())

    @with_argparser(TAPCmdParsers.parser_set_tips)  # type: ignore[arg-type]
    def do_set_tips(self, args: SetTipsArgs) -> None:
        """Declare which tip positions of a box are consumed (or available)."""
        self._call_and_print(
            self.requests.set_tips(args_from_namespace(SetTipsArgs, args))
        )

    # ==================== protocol / run lifecycle ====================

    def do_run(self, arg: Statement) -> None:
        """Start a protocol run: run <filename>."""
        filename = arg.args.strip()
        if not filename:
            self.perror("Usage: run <filename>")
            return
        self._call_and_print(self.requests.run_start(filename))

    def do_run_status(self, _: Statement) -> None:
        """Report the active run's current status."""
        self._call_and_print(self.requests.run_status())

    def do_validate(self, arg: Statement) -> None:
        """Dry-run validate a protocol file without executing it: validate <file>."""
        filename = arg.args.strip()
        if not filename:
            self.perror("Usage: validate <filename>")
            return
        response = self._send(self.requests.run_validate(filename))
        if response is None:
            return
        result = as_dict(response.get("result"))
        data = as_dict(result.get("data"))
        if data.get("description"):
            self.poutput(str(data["description"]))
        self.poutput(str(result.get("message", "")))
        findings: list[Any] = data.get("findings") or []
        for finding in findings:
            f = as_dict(finding)
            self.poutput(
                f"  line {f.get('line_number')} [{f.get('severity')}] "
                f"{f.get('command')}: {f.get('message')}"
            )
        for box, count in as_dict(data.get("tips")).items():
            c = as_dict(count)
            needed, left = c.get("needed"), c.get("left")
            self.poutput(f"  tips: {box} needs {needed} of {left} left")

    def do_cancel(self, _: Statement) -> None:
        """Cancel the active run."""
        self._call_and_print(self.requests.run_cancel())

    def do_pause(self, _: Statement) -> None:
        """Pause the active run."""
        self._call_and_print(self.requests.run_pause())

    def do_resume(self, _: Statement) -> None:
        """Resume the active run."""
        self._call_and_print(self.requests.run_resume())

    def do_stop(self, _: Statement) -> None:
        """Send an emergency stop to the pipette."""
        self._call_and_print(self.requests.run_stop())

    def do_protocols(self, _: Statement) -> None:
        """List protocol files available to run."""
        response = self._send(self.requests.protocols_list())
        if response is None:
            return
        # {"protocols": [{"name": stem, "filename": name}, ...]} -- a plain
        # dict, not the CommandResult "data" envelope _result_data expects.
        protocols: list[dict[str, Any]] = (
            as_dict(response.get("result")).get("protocols") or []
        )
        if not protocols:
            self.poutput("No protocol files found.")
            return
        for protocol in protocols:
            self.poutput(str(as_dict(protocol).get("filename", "")))

    # ==================== utility ====================

    @with_argparser(TAPCmdParsers.parser_wait)  # type: ignore[arg-type]
    def do_wait(self, args: WaitArgs) -> None:
        """Insert a timed pause into the G-code output."""
        self._call_and_print(self.requests.wait(args_from_namespace(WaitArgs, args)))

    @with_argparser(TAPCmdParsers.parser_trigger)  # type: ignore[arg-type]
    def do_trigger(self, args: TriggerArgs) -> None:
        """Set a Klipper output pin on/off, or a fan on/off/0 to 1.

        Names are those `outputs` lists, or a ``trigger_pins`` alias.
        """
        self._call_and_print(
            self.requests.trigger(args_from_namespace(TriggerArgs, args))
        )

    def do_outputs(self, _: Statement) -> None:
        """List Klipper's named output pins and fans with their live state."""
        response = self._send(self.requests.outputs())
        if response is None:
            return
        rows: list[dict[str, Any]] = (self._result_data(response) or {}).get(
            "outputs"
        ) or []
        if rows:
            self.poutput(build_outputs_table(rows))
        else:
            self.poutput(str(as_dict(response.get("result")).get("message", "")))

    @with_argparser(TAPCmdParsers.parser_gcode_print)  # type: ignore[arg-type]
    def do_gcode_print(self, args: GcodePrintArgs) -> None:
        """Send a message to be displayed on the pipette screen."""
        self._call_and_print(
            self.requests.gcode_print(args_from_namespace(GcodePrintArgs, args))
        )

    def do_webcam(self, _: Statement) -> None:
        """Print the webcam stream URL for this pipette."""
        self._call_and_print(self.requests.webcam_url())

    def do_branch(self, statement: Statement) -> None:
        """Show or switch which build of this app the rig runs (issue #329).

        Usage: branch | branch list | branch <name> | branch pinned

        `branch` shows the running build and the last switch's outcome;
        `list` lists the source repository's branches; `<name>` switches to
        that branch and `pinned` back to the pinned build, both in the
        background: tapd restarts, and this shell reconnects. Runs the rig's
        `tap-branch`, which refuses during a protocol. A branch named
        `list` or `pinned` needs `tap-branch` itself. Listing and switching
        need developer mode, turned on by tapping the kiosk's build line in
        Settings seven times (issue #330); `pinned` always works.
        """
        arg = statement.args.strip()
        if arg == "list":
            self._print_branches()
        elif arg == "pinned":
            self._call_and_print(self.requests.build_pinned())
        elif arg:
            self._call_and_print(self.requests.build_switch(arg))
        else:
            self._print_build_status()

    def do_developer_mode_off(self, _: Statement) -> None:
        """Turn developer mode off, hiding the branch switch (issue #330).

        Only the kiosk turns it back on: tap its build line in Settings
        seven times.
        """
        self._call_and_print(self.requests.developer_mode_off())

    def _print_build_status(self) -> None:
        """Print the running build and the last detached switch, if any."""
        response = self._send(self.requests.build_status())
        if response is None:
            return
        result = as_dict(response.get("result"))
        data = as_dict(result.get("data"))
        self.poutput(str(result.get("message", "")))
        self.poutput(f"Developer mode: {'on' if data.get('developer_mode') else 'off'}")
        last = as_dict(data.get("last_result"))
        if last:
            outcome = "ok" if last.get("ok") else "failed"
            self.poutput(f"Last switch ({last.get('finished')}): {outcome}")
            self.poutput(f"  {last.get('message', '')}")

    def _print_branches(self) -> None:
        """Print the source repository's branches with short hashes."""
        response = self._send(self.requests.build_branches(), timeout=_BRANCH_TIMEOUT)
        if response is None:
            return
        result = as_dict(response.get("result"))
        if not result.get("ok"):
            self.poutput(str(result.get("message", "")))
            return
        branches: list[dict[str, str]] = (
            as_dict(result.get("data")).get("branches") or []
        )
        for branch in branches:
            self.poutput(f"{branch['name']}  {branch['rev'][:7]}")

    def do_firmware_restart(self, _: Statement) -> None:
        """Restart Klipper's firmware, e.g. after an emergency stop. Home after."""
        self._call_and_print(self.requests.firmware_restart())

    @with_argparser(TAPCmdParsers.parser_vol_to_mm)  # type: ignore[arg-type]
    def do_vol_to_mm(self, args: VolToMmArgs) -> None:
        """Convert a volume in μL to plunger travel in mm."""
        self._call_and_print(
            self.requests.vol_to_mm(args_from_namespace(VolToMmArgs, args))
        )

    def do_mm_to_vol(self, statement: Statement) -> None:
        """Convert plunger travel in mm back to volume in μL.

        Usage: mm_to_vol <travel_mm>
        """
        arg = statement.arg_list[0] if statement.arg_list else ""
        if not arg.strip():
            self.perror("Usage: mm_to_vol <travel_mm>")
            return
        try:
            travel_mm = float(arg.strip())
        except ValueError:
            self.perror(f"Invalid travel value: '{arg.strip()}'. Must be a number.")
            return
        self._call_and_print(self.requests.mm_to_vol(travel_mm))

    # ==================== WebSocket / daemon diagnostics ====================

    def do_ws_status(self, _: Statement) -> None:
        """Show the daemon's own Moonraker connection status."""
        response = self._send(self.requests.ws_status())
        if response is None:
            return
        result = as_dict(response.get("result"))
        data = as_dict(result.get("data"))
        if "queued_messages" not in data:
            # No Moonraker client configured at all (`tapd --no-connect`) --
            # only the configured URI is known, not live connection details.
            self.poutput(result.get("message", ""))
            if data.get("uri"):
                self.poutput(f"Configured server: {data['uri']}")
            return
        self.poutput("Connected" if data.get("connected") else "Disconnected")
        self.poutput(f"Server: {data.get('uri')}")
        self.poutput(f"Queued messages: {data.get('queued_messages')}")
        self.poutput(f"Handlers: {', '.join(data.get('handlers') or []) or '(none)'}")
        self.poutput(f"Pending requests: {data.get('pending_requests')}")

    def do_ping(self, _: Statement) -> None:
        """Ping Moonraker directly and measure round-trip time."""
        self._call_and_print(self.requests.ws_ping())

    def do_daemon_ping(self, _: Statement) -> None:
        """Check daemon/Moonraker connectivity, without round-trip timing.

        A simpler health check than ``ping``, which pings Moonraker
        directly and measures round-trip time.
        """
        response = self._send(self.requests.daemon_ping())
        if response is None:
            return
        # {"connected_to_moonraker": bool} -- a plain dict, not the
        # CommandResult "data" envelope _result_data expects.
        connected = as_dict(response.get("result")).get("connected_to_moonraker")
        self.poutput(
            "Connected to Moonraker" if connected else "Not connected to Moonraker"
        )

    def do_query_endstops(self, _: Statement) -> None:
        """Query live endstop trigger state from Klipper.

        Nearly identical to Klipper's own ``QUERY_ENDSTOPS``, but via
        Moonraker's structured ``printer.query_endstops.status`` RPC.
        Shows every endstop Klipper reports (each axis, and the pipette's
        ``MANUAL_STEPPER`` endstop), using Klipper's own "open"/"TRIGGERED"
        wording. Works before homing.
        """
        response = self._send(self.requests.ws_query_endstops())
        data = self._result_data(response)
        if data is None:
            return
        endstops: dict[str, str] = data.get("endstops") or {}
        if not endstops:
            self.poutput("No endstops reported.")
            return
        self.poutput(build_endstops_table(endstops))

    def do_clients(self, _: Statement) -> None:
        """List control-plane clients currently connected to the daemon."""
        response = self._send(self.requests.clients())
        if response is None:
            return
        clients: list[Any] = as_dict(response.get("result")).get("clients") or []
        if not clients:
            self.poutput("(no clients connected)")
            return
        for client in clients:
            self.poutput(str(as_dict(client).get("client_type", "unknown")))

    @with_argparser(TAPCmdParsers.parser_send)  # type: ignore[arg-type]
    def do_send(self, args: SendArgs) -> None:
        """Send a JSON-RPC request to Moonraker and await a response."""
        params = self._parse_json_params(args.params)
        if params is False:
            return
        response = self._send(self.requests.ws_send(args.method, params))
        if response is None:
            return
        data = as_dict(as_dict(response.get("result")).get("data"))
        self.poutput(json.dumps(data.get("response"), indent=2))

    @with_argparser(TAPCmdParsers.parser_notify)  # type: ignore[arg-type]
    def do_notify(self, args: NotifyArgs) -> None:
        """Send a fire-and-forget JSON-RPC notification to Moonraker."""
        params = self._parse_json_params(args.params)
        if params is False:
            return
        self._call_and_print(self.requests.ws_notify(args.method, params))

    def do_subscribe(self, arg: str) -> None:
        """Subscribe to a raw Moonraker notification method: subscribe <method>."""
        method = arg.strip()
        if not method:
            self.perror("Usage: subscribe <method>")
            return
        self._call_and_print(self.requests.ws_subscribe(method))

    def do_unsubscribe(self, arg: str) -> None:
        """Unsubscribe from a raw Moonraker notification method.

        Usage: unsubscribe <method>
        """
        method = arg.strip()
        if not method:
            self.perror("Usage: unsubscribe <method>")
            return
        self._call_and_print(self.requests.ws_unsubscribe(method))

    @with_argparser(TAPCmdParsers.parser_upload)  # type: ignore[arg-type]
    def do_upload(self, args: UploadArgs) -> None:
        """Upload a G-code file (local to the daemon's machine) to the pipette."""
        self._call_and_print(
            self.requests.ws_upload(args.file_name, str(args.file_path))
        )

    def do_read(self, _: Statement) -> None:
        """Read and display the next message from the WebSocket queue."""
        self._call_and_print(self.requests.ws_read())

    def do_read_all(self, _: Statement) -> None:
        """Read and display all messages from the WebSocket queue."""
        self._call_and_print(self.requests.ws_read_all())

    def do_clear_queue(self, _: Statement) -> None:
        """Discard all messages from the WebSocket queue."""
        self._call_and_print(self.requests.ws_clear_queue())

    def do_reconnect(self, _: Statement) -> None:
        """Reconnect the daemon's WebSocket connection to Moonraker."""
        self._call_and_print(self.requests.ws_reconnect())
        self._print_pipette_status()

    # ==================== reporting ====================

    @with_argparser(TAPCmdParsers.parser_ls)  # type: ignore[arg-type]
    def do_ls(self, args: LsArgs) -> None:
        """List configuration state by category: ls <locs|plates|liquids|system>."""
        var = args.var.lower()
        if var in ("locs", "locations"):
            response = self._send(self.requests.list_locations())
            data = self._result_data(response)
            if data is not None:
                rows: list[dict[str, Any]] = data.get("locations") or []
                self.poutput(
                    build_locations_table(rows) if rows else "No locations defined."
                )
        elif var == "plates":
            response = self._send(self.requests.list_plates())
            data = self._result_data(response)
            if data is not None:
                rows: list[dict[str, Any]] = data.get("plates") or []
                self.poutput(build_plates_table(rows) if rows else "No plates defined.")
        elif var == "liquids":
            self._print_liquids()
        elif var in ("system", "config"):
            response = self._send(self.requests.system_summary())
            data = self._result_data(response)
            if data is not None:
                self.poutput(build_system_table(data))
        else:
            self.perror(
                f"Unknown category '{var}'. Valid: locs, plates, liquids, system"
            )

    def do_list_liquids(self, _: Statement) -> None:
        """List all loaded liquid profiles."""
        self._print_liquids()

    @with_argparser(TAPCmdParsers.parser_see_calibration)  # type: ignore[arg-type]
    def do_see_calibration(self, args: SeeCalibrationArgs) -> None:
        """Show a liquid's calibration curve and its fitted line.

        Usage: see_calibration [liquid]

        Displays the (volume, plunger-travel) points a liquid's motion is
        actually fit from -- the liquid's own override if it has one,
        otherwise the pipette's base curve -- plus the resulting linear
        equation ``travel_mm = A * volume_ul + B``.
        """
        response = self._send(
            self.requests.see_calibration(args_from_namespace(SeeCalibrationArgs, args))
        )
        if response is None:
            return
        result = as_dict(response.get("result"))
        data = as_dict(result.get("data"))

        volumes_ul: list[float] = data.get("volumes_ul") or []
        travel_mm: list[float] = data.get("travel_mm") or []
        if not volumes_ul:
            self.poutput(result.get("message", ""))
            return

        self.poutput(f"{data.get('liquid')} ({data.get('source')})")
        self.poutput(build_calibration_table(volumes_ul, travel_mm))
        self.poutput(
            f"travel_mm = {data.get('slope'):.6f} * volume_ul "
            f"+ {data.get('intercept'):.6f}"
        )

    @with_argparser(TAPCmdParsers.parser_calibrate)  # type: ignore[arg-type]
    def do_calibrate(self, args: argparse.Namespace) -> None:
        """Calibrate the active pipette against water, by weight.

        Usage: calibrate start <source> <dest> [--volumes V ...] |
        dispense | record <mass_g> | status | preview | commit | abort

        Saved per pipette filename, not per physical syringe: recalibrate
        after swapping a syringe.
        """
        action: str = args.action
        if action == "start":
            request = self.requests.calibrate_start(
                args_from_namespace(CalibrateStartArgs, args)
            )
        elif action == "record":
            request = self.requests.calibrate_record(args.mass_g)
        else:
            request = getattr(self.requests, f"calibrate_{action}")()
        response = self._send(request)
        if response is None:
            return
        result = as_dict(response.get("result"))
        self.poutput(str(result.get("message", "")))
        fit = as_dict(as_dict(result.get("data")).get("fit"))
        if fit:
            self.poutput(build_calibration_table(fit["volumes_ul"], fit["travel_mm"]))

    def _print_liquids(self) -> None:
        """Fetch and render the liquid-profile table (shared by `ls liquids`)."""
        response = self._send(self.requests.list_liquids())
        data = self._result_data(response)
        if data is None:
            return
        rows: list[dict[str, Any]] = data.get("liquids") or []
        if not rows:
            self.poutput("No liquid profiles loaded.")
            return
        self.poutput(build_liquids_table(rows))
        self.poutput(f"Active liquid: {data.get('active_liquid')}")

    # ==================== shared helpers ====================

    def _result_data(self, response: dict[str, Any] | None) -> dict[str, Any] | None:
        """Extract a `CommandResult`-shaped response's `data` dict, if any.

        Args:
            response: Raw JSON-RPC response, or None if the request failed
                (already reported to the user by `_send`).

        Returns:
            The `data` dict, or None if `response` was None.
        """
        if response is None:
            return None
        return as_dict(as_dict(response.get("result")).get("data"))

    def _parse_json_params(
        self, raw: str | None
    ) -> dict[str, Any] | Literal[False] | None:
        """Parse an optional JSON params string, reporting errors to the user.

        Args:
            raw: The raw JSON string (or None).

        Returns:
            The parsed dict, None if `raw` was empty/None, or False if
            parsing failed (error already printed).
        """
        if not raw or not raw.strip():
            return None
        try:
            return cast("dict[str, Any]", json.loads(raw.strip()))
        except json.JSONDecodeError as exc:
            self.perror(f"Invalid JSON in params: {exc}")
            return False

    def _call_and_print(self, request: dict[str, Any]) -> None:
        """Send a control-plane request and print its result.

        Args:
            request: JSON-RPC request dict, as built by `self.requests`.
        """
        response = self._send(request)
        if response is None:
            return
        raw_result: Any = response.get("result")
        result = as_dict(raw_result)
        if "status" in result:
            # run.*-shaped reply: {"status", "message", "run_id", "filename"}.
            self.poutput(f"{result.get('status')}: {_run_message(result)}")
        elif "message" in result:
            # CommandResult-shaped reply: {"ok", "message", "data"}, as
            # returned by the structured movement.*/etc. methods.
            self.poutput(str(result["message"]))
        else:
            self.poutput(str(raw_result))

    def _send(
        self, request: dict[str, Any], timeout: float = 5.0
    ) -> dict[str, Any] | None:
        """Send a control-plane request, reporting a `RuntimeError` if it fails.

        Args:
            request: JSON-RPC request dict.
            timeout: Seconds to wait for the reply.

        Returns:
            The raw JSON-RPC response, or None if sending failed.
        """
        try:
            return self.client.send_jsonrpc(request, timeout=timeout)
        except RuntimeError as exc:
            self.perror(str(exc))
            return None

    def _print_pipette_status(self) -> None:
        """Print the pipette's configured Moonraker host, below the splash.

        Fetched via `ws.status` rather than known locally -- unlike the old
        pre-daemon shell, `tap` has no Moonraker connection of its own, only
        `tapd` does. Silently does nothing if the request fails (mirrors the
        `identify` call in `preloop`): this is a startup/status nicety, not
        something worth erroring the shell over.
        """
        try:
            response = self.client.send_jsonrpc(self.requests.ws_status())
        except RuntimeError:
            return
        data = as_dict(as_dict(response.get("result")).get("data"))
        uri = data.get("uri")
        if not uri:
            return
        # "ws://192.168.1.50/websocket" -> "192.168.1.50".
        host = str(uri).removeprefix("ws://").split("/", 1)[0]
        if data.get("connected"):
            self.poutput(f"[green]Pipette: {host}[/green]", markup=True)
        else:
            self.poutput(
                f"[yellow]Pipette: {host} (not connected)[/yellow]", markup=True
            )
