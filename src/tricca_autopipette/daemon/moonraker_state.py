"""Live Klipper/Moonraker state tracking for the ``tapd`` daemon.

Replaces two things the pre-daemon architecture tracked as local, in-memory
guesses with values sourced from Moonraker itself:

- Homed-axes state: read from Klipper's ``toolhead`` object via
  ``printer.objects.subscribe`` instead of a manually-set boolean, so it can
  never go stale relative to the physical machine (Klipper itself clears
  ``homed_axes`` on restart/e-stop/fault).
- Print-job completion: read from ``print_stats.state`` transitions instead
  of inferring completion from a subprocess exit code.

Tip/liquid state has no Moonraker-native equivalent (Klipper has no concept
of "is a pipette tip attached"), so it is merely persisted through
Moonraker's ``server.database`` API for durability across daemon restarts,
via :meth:`MoonrakerStateTracker.load_tip_liquid_state` /
:meth:`save_tip_liquid_state`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from tricca_autopipette.moonraker.moonraker_requests import MoonrakerRequests
from tricca_autopipette.moonraker.websocket_client import WebSocketClient, as_dict

logger = logging.getLogger(__name__)

#: server.database namespace used to persist tip/liquid state.
DB_NAMESPACE = "tricca_autopipette"

#: Single key tip/liquid state is stored under, as one combined dict --
#: one DB round trip instead of one per field (matching DB_KEY_TIP_PRESENCE's
#: shape below). The three field names inside that dict.
DB_KEY_TIP_LIQUID_STATE = "tip_liquid_state"
DB_KEY_TIP_STATE = "tip_state"
DB_KEY_HAS_LIQUID = "has_liquid"
DB_KEY_CURRENT_LIQUID = "current_liquid"

#: Per-tipbox consumed-position maps, keyed by location name. Klipper has no
#: notion of which tip positions are empty, so like the tip/liquid keys above
#: this is a durability layer rather than live-hardware truth.
DB_KEY_TIP_PRESENCE = "tip_presence"

#: Axes that must all be reported homed by Klipper for the interlock to pass.
REQUIRED_HOMED_AXES = frozenset({"x", "y", "z"})

#: Klipper objects that describe the plate and plunger axes (umbrella plan
#: §6.3, Tricca_Autopipette_Configs CFG-1). Klipper owns these values; tapd
#: only reads them.
PLATE_CFG_OBJECT = "gcode_macro _PLATE_CFG"
PIPETTE_CFG_OBJECT = "gcode_macro _PIPETTE_CFG"
PIPETTE_STEPPER_SECTION = "manual_stepper pipette_stepper"

#: Live objects behind plate/plunger homed state and plate positions (issue
#: #140). Klipper's own homed test is the macro flag AND the stepper still
#: enabled (``plate-macros.cfg``); a flag can outlive a motors-off that didn't
#: go through ``M84``. Objects Klipper doesn't have are simply never reported.
PLATE_STATE_OBJECT = "gcode_macro _PLATE_STATE"
PIPETTE_STATE_OBJECT = "gcode_macro _PIPETTE_STATE"
STEPPER_ENABLE_OBJECT = "stepper_enable"
GCODE_MOVE_OBJECT = "gcode_move"
#: Klipper's runtime safety switches, each False until Klipper restarts:
#: ``descent_check`` turns the I2 descent interlock off (issue #309),
#: ``plate_z_check`` I1/I4's tip-height checks for plate moves (#388).
SAFETY_OBJECT = "gcode_macro _SAFETY"
SAFETY_VARIABLES = ["descent_check", "plate_z_check"]
SUBSCRIBED_OBJECTS: dict[str, list[str] | None] = {
    "webhooks": ["state", "state_message"],
    "toolhead": None,
    "print_stats": None,
    "display_status": ["message"],
    "virtual_sdcard": ["progress"],
    PLATE_STATE_OBJECT: None,
    PIPETTE_STATE_OBJECT: None,
    SAFETY_OBJECT: SAFETY_VARIABLES,
    STEPPER_ENABLE_OBJECT: None,
    GCODE_MOVE_OBJECT: ["position", "axis_map"],
}


#: The live objects :func:`merge_live_axes` keeps.
LIVE_AXIS_OBJECTS = (
    PLATE_STATE_OBJECT,
    PIPETTE_STATE_OBJECT,
    STEPPER_ENABLE_OBJECT,
    GCODE_MOVE_OBJECT,
)


def merge_live_axes(live: dict[str, dict[str, Any]], status: dict[str, Any]) -> bool:
    """Merge one status push's extra-axis objects into ``live``, field by field.

    Moonraker only sends fields that changed, so nothing is replaced
    wholesale. Shared by :class:`MoonrakerStateTracker` and the kiosk's
    Move-page relay (issue #215), so both read Klipper the same way.

    Args:
        live: Last-known fields per object, updated in place.
        status: Object name to its updated fields, from one push.

    Returns:
        True if ``status`` carried any of :data:`LIVE_AXIS_OBJECTS`.
    """
    changed = False
    for name in LIVE_AXIS_OBJECTS:
        if name in status:
            live.setdefault(name, {}).update(as_dict(status[name]))
            changed = True
    return changed


def live_plate_homed(live: dict[str, dict[str, Any]], plate: str) -> bool:
    """Klipper's homed test for one plate, over merged live state.

    Args:
        live: Merged live state (:func:`merge_live_axes`).
        plate: Plate name (``plate1``...).

    Returns:
        True only if ``_PLATE_STATE`` flags it homed and its
        ``manual_stepper`` is still enabled.
    """
    flag = live.get(PLATE_STATE_OBJECT, {}).get(plate)
    steppers = as_dict(live.get(STEPPER_ENABLE_OBJECT, {}).get("steppers"))
    return bool(flag) and bool(steppers.get(f"manual_stepper {plate}"))


def live_plunger_homed(live: dict[str, dict[str, Any]]) -> bool:
    """Klipper's homed test for the plunger, over merged live state.

    Args:
        live: Merged live state (:func:`merge_live_axes`).

    Returns:
        True only if ``_PIPETTE_STATE.homed`` is set and
        ``pipette_stepper`` is still enabled.
    """
    flag = live.get(PIPETTE_STATE_OBJECT, {}).get("homed")
    steppers = as_dict(live.get(STEPPER_ENABLE_OBJECT, {}).get("steppers"))
    return bool(flag) and bool(steppers.get(PIPETTE_STEPPER_SECTION))


def live_axis_position(live: dict[str, dict[str, Any]], letter: str) -> float | None:
    """Live raw position of a G-code axis, over merged live state.

    Args:
        live: Merged live state (:func:`merge_live_axes`).
        letter: G-code axis letter (``V``, ``P``...).

    Returns:
        ``gcode_move.position`` at the letter's ``axis_map`` index, or None
        while the letter isn't bound (or nothing was reported yet).
    """
    move = live.get(GCODE_MOVE_OBJECT, {})
    index = as_dict(move.get("axis_map")).get(letter)
    position = move.get("position")
    if not isinstance(index, int) or not isinstance(position, list):
        return None
    values = cast("list[Any]", position)
    return float(values[index]) if index < len(values) else None


@dataclass(frozen=True)
class PlateAxis:
    """One plate drawer, as Klipper configures it.

    Attributes:
        name: Plate name (``plate1``...), the ``_PLATE_CFG.axes`` key.
        letter: G-code axis letter bound to it.
        position_min: ``[manual_stepper <name>]`` lower travel limit (mm).
        position_max: Upper travel limit (mm).
        safe_stops: Positions (mm) at which the tip may descend
            (``_PLATE_CFG.safe_stops``); empty means never tip-safe.
    """

    name: str
    letter: str
    position_min: float | None
    position_max: float | None
    safe_stops: tuple[float, ...]


@dataclass(frozen=True)
class PipetteAxis:
    """The plunger's G-code axis, as Klipper configures it.

    Attributes:
        letter: G-code axis letter (``_PIPETTE_CFG.axis``).
        stage: Config stage (``_PIPETTE_CFG.stage``), 1 or 2.
        position_min: ``[manual_stepper pipette_stepper]`` lower soft limit,
            or None (stage 1 has no limits).
        position_max: Upper soft limit, or None.
    """

    letter: str
    stage: int
    position_min: float | None
    position_max: float | None


#: Klipper sections the ``trigger`` command drives, and the live field each
#: reports its state in (issue #348).
OUTPUT_FIELDS: dict[str, str] = {"output_pin": "value", "fan_generic": "speed"}


@dataclass(frozen=True)
class Output:
    """A named ``[output_pin <name>]`` or ``[fan_generic <name>]`` (issue #348).

    Attributes:
        name: The section's name, also its label.
        kind: ``output_pin`` (on/off, ``SET_PIN``) or ``fan_generic`` (0-1,
            ``SET_FAN_SPEED``).
    """

    name: str
    kind: str

    @property
    def section(self) -> str:
        """Klipper's object name, e.g. ``output_pin nitrogen``."""
        return f"{self.kind} {self.name}"


@dataclass(frozen=True)
class AxisConfig:
    """Read-only description of Klipper's plate and plunger axes.

    The default instance is the "not configured" state of a machine whose
    Klipper config predates the axis expansion: no plates, no P axis.

    Attributes:
        plates: Every plate in ``_PLATE_CFG.axes`` order.
        z_safe: Highest raw Z (closest to 0) at which the tip clears every
            plate; the tip is safe when raw Z <= z_safe. None if absent.
        park_tol: Tolerance (mm) for "at a tip-safe position", or None.
        pipette: The P axis, or None if ``_PIPETTE_CFG`` is absent.
        outputs: Every named output pin and generic fan, in config order,
            except ``_``-prefixed ones (issue #348). Read from the same
            ``configfile.settings`` query, though they aren't axes.
        limit_velocity: Plate axes' speed limit, mm/s
            (``_PLATE_CFG.limit_velocity``), or None.
        limit_accel: Plate axes' acceleration limit, mm/s²
            (``_PLATE_CFG.limit_accel``), or None.
        plate_shake: Whether Klipper has the ``PLATE_SHAKE`` macro (issue
            #379).
    """

    plates: tuple[PlateAxis, ...] = ()
    z_safe: float | None = None
    park_tol: float | None = None
    pipette: PipetteAxis | None = None
    outputs: tuple[Output, ...] = ()
    limit_velocity: float | None = None
    limit_accel: float | None = None
    plate_shake: bool = False


def merge_live_outputs(live: dict[str, dict[str, Any]], status: dict[str, Any]) -> bool:
    """Merge one status push's output-pin and fan objects into ``live``.

    Shared by :class:`MoonrakerStateTracker` and the kiosk's relay.

    Args:
        live: Last-known fields per object, updated in place.
        status: Object name to its updated fields, from one push.

    Returns:
        True if ``status`` carried any output object.
    """
    changed = False
    for name, fields in status.items():
        if name.split(" ", 1)[0] in OUTPUT_FIELDS:
            live.setdefault(name, {}).update(as_dict(fields))
            changed = True
    return changed


def live_output_values(live: dict[str, dict[str, Any]]) -> dict[str, float]:
    """Each output's live state, keyed by name: 0/1 for a pin, 0-1 for a fan.

    Args:
        live: Merged live state (:func:`merge_live_outputs`).

    Returns:
        Name to value, for every output a push has reported a value for.
    """
    values: dict[str, float] = {}
    for section, fields in live.items():
        kind, _, name = section.partition(" ")
        value = fields.get(OUTPUT_FIELDS.get(kind, ""))
        if isinstance(value, (int, float)):
            values[name] = float(value)
    return values


def _optional_float(value: Any) -> float | None:  # ruff:ignore[any-type]
    return None if value is None else float(value)


def parse_axis_config(status: dict[str, Any]) -> AxisConfig:
    """Build an `AxisConfig` from a ``printer.objects.query`` status dict.

    Args:
        status: Mapping of Klipper object name to its fields. Objects Klipper
            doesn't have are simply absent, which yields "not configured" for
            that half (plates or P).

    Returns:
        The parsed description.

    Example:
        >>> parse_axis_config({}) == AxisConfig()
        True
    """
    settings = as_dict(as_dict(status.get("configfile")).get("settings"))

    def limits(section: str) -> tuple[float | None, float | None]:
        stepper = as_dict(settings.get(section))
        return (
            _optional_float(stepper.get("position_min")),
            _optional_float(stepper.get("position_max")),
        )

    plate_cfg = as_dict(status.get(PLATE_CFG_OBJECT))
    safe_stops = as_dict(plate_cfg.get("safe_stops"))
    plates = tuple(
        PlateAxis(
            str(name),
            str(letter),
            *limits(f"manual_stepper {name}"),
            tuple(float(p) for p in cast("list[Any]", safe_stops.get(name) or [])),
        )
        for name, letter in as_dict(plate_cfg.get("axes")).items()
    )

    pipette_cfg = as_dict(status.get(PIPETTE_CFG_OBJECT))
    pipette = (
        PipetteAxis(
            str(pipette_cfg["axis"]),
            int(pipette_cfg.get("stage", 1)),
            *limits(PIPETTE_STEPPER_SECTION),
        )
        if "axis" in pipette_cfg
        else None
    )

    outputs = tuple(
        Output(name, kind)
        for kind, _, name in (section.partition(" ") for section in settings)
        if kind in OUTPUT_FIELDS and name and not name.startswith("_")
    )

    return AxisConfig(
        plates=plates,
        z_safe=_optional_float(plate_cfg.get("z_safe")),
        park_tol=_optional_float(plate_cfg.get("park_tol")),
        pipette=pipette,
        outputs=outputs,
        limit_velocity=_optional_float(plate_cfg.get("limit_velocity")),
        limit_accel=_optional_float(plate_cfg.get("limit_accel")),
        plate_shake="gcode_macro plate_shake" in settings,
    )


class MoonrakerStateTracker:
    """Tracks live homed-axes and print-job state via Moonraker subscriptions.

    Attributes:
        client: WebSocket client already connected to Moonraker.
        mrr: Request builder used to construct subscribe/query/database
            requests.
    """

    def __init__(
        self,
        client: WebSocketClient,
        mrr: MoonrakerRequests,
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        """Initialize the tracker against an already-constructed client.

        Args:
            client: WebSocket client connected (or connecting) to Moonraker.
            mrr: Moonraker request builder.
            spawn: Runs work off the client's event-loop thread (default: a
                daemon thread). Tests pass one that runs it inline.
        """
        self.client = client
        self.mrr = mrr
        self._spawn = spawn or _start_daemon_thread
        self._homed_axes: frozenset[str] = frozenset()
        self._print_state: str = "standby"
        self._print_message: str = ""
        #: Last "!! " gcode response since the print started: a failed
        #: G28 under Mainsail's CANCEL_PRINT never reaches print_stats.
        self._gcode_error: str = ""
        self._display_message: str = ""
        #: Klippy's ``webhooks.state``: ``ready``, ``startup``, ``shutdown``,
        #: ``error``, or ``disconnected`` (from Moonraker's notification);
        #: ``unknown`` until Moonraker first reports it (issue #303).
        self._klippy_state: str = "unknown"
        self._klippy_message: str = ""
        self._klippy_state_callbacks: list[Callable[[str], None]] = []
        self._print_state_callbacks: list[Callable[[str], None]] = []
        self._progress: float | None = None
        self._progress_callbacks: list[Callable[[float], None]] = []
        self._safety_callbacks: list[Callable[[], None]] = []
        self._axis_config: AxisConfig | None = None
        #: Last-known fields of the extra-axis objects, merged push by push
        #: (Moonraker only sends fields that changed).
        self._live: dict[str, dict[str, Any]] = {}

    def start(self) -> None:
        """Subscribe to gantry, job and plate/plunger state updates.

        Also watches ``notify_klippy_ready`` so :attr:`axis_config` is re-read
        after a Klipper restart. Must be called after the underlying
        WebSocket connection is established.
        """
        self.client.register_handler("notify_status_update", self._on_status_update)
        self.client.register_handler("notify_klippy_ready", self._on_klippy_ready)
        self.client.register_handler("notify_gcode_response", self._on_gcode_response)
        self.client.register_handler(
            "notify_klippy_shutdown",
            lambda _params: self._set_klippy_state("shutdown", self._klippy_message),
        )
        self.client.register_handler(
            "notify_klippy_disconnected",
            lambda _params: self._set_klippy_state("disconnected", ""),
        )
        self._axis_config = None
        # A new connection carries no subscription (issue #258).
        self.client.on_connect(self._subscribe)
        self._subscribe()

    def _subscribe(self) -> None:
        """Subscribe to the tracked objects and apply their current status.

        A failure (Moonraker down, Klippy not ready) is logged, not raised:
        the next connection or ``notify_klippy_ready`` subscribes again.
        """
        # Not `request_sub_to_objs`: its allow-list drops `gcode_macro <name>`.
        objects = dict(SUBSCRIBED_OBJECTS)
        # Outputs once discovered; `axis_config` subscribes again then.
        for output in self._axis_config.outputs if self._axis_config else ():
            objects[output.section] = [OUTPUT_FIELDS[output.kind]]
        request = self.mrr.gen_request(
            "printer.objects.subscribe", {"objects": objects}
        )
        try:
            response = self.client.send_jsonrpc(request)
        except Exception:
            logger.warning("Klipper status subscription failed", exc_info=True)
            return
        result = as_dict(response.get("result"))
        status = as_dict(result.get("status"))
        # As a push, through whatever wraps the handler (tapd's ws.subscribe
        # relay): later pushes are diffs against this snapshot (#258).
        handler = self.client.handlers.get(
            "notify_status_update", self._on_status_update
        )
        handler([status])

    def refresh(self) -> None:
        """Subscribe again, so the full status goes out as a push once more.

        For a client that has just started mirroring pushes through
        ``ws.subscribe`` and so missed the snapshot they are diffs against.
        """
        self._subscribe()

    def is_homed(self) -> bool:
        """Check whether Klipper currently reports x/y/z all homed.

        Returns:
            True if ``REQUIRED_HOMED_AXES`` is a subset of the live
            ``homed_axes`` reported by Klipper's ``toolhead`` object.
        """
        return self.homed_axes >= REQUIRED_HOMED_AXES

    @property
    def homed_axes(self) -> frozenset[str]:
        """Gantry axes Klipper's ``toolhead`` reports homed; none unless ready."""
        return self._homed_axes if self.klippy_ready else frozenset()

    @property
    def klippy_state(self) -> str:
        """Klippy's state: ``ready``, ``startup``, ``shutdown``, ``error``...

        ``unknown`` until Moonraker first reports it (issue #303).
        """
        return self._klippy_state

    @property
    def klippy_message(self) -> str:
        """Klippy's ``webhooks.state_message``, e.g. a shutdown's reason."""
        return self._klippy_message

    @property
    def klippy_ready(self) -> bool:
        """Whether Klippy is ``ready``; until then no live state is trusted.

        A shut-down or disconnected Klippy sends no updates, so the last
        reported homed axes and positions may no longer hold (issue #258).
        Before Moonraker reports a state it is ``unknown``, not ready
        (issue #303).
        """
        return self._klippy_state == "ready"

    @property
    def _live_view(self) -> dict[str, dict[str, Any]]:
        return self._live if self.klippy_ready else {}

    def on_klippy_state_change(self, callback: Callable[[str], None]) -> None:
        """Register a callback invoked whenever :attr:`klippy_state` changes.

        Args:
            callback: Called with the new state, on the WebSocket client's
                background thread (see :meth:`on_print_state_change`).
        """
        self._klippy_state_callbacks.append(callback)

    def _set_klippy_state(self, state: str, message: str) -> None:
        changed = state != self._klippy_state
        self._klippy_state, self._klippy_message = state, message
        if changed:
            for callback in self._klippy_state_callbacks:
                callback(state)

    def is_plate_homed(self, plate: str) -> bool:
        """Check Klipper's live homed state for one plate (issue #140).

        Args:
            plate: Plate name (``plate1``...).

        Returns:
            True only if ``_PLATE_STATE`` flags it homed and its stepper is
            still enabled. False for a plate Klipper doesn't know.
        """
        return live_plate_homed(self._live_view, plate)

    def is_plunger_homed(self) -> bool:
        """Check Klipper's live homed state for the plunger (issue #140).

        Returns:
            True only if ``_PIPETTE_STATE.homed`` is set and
            ``pipette_stepper`` is still enabled.
        """
        return live_plunger_homed(self._live_view)

    def axis_position(self, letter: str) -> float | None:
        """Live raw position of a G-code axis, e.g. a plate's (issue #140).

        Args:
            letter: G-code axis letter (``V``, ``P``...).

        Returns:
            ``gcode_move.position`` at the letter's ``axis_map`` index, or
            None while the letter isn't bound (or nothing was reported yet).
        """
        return live_axis_position(self._live_view, letter)

    @property
    def axis_config(self) -> AxisConfig:
        """Klipper's plate and plunger axis configuration (issue #138).

        Queried from Moonraker on first read after :meth:`start` or a Klipper
        restart, then cached: it only changes when Klipper reloads its config.
        A failed query isn't cached and reads as "not configured".
        """
        if self._axis_config is None:
            request = self.mrr.printer_objects_query({
                PLATE_CFG_OBJECT: None,
                PIPETTE_CFG_OBJECT: None,
                "configfile": ["settings"],
            })
            try:
                status = self.client.send_jsonrpc(request)["result"]["status"]
                config = parse_axis_config(as_dict(status))
            except Exception:
                logger.warning(
                    "Could not read plate/plunger axis config from Klipper",
                    exc_info=True,
                )
                return AxisConfig()
            self._axis_config = config
            if config.outputs:
                self._subscribe()
        return self._axis_config

    def safety_variable(self, variable: str) -> bool | None:
        """One of Klipper's ``_SAFETY`` switches (issues #309, #388).

        Read regardless of Klippy's state, since a shutdown keeps it and
        only a restart (which clears it here) resets it.

        Args:
            variable: The ``_SAFETY`` variable, e.g. ``descent_check``.

        Returns:
            Klipper's value, or None while it hasn't reported it: not yet,
            or a Klipper without the variable.
        """
        value = self._live.get(SAFETY_OBJECT, {}).get(variable)
        return None if value is None else bool(value)

    def on_safety_change(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked whenever a ``_SAFETY`` switch changes.

        Args:
            callback: Called with no arguments, on the WebSocket client's
                background thread (see :meth:`on_print_state_change`).
        """
        self._safety_callbacks.append(callback)

    def _safeties(self) -> dict[str, Any]:
        return dict(self._live.get(SAFETY_OBJECT, {}))

    def _notify_safety(self, before: dict[str, Any]) -> None:
        if self._safeties() != before:
            for callback in self._safety_callbacks:
                callback()

    def output_value(self, name: str) -> float | None:
        """Live state of a named output: 0/1 for a pin, 0-1 for a fan.

        Args:
            name: The output's section name.

        Returns:
            Klipper's last reported value, or None while unknown (nothing
            reported yet, or Klipper isn't ready).
        """
        return live_output_values(self._live_view).get(name)

    def _on_gcode_response(self, params: Any) -> None:  # ruff:ignore[any-type]
        """Remember Klipper's last error line (``!! ...``).

        Args:
            params: ``[line]``, as Moonraker sends ``notify_gcode_response``.
        """
        for line in cast("list[Any]", params) if isinstance(params, list) else []:
            if isinstance(line, str) and line.startswith("!! "):
                self._gcode_error = line.removeprefix("!! ")

    def _on_klippy_ready(self, params: Any) -> None:  # ruff:ignore[any-type]
        """Drop the cached axis config; Klipper may have a new config file.

        Klipper's restart also dropped Moonraker's status subscription, so
        it is renewed too, or every live field stays frozen at the restart.

        Args:
            params: Notification params (unused).
        """
        del params
        self._axis_config = None
        # A restarted Klippy has homed nothing: drop the old state rather
        # than trust it until the new snapshot arrives.
        self._homed_axes = frozenset()
        safeties = self._safeties()
        self._live.clear()
        self._notify_safety(safeties)
        self._set_klippy_state("ready", "")
        # Handlers run on the client's event loop, which send_jsonrpc waits on.
        self._spawn(self._resubscribe_and_rediscover)

    def _resubscribe_and_rediscover(self) -> None:
        """Subscribe again, then re-read the config, which subscribes outputs."""
        self._subscribe()
        _ = self.axis_config

    @property
    def print_state(self) -> str:
        """The last known Klipper ``print_stats.state`` value."""
        return self._print_state

    @property
    def print_message(self) -> str:
        """Klipper's error text for the current or last print.

        ``print_stats.message``, else the last ``"!! "`` gcode response since
        the print started (issue #187).
        """
        return self._print_message or self._gcode_error

    @property
    def gcode_error(self) -> str:
        """The last ``"!! "`` gcode response since :meth:`clear_gcode_error`."""
        return self._gcode_error

    def clear_gcode_error(self) -> None:
        """Forget the last ``"!! "`` response: a new job is starting.

        A short job's ``printing`` may never be pushed (issue #356), so the
        service clears it before each immediate job starts.
        """
        self._gcode_error = ""

    @property
    def display_message(self) -> str:
        """The last ``M117`` message (``display_status.message``)."""
        return self._display_message

    @property
    def progress(self) -> float | None:
        """How far through its G-code file the job is, 0 to 1, or None.

        Klipper's ``virtual_sdcard.progress``: the file position over its
        size, so an estimate, not time.
        """
        return self._progress

    def on_progress_change(self, callback: Callable[[float], None]) -> None:
        """Register a callback invoked whenever ``progress`` changes.

        Args:
            callback: Called with the new progress, from the WebSocket
                client's background thread (see `on_print_state_change`).
        """
        self._progress_callbacks.append(callback)

    def on_print_state_change(self, callback: Callable[[str], None]) -> None:
        """Register a callback invoked whenever ``print_stats.state`` changes.

        Args:
            callback: Called with the new state string. Invoked from the
                WebSocket client's background thread, not the caller's event
                loop — callers that need to touch asyncio state must
                marshal back via ``asyncio.run_coroutine_threadsafe``.
        """
        self._print_state_callbacks.append(callback)

    def _on_status_update(self, params: Any) -> None:  # ruff:ignore[any-type]
        """Handle a ``notify_status_update`` push from Moonraker.

        Args:
            params: Notification params, typically ``[status_dict,
                eventtime]``.
        """
        if not params:
            return
        candidate = cast("list[Any]", params)[0] if isinstance(params, list) else params
        status = as_dict(candidate)
        if status:
            self._apply_status(status)

    def _apply_status(self, status: dict[str, Any]) -> None:
        """Update cached state from a Moonraker status dict.

        Args:
            status: Mapping of object name to its updated fields, as
                returned by both ``printer.objects.subscribe``'s initial
                response and subsequent ``notify_status_update`` pushes.
        """
        toolhead = as_dict(status.get("toolhead"))
        homed_axes = toolhead.get("homed_axes")
        if isinstance(homed_axes, str):
            self._homed_axes = frozenset(homed_axes)
        elif isinstance(homed_axes, list):
            self._homed_axes = frozenset(
                str(axis) for axis in cast("list[Any]", homed_axes)
            )

        merge_live_axes(self._live, status)
        merge_live_outputs(self._live, status)
        if SAFETY_OBJECT in status:
            safeties = self._safeties()
            self._live.setdefault(SAFETY_OBJECT, {}).update(
                as_dict(status[SAFETY_OBJECT])
            )
            self._notify_safety(safeties)

        webhooks = as_dict(status.get("webhooks"))
        state, message = webhooks.get("state"), webhooks.get("state_message")
        if isinstance(state, str) or isinstance(message, str):
            self._set_klippy_state(
                state if isinstance(state, str) else self._klippy_state,
                message if isinstance(message, str) else self._klippy_message,
            )

        # Before print_stats: a pause's reason arrives with or before it.
        display = as_dict(status.get("display_status")).get("message")
        if isinstance(display, str):
            self._display_message = display
        elif "display_status" in status and display is None:
            self._display_message = ""

        progress = as_dict(status.get("virtual_sdcard")).get("progress")
        if isinstance(progress, (int, float)) and progress != self._progress:
            self._progress = float(progress)
            for callback in self._progress_callbacks:
                callback(self._progress)

        print_stats = as_dict(status.get("print_stats"))
        message = print_stats.get("message")
        if isinstance(message, str):
            self._print_message = message
        new_state = print_stats.get("state")
        if isinstance(new_state, str) and new_state != self._print_state:
            if new_state == "printing":
                self._gcode_error = ""
            self._print_state = new_state
            for callback in self._print_state_callbacks:
                callback(new_state)

    # ==================== Tip/liquid persistence ====================

    def load_tip_liquid_state(self) -> dict[str, Any]:
        """Read persisted tip/liquid state from Moonraker's database.

        Returns:
            Mapping of the keys that had a stored value (``tip_state``,
            ``has_liquid``, ``current_liquid``) to their stored value.
            Keys with no prior stored value (e.g. first run, or a value
            persisted before this combined-key format) are omitted.
        """
        try:
            response = self.client.send_jsonrpc(
                self.mrr.server_database_get_item(DB_NAMESPACE, DB_KEY_TIP_LIQUID_STATE)
            )
            value = response["result"]["value"]
        except Exception:
            logger.info("No persisted tip/liquid state (first run?)")
            return {}

        if not isinstance(value, dict):
            logger.warning("Persisted tip/liquid state is not a mapping; ignoring")
            return {}
        return cast("dict[str, Any]", value)

    def save_tip_liquid_state(
        self,
        tip_state: str,
        has_liquid: bool,
        current_liquid: str | None,
    ) -> None:
        """Persist tip/liquid state to Moonraker's database.

        One combined write rather than one per field -- matching
        ``save_tip_presence``'s shape below.

        Args:
            tip_state: ``TipState`` value (as a string) to store.
            has_liquid: Whether liquid is currently in the tip.
            current_liquid: Name of the currently active liquid profile, or
                None.
        """
        self.client.send_jsonrpc(
            self.mrr.server_database_post_item(
                DB_NAMESPACE,
                DB_KEY_TIP_LIQUID_STATE,
                {
                    DB_KEY_TIP_STATE: tip_state,
                    DB_KEY_HAS_LIQUID: has_liquid,
                    DB_KEY_CURRENT_LIQUID: current_liquid,
                },
            )
        )

    def load_tip_presence(self) -> dict[str, Any]:
        """Read persisted per-tipbox consumed-position maps.

        Returns:
            Mapping of tipbox location name to its stored record, as produced
            by ``TipBoxManager.snapshot``. Empty on the first run, or if the
            stored value is not a mapping.

        Note:
            Never raises. A tipbox with no stored state is simply treated as
            full, which is the safe direction -- the operator is told a box is
            fuller than it is, not emptier.
        """
        try:
            response = self.client.send_jsonrpc(
                self.mrr.server_database_get_item(DB_NAMESPACE, DB_KEY_TIP_PRESENCE)
            )
            value = response["result"]["value"]
        except Exception:
            logger.info("No persisted tip presence (first run?)")
            return {}

        if not isinstance(value, dict):
            logger.warning("Persisted tip presence is not a mapping; ignoring")
            return {}

        return cast("dict[str, Any]", value)

    def save_tip_presence(self, snapshot: dict[str, Any]) -> None:
        """Persist per-tipbox consumed-position maps.

        Args:
            snapshot: Mapping of tipbox location name to its record, as
                produced by ``TipBoxManager.snapshot``. Each record carries the
                plate dimensions alongside the presence map so a reshaped box
                can be detected on restore rather than silently misapplied.
        """
        self.client.send_jsonrpc(
            self.mrr.server_database_post_item(
                DB_NAMESPACE, DB_KEY_TIP_PRESENCE, snapshot
            )
        )


def _start_daemon_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True).start()
