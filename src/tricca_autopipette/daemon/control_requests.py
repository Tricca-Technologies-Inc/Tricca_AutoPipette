"""Request builders for the ``tapd`` control-plane JSON-RPC protocol.

Pure functions, no I/O — mirrors the shape of
``moonraker/moonraker_requests.py`` so callers can send the resulting dicts
through the same ``WebSocketClient.send_jsonrpc`` transport used to talk to
Moonraker itself.

Example:
    >>> cr = ControlRequests()
    >>> request = cr.run_start("A1.pipette")
    >>> # Send request via WebSocketClient.send_jsonrpc to tapd's control plane
"""

from __future__ import annotations

import dataclasses
from typing import Any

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
    MoveArgs,
    MoveLocArgs,
    MoveRelArgs,
    PipetteArgs,
    PlateArgs,
    PlateMoveArgs,
    PlateShakeArgs,
    PlungerJogArgs,
    ResetPlateArgs,
    ResetTipsArgs,
    SeeCalibrationArgs,
    SetArgs,
    SetTipsArgs,
    TipsArgs,
    TriggerArgs,
    UnloadLocationsArgs,
    VolToMmArgs,
    WaitArgs,
)
from tricca_autopipette.moonraker.moonraker_requests import JsonRpcRequestBuilder

# Here rather than in control_server so `tap` can read them without loading
# the daemon side (issue #327).
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class ControlRequests(JsonRpcRequestBuilder):
    """JSON-RPC request builder for the ``tapd`` control-plane protocol."""

    def init(self) -> dict[str, Any]:
        """Build a request to initialise the pipette.

        Sets the coordinate system, speed, and performs full homing.

        Returns:
            Request to run the init sequence.
        """
        return self.gen_request("movement.init")

    def home(self, args: HomeArgs) -> dict[str, Any]:
        """Build a request to home one or more motors.

        Args:
            args: Motor specification (x, y, z, pipette, all, servo).

        Returns:
            Request to home the given motor(s).
        """
        return self.gen_request("movement.home", dataclasses.asdict(args))

    def move(self, args: MoveArgs) -> dict[str, Any]:
        """Build a request to move to absolute XYZ coordinates.

        Args:
            args: Target x/y/z coordinates in millimeters (None = stay).

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.move", dataclasses.asdict(args))

    def move_loc(self, args: MoveLocArgs) -> dict[str, Any]:
        """Build a request to move to a named location.

        Args:
            args: Location name and optional row/col well indices.

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.move_loc", dataclasses.asdict(args))

    def move_rel(self, args: MoveRelArgs) -> dict[str, Any]:
        """Build a request to move relative to the current position.

        Args:
            args: Relative x/y/z offsets in millimeters.

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.move_rel", dataclasses.asdict(args))

    def plate_move(self, args: PlateMoveArgs) -> dict[str, Any]:
        """Build a request to move a plate drawer to a stop or position.

        Args:
            args: Plate, target (stop name or mm) and optional speed.

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.plate_move", dataclasses.asdict(args))

    def plate_shake(self, args: PlateShakeArgs) -> dict[str, Any]:
        """Build a request to shake a plate drawer in a sinusoid (issue #379).

        Args:
            args: Plate, frequency, radius and duration.

        Returns:
            Request to perform the shake.
        """
        return self.gen_request("movement.plate_shake", dataclasses.asdict(args))

    def plunger_jog(self, args: PlungerJogArgs) -> dict[str, Any]:
        """Build a request to move the plunger by a volume (issue #377).

        Args:
            args: Signed volume in μL: positive aspirates, negative
                dispenses.

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.plunger_jog", dataclasses.asdict(args))

    def plates_out(self) -> dict[str, Any]:
        """Build a request to move every plate drawer out.

        Returns:
            Request to perform the move.
        """
        return self.gen_request("movement.plates_out")

    def plates(self) -> dict[str, Any]:
        """Build a request for each plate drawer's live status.

        Returns:
            Request for the plate status.
        """
        return self.gen_request("movement.plates")

    def aspirate(self, args: AspirateArgs) -> dict[str, Any]:
        """Build a request to aspirate liquid from a source.

        Args:
            args: Volume, source location, and aspirate options.

        Returns:
            Request to perform the aspiration.
        """
        return self.gen_request("pipette.aspirate", dataclasses.asdict(args))

    def dispense(self, args: DispenseArgs) -> dict[str, Any]:
        """Build a request to dispense liquid to a destination.

        Args:
            args: Destination location and dispense options.

        Returns:
            Request to perform the dispense.
        """
        return self.gen_request("pipette.dispense", dataclasses.asdict(args))

    def transfer(self, args: PipetteArgs) -> dict[str, Any]:
        """Build a request to transfer liquid from source to destination.

        Maps to the interactive ``pipette`` command; named ``transfer``
        here (and in the ``pipette.*`` namespace) to avoid a
        ``pipette.pipette`` stutter.

        Args:
            args: Full transfer parameters.

        Returns:
            Request to perform the transfer.
        """
        return self.gen_request("pipette.transfer", dataclasses.asdict(args))

    def next_tip(self) -> dict[str, Any]:
        """Build a request to pick up the next available tip.

        Returns:
            Request to pick up a tip.
        """
        return self.gen_request("pipette.next_tip")

    def eject_tip(self) -> dict[str, Any]:
        """Build a request to eject the current tip in place.

        Returns:
            Request to eject the tip.
        """
        return self.gen_request("pipette.eject_tip")

    def dispose_tip(self) -> dict[str, Any]:
        """Build a request to dispose the current tip in the waste container.

        Returns:
            Request to dispose the tip.
        """
        return self.gen_request("pipette.dispose_tip")

    def change_tip(self, args: ChangeTipArgs) -> dict[str, Any]:
        """Build a request to put away the current tip and pick up a fresh one.

        Args:
            args: Where the old tip goes.

        Returns:
            Request to change the tip.
        """
        return self.gen_request("pipette.change_tip", dataclasses.asdict(args))

    def switch_liquid(self, liquid_name: str) -> dict[str, Any]:
        """Build a request to switch to a different liquid profile.

        Args:
            liquid_name: Name of the liquid profile to activate.

        Returns:
            Request to switch liquids.
        """
        return self.gen_request("config.switch_liquid", {"liquid_name": liquid_name})

    def load_liquid(self, filename: str) -> dict[str, Any]:
        """Build a request to load a new liquid profile from a JSON file.

        Args:
            filename: Liquid config filename under ``config/liquids/``.

        Returns:
            Request to load the liquid profile.
        """
        return self.gen_request("config.load_liquid", {"filename": filename})

    def unload_liquid(self, liquid_name: str) -> dict[str, Any]:
        """Build a request to unload a liquid profile (its file is untouched).

        Args:
            liquid_name: Name of the loaded liquid profile.

        Returns:
            Request to unload the liquid profile.
        """
        return self.gen_request("config.unload_liquid", {"liquid_name": liquid_name})

    def set_safety(self, name: str, enabled: bool) -> dict[str, Any]:
        """Build a request to turn a tapd safety off or back on (issue #309).

        Args:
            name: ``z_max`` or ``drawer_check``.
            enabled: True to turn it on, False to turn it off.

        Returns:
            Request to set the safety.
        """
        return self.gen_request("config.set_safety", {"name": name, "enabled": enabled})

    def load_pipette(self, filename: str) -> dict[str, Any]:
        """Build a request to make a pipette profile the active pipette.

        Args:
            filename: Pipette config filename.

        Returns:
            Request to load the pipette.
        """
        return self.gen_request("config.load_pipette", {"filename": filename})

    def switch_system(self, filename: str) -> dict[str, Any]:
        """Build a request to switch the active local system profile.

        Args:
            filename: A profile in the local root's ``system/`` directory.

        Returns:
            Request to switch the system profile.
        """
        return self.gen_request("config.switch_system", {"filename": filename})

    def set(self, args: SetArgs) -> dict[str, Any]:
        """Build a request to set a gantry configuration variable.

        Args:
            args: Variable name and new numeric value.

        Returns:
            Request to set the variable.
        """
        return self.gen_request("config.set", dataclasses.asdict(args))

    def coor(self, args: CoorArgs) -> dict[str, Any]:
        """Build a request to define a named coordinate location.

        Args:
            args: Location name and x/y/z coordinates.

        Returns:
            Request to create the coordinate.
        """
        return self.gen_request("config.coor", dataclasses.asdict(args))

    def plate(self, args: PlateArgs) -> dict[str, Any]:
        """Build a request to define a plate at a named location.

        Args:
            args: Plate name, type, dimensions, position, and dip strategy.

        Returns:
            Request to create the plate.
        """
        return self.gen_request("config.plate", dataclasses.asdict(args))

    def reset_dip(self, args: ResetPlateArgs) -> dict[str, Any]:
        """Build a request to reset a plate's well dip trackers to dip_top.

        Args:
            args: Name of the plate to reset.

        Returns:
            Request to reset the plate's dip trackers.
        """
        return self.gen_request("config.reset_dip", dataclasses.asdict(args))

    def reset_plate(self, args: ResetPlateArgs) -> dict[str, Any]:
        """Build a request to reset a plate's position to its origin well.

        Args:
            args: Name of the plate to reset.

        Returns:
            Request to reset the plate.
        """
        return self.gen_request("config.reset_plate", dataclasses.asdict(args))

    def reset_plates(self) -> dict[str, Any]:
        """Build a request to reset all plates to their origin well.

        Returns:
            Request to reset all plates.
        """
        return self.gen_request("config.reset_plates")

    def del_loc(self, args: DelLocArgs) -> dict[str, Any]:
        """Build a request to delete a named location or plate.

        Args:
            args: Name of the location to delete.

        Returns:
            Request to delete the location.
        """
        return self.gen_request("config.del_loc", dataclasses.asdict(args))

    def clear_locs(self) -> dict[str, Any]:
        """Build a request to delete all locations and plates.

        Returns:
            Request to clear all locations.
        """
        return self.gen_request("config.clear_locs")

    def save_locations(self, filename: str) -> dict[str, Any]:
        """Build a request to save current locations to a JSON file.

        Args:
            filename: Output filename (saved to the local root's ``locations/``).

        Returns:
            Request to save locations.
        """
        return self.gen_request("config.save_locations", {"filename": filename})

    def set_config_value(
        self, category: str, filename: str, key_path: str, value: object
    ) -> dict[str, Any]:
        """Build a request to set one value in one config file.

        Args:
            category: Config category, e.g. ``liquids``.
            filename: Bare filename within that category.
            key_path: Dotted key path, e.g. ``syringe.max_volume_ul``.
            value: New JSON value.

        Returns:
            Request to set the value.
        """
        return self.gen_request(
            "config.set_value",
            {
                "category": category,
                "filename": filename,
                "key_path": key_path,
                "value": value,
            },
        )

    def load_locations(self, args: LoadLocationsArgs) -> dict[str, Any]:
        """Build a request to load locations from a JSON file.

        Args:
            args: Filename under ``config/locations/`` and whether to clear the
                deck first (loading is additive by default).

        Returns:
            Request to load locations.
        """
        return self.gen_request("config.load_locations", dataclasses.asdict(args))

    def unload_locations(self, args: UnloadLocationsArgs) -> dict[str, Any]:
        """Build a request to unload a single location by name.

        Args:
            args: Name of the location to unload.

        Returns:
            Request to unload the location.
        """
        return self.gen_request("config.unload_locations", dataclasses.asdict(args))

    def reset_tips(self, args: ResetTipsArgs) -> dict[str, Any]:
        """Build a request to mark one tipbox as full.

        Args:
            args: Name of the tipbox to reset.

        Returns:
            Request to reset the tipbox.
        """
        return self.gen_request("config.reset_tips", dataclasses.asdict(args))

    def disable_tipbox(self, args: ResetTipsArgs) -> dict[str, Any]:
        """Build a request to stop drawing tips from a box.

        Args:
            args: Name of the tipbox.

        Returns:
            Request to disable the box.
        """
        return self.gen_request("config.disable_tipbox", dataclasses.asdict(args))

    def enable_tipbox(self, args: ResetTipsArgs) -> dict[str, Any]:
        """Build a request to draw tips from a disabled box again.

        Args:
            args: Name of the tipbox.

        Returns:
            Request to enable the box.
        """
        return self.gen_request("config.enable_tipbox", dataclasses.asdict(args))

    def reset_tips_all(self) -> dict[str, Any]:
        """Build a request to mark every tipbox as full.

        Returns:
            Request to reset all tipboxes.
        """
        return self.gen_request("config.reset_tips_all", {})

    def set_tips(self, args: SetTipsArgs) -> dict[str, Any]:
        """Build a request to declare a tipbox's consumed positions.

        Args:
            args: Tipbox name, well ranges, and whether the ranges name the
                available positions rather than the consumed ones.

        Returns:
            Request to set the tipbox's state.
        """
        return self.gen_request("config.set_tips", dataclasses.asdict(args))

    def tips(self, args: TipsArgs) -> dict[str, Any]:
        """Build a request for tip availability per box.

        Args:
            args: Optional box name, and whether to include the state
                persisted in Moonraker's database.

        Returns:
            Request for the tip report.
        """
        return self.gen_request("config.tips", dataclasses.asdict(args))

    def wait(self, args: WaitArgs) -> dict[str, Any]:
        """Build a request to insert a timed pause into the G-code output.

        Args:
            args: Duration in milliseconds.

        Returns:
            Request to perform the wait.
        """
        return self.gen_request("util.wait", dataclasses.asdict(args))

    def trigger(self, args: TriggerArgs) -> dict[str, Any]:
        """Build a request to control an auxiliary trigger channel.

        Args:
            args: Channel name and desired state.

        Returns:
            Request to control the trigger.
        """
        return self.gen_request("util.trigger", dataclasses.asdict(args))

    def gcode_print(self, args: GcodePrintArgs) -> dict[str, Any]:
        """Build a request to display a message on the pipette screen.

        Args:
            args: Message to display.

        Returns:
            Request to queue the display message.
        """
        return self.gen_request("util.gcode_print", dataclasses.asdict(args))

    def outputs(self) -> dict[str, Any]:
        """Build a request listing Klipper's named outputs and fans (issue #348).

        Returns:
            Request for each output's name, kind and live state.
        """
        return self.gen_request("util.outputs")

    def webcam_url(self) -> dict[str, Any]:
        """Build a request for the webcam stream URL.

        Returns:
            Request for the webcam URL.
        """
        return self.gen_request("util.webcam_url")

    def firmware_restart(self) -> dict[str, Any]:
        """Build a request to restart Klipper's firmware (after a shutdown).

        Returns:
            Request to send Moonraker's ``printer.firmware_restart``.
        """
        return self.gen_request("util.firmware_restart")

    def command(self, line: str) -> dict[str, Any]:
        """Build a request to run one typed command line (kiosk command entry).

        Args:
            line: One command, as it would appear in a protocol file.

        Returns:
            Request to run the command.
        """
        return self.gen_request("util.command", {"line": line})

    def vol_to_mm(self, args: VolToMmArgs) -> dict[str, Any]:
        """Build a request to convert a volume to plunger travel (in mm).

        Millimetres are what Klipper's ``MANUAL_STEPPER MOVE=`` takes.

        Args:
            args: Volume in microliters.

        Returns:
            Request to perform the conversion.
        """
        return self.gen_request("util.vol_to_mm", dataclasses.asdict(args))

    def see_calibration(self, args: SeeCalibrationArgs) -> dict[str, Any]:
        """Build a request to show a liquid's calibration curve and fit.

        Args:
            args: Liquid profile to inspect (or None for the active liquid).

        Returns:
            Request for the calibration report.
        """
        return self.gen_request("util.see_calibration", dataclasses.asdict(args))

    # Calibration session (issue #26): one builder per step.

    def calibrate_start(self, args: CalibrateStartArgs) -> dict[str, Any]:
        """Build a request to begin a gravimetric calibration session.

        Args:
            args: Source/destination locations and optional target volumes.

        Returns:
            Request to start the session.
        """
        return self.gen_request("calibrate.start", dataclasses.asdict(args))

    def calibrate_dispense(self) -> dict[str, Any]:
        """Build a request to dispense the session's next target volume.

        Returns:
            Request to dispense.
        """
        return self.gen_request("calibrate.dispense")

    def calibrate_record(self, mass_g: float) -> dict[str, Any]:
        """Build a request to record the last dispense's weighed mass.

        Args:
            mass_g: Measured mass in grams.

        Returns:
            Request to record the mass.
        """
        return self.gen_request("calibrate.record", {"mass_g": mass_g})

    def calibrate_status(self) -> dict[str, Any]:
        """Build a request for the calibration session's progress.

        Returns:
            Request for the session state.
        """
        return self.gen_request("calibrate.status")

    def calibrate_preview(self) -> dict[str, Any]:
        """Build a request to fit the measured points and show the result.

        Returns:
            Request for the fit and the current curve.
        """
        return self.gen_request("calibrate.preview")

    def calibrate_commit(self) -> dict[str, Any]:
        """Build a request to save the fitted curve and end the session.

        Returns:
            Request to commit.
        """
        return self.gen_request("calibrate.commit")

    def calibrate_abort(self) -> dict[str, Any]:
        """Build a request to discard the calibration session.

        Returns:
            Request to abort.
        """
        return self.gen_request("calibrate.abort")

    def mm_to_vol(self, travel_mm: float) -> dict[str, Any]:
        """Build a request to convert plunger travel (mm) back to a volume.

        Args:
            travel_mm: Plunger travel in millimetres.

        Returns:
            Request to perform the conversion.
        """
        return self.gen_request("util.mm_to_vol", {"travel_mm": travel_mm})

    def run_start(self, filename: str) -> dict[str, Any]:
        """Build a request to start a protocol run.

        Args:
            filename: Bare filename under ``protocols/`` (e.g. "A1.pipette").

        Returns:
            Request to start the run.
        """
        return self.gen_request("run.start", {"filename": filename})

    def run_validate(self, filename: str) -> dict[str, Any]:
        """Build a request to dry-run validate a protocol file.

        Issue #36: replays ``filename`` without executing anything (no
        homed check required, no G-code written or uploaded, no state
        durably changed) and reports problems as a list of findings rather
        than running or aborting.

        Args:
            filename: Bare filename under ``protocols/`` (e.g. "A1.pipette").

        Returns:
            Request to validate the protocol.
        """
        return self.gen_request("run.validate", {"filename": filename})

    def run_status(self) -> dict[str, Any]:
        """Build a request for the current run status.

        Returns:
            Request for run status.
        """
        return self.gen_request("run.status")

    def run_cancel(self) -> dict[str, Any]:
        """Build a request to cancel the active run.

        Returns:
            Request to cancel the run.
        """
        return self.gen_request("run.cancel")

    def run_pause(self) -> dict[str, Any]:
        """Build a request to pause the active run.

        Returns:
            Request to pause the run.
        """
        return self.gen_request("run.pause")

    def run_resume(self) -> dict[str, Any]:
        """Build a request to resume the active run.

        Returns:
            Request to resume the run.
        """
        return self.gen_request("run.resume")

    def protocols_list(self) -> dict[str, Any]:
        """Build a request to list available protocol files.

        Returns:
            Request for the protocol list.
        """
        return self.gen_request("protocols.list")

    def daemon_ping(self) -> dict[str, Any]:
        """Build a health-check request.

        Returns:
            Request for daemon/Moonraker connectivity status.
        """
        return self.gen_request("daemon.ping")

    def identify(self, client_type: str) -> dict[str, Any]:
        """Build a one-time request identifying this connection's client type.

        Both ``RemoteTapShell`` and the kiosk send this once, right after
        connecting, hardcoded to their own fixed string ("tap"/"kiosk") --
        see issue #53. This is an audit-trail label for the RPC log, not
        access control: a connection that never identifies itself is still
        served, just logged as "unknown".

        Args:
            client_type: Fixed client-type string, e.g. "tap" or "kiosk".

        Returns:
            Request to identify this connection.
        """
        return self.gen_request("daemon.identify", {"client_type": client_type})

    def clients(self) -> dict[str, Any]:
        """Build a request listing currently-connected control-plane clients.

        A debugging aid built on the same ``ControlServer._clients`` map
        that #53's ``daemon.identify`` populates -- see issue #59. Reports
        one entry per open connection, each carrying only the client-type
        label ("tap"/"kiosk"/"unknown"); nothing beyond that is tracked.

        Returns:
            Request for the connected-client list.
        """
        return self.gen_request("daemon.clients")

    def run_stop(self) -> dict[str, Any]:
        """Build a request to send an emergency stop.

        Returns:
            Request to send the emergency stop.
        """
        return self.gen_request("run.stop")

    # ==================== WebSocket diagnostics ====================

    def ws_status(self) -> dict[str, Any]:
        """Build a request for the daemon's own Moonraker connection status.

        Returns:
            Request for WebSocket status.
        """
        return self.gen_request("ws.status")

    def ws_ping(self) -> dict[str, Any]:
        """Build a request to ping Moonraker directly.

        Returns:
            Request to ping Moonraker.
        """
        return self.gen_request("ws.ping")

    def ws_send(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Build a request to send an arbitrary JSON-RPC request to Moonraker.

        Args:
            method: Moonraker JSON-RPC method name.
            params: Optional method parameters.

        Returns:
            Request to send the given method/params.
        """
        return self.gen_request("ws.send", {"method": method, "params": params})

    def ws_notify(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Build a request to send a fire-and-forget notification to Moonraker.

        Args:
            method: Moonraker JSON-RPC method name.
            params: Optional method parameters.

        Returns:
            Request to send the given notification.
        """
        return self.gen_request("ws.notify", {"method": method, "params": params})

    def ws_subscribe(self, method: str) -> dict[str, Any]:
        """Build a request to subscribe to a raw Moonraker notification method.

        Args:
            method: Notification method name.

        Returns:
            Request to subscribe.
        """
        return self.gen_request("ws.subscribe", {"method": method})

    def ws_unsubscribe(self, method: str) -> dict[str, Any]:
        """Build a request to unsubscribe from a raw Moonraker notification method.

        Args:
            method: Notification method name.

        Returns:
            Request to unsubscribe.
        """
        return self.gen_request("ws.unsubscribe", {"method": method})

    def ws_upload(self, file_name: str, file_path: str) -> dict[str, Any]:
        """Build a request to upload a G-code file (server-local path).

        Args:
            file_name: Name for the file on the server.
            file_path: Path to the file, local to the machine running the
                daemon (not necessarily the calling client's machine).

        Returns:
            Request to upload the file.
        """
        return self.gen_request(
            "ws.upload", {"file_name": file_name, "file_path": file_path}
        )

    def ws_read(self) -> dict[str, Any]:
        """Build a request to pop the next message from the WebSocket queue.

        Returns:
            Request to read one message.
        """
        return self.gen_request("ws.read")

    def ws_read_all(self) -> dict[str, Any]:
        """Build a request to drain all messages from the WebSocket queue.

        Returns:
            Request to read all messages.
        """
        return self.gen_request("ws.read_all")

    def ws_clear_queue(self) -> dict[str, Any]:
        """Build a request to discard all messages from the WebSocket queue.

        Returns:
            Request to clear the queue.
        """
        return self.gen_request("ws.clear_queue")

    def ws_reconnect(self) -> dict[str, Any]:
        """Build a request to reconnect the daemon's Moonraker WebSocket.

        Returns:
            Request to reconnect.
        """
        return self.gen_request("ws.reconnect")

    def ws_query_endstops(self) -> dict[str, Any]:
        """Build a request to query live endstop trigger state from Klipper.

        A thin, structured passthrough to Moonraker's own
        ``printer.query_endstops.status`` -- the same family as
        ``ws_status``/``ws_ping``, not domain/business logic.

        Returns:
            Request for the endstop states.
        """
        return self.gen_request("ws.query_endstops")

    # ==================== Reporting ====================

    def list_locations(self) -> dict[str, Any]:
        """Build a request to list all defined locations.

        Returns:
            Request for the location list.
        """
        return self.gen_request("config.list_locations")

    def list_plates(self) -> dict[str, Any]:
        """Build a request to list all defined plates.

        Returns:
            Request for the plate list.
        """
        return self.gen_request("config.list_plates")

    def list_liquids(self) -> dict[str, Any]:
        """Build a request to list all loaded liquid profiles.

        Returns:
            Request for the liquid list.
        """
        return self.gen_request("config.list_liquids")

    def system_summary(self) -> dict[str, Any]:
        """Build a request for a system configuration summary.

        Returns:
            Request for the system summary.
        """
        return self.gen_request("config.system_summary")

    def settings(self) -> dict[str, Any]:
        """Build a request for every editable setting and where it is written.

        Returns:
            Request for the settings (see `AutoPipetteService.settings`).
        """
        return self.gen_request("config.settings")

    def build_status(self) -> dict[str, Any]:
        """Build a request for which build the rig runs (issue #329).

        Returns:
            Request for the build status (see `BuildSwitch.status`).
        """
        return self.gen_request("build.status")

    def build_branches(self) -> dict[str, Any]:
        """Build a request for the source repository's branches.

        Returns:
            Request for the branch list (see `BuildSwitch.branches`).
        """
        return self.gen_request("build.branches")

    def build_switch(self, branch: str) -> dict[str, Any]:
        """Build a request to switch the rig to a branch, detached.

        Args:
            branch: The branch name.

        Returns:
            Request to start the switch (see `BuildSwitch.switch`).
        """
        return self.gen_request("build.switch", {"branch": branch})

    def build_pinned(self) -> dict[str, Any]:
        """Build a request to switch the rig back to the pinned build.

        Returns:
            Request to start the switch back (see `BuildSwitch.pinned`).
        """
        return self.gen_request("build.pinned")

    def developer_mode_on(self) -> dict[str, Any]:
        """Build a request to turn developer mode on (issue #330).

        The kiosk's seven taps on the build line send this; ``tap`` has no
        command for it, so the taps are the only way in.

        Returns:
            Request to turn it on (see `BuildSwitch.set_developer_mode`).
        """
        return self.gen_request("build.developer_on")

    def developer_mode_off(self) -> dict[str, Any]:
        """Build a request to turn developer mode off (issue #330).

        Returns:
            Request to turn it off (see `BuildSwitch.set_developer_mode`).
        """
        return self.gen_request("build.developer_off")
