"""Core orchestration object for the ``tapd`` daemon.

``AutoPipetteService`` owns the single Moonraker connection (``client``/
``mrr``), the domain layer (``_autopipette``/``gcode_manager``), and
exposes an async API that ``ControlServer`` dispatches control-plane
JSON-RPC requests to. It also owns the "current run" bookkeeping that
replaces the kiosk's old subprocess-exit-code heuristic with real Moonraker
``print_stats`` transitions (see ``daemon/moonraker_state.py``).

Migration Phase 4 (see CLAUDE.md's ports-and-adapters notes) removed cmd2
from this class entirely: it used to construct and delegate to a
``HeadlessTapShell`` (a ``cmd2.Cmd`` subclass) for all of this. Now it
builds ``AutoPipette``/``WebSocketClient``/``GCodeManager`` directly. A
standalone ``cmd2`` shell built on this same class once existed
(``cli/tap_shell.py``'s ``TriccaAutoPipetteShell``, removed in issue #39
once ``RemoteTapShell`` reached full command parity); a caller that wants
a zero-daemon REPL today drives this class's plain sync API
(``connect()``/``disconnect()``/``run_protocol_blocking()``) directly from
a plain Python shell or script, while the daemon drives the async
``start()``/``stop()`` equivalents from its own event loop.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import logging
import math
import os
import shlex
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urljoin, urlsplit

from cmd2 import Cmd2ArgumentParser
from pydantic import BaseModel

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
    SetArgs,
    SetTipsArgs,
    TAPCmdParsers,
    TipsArgs,
    TriggerArgs,
    UnloadLocationsArgs,
    VolToMmArgs,
    WaitArgs,
    args_from_namespace,
)
from tricca_autopipette.core.autopipette import AutoPipette
from tricca_autopipette.core.calibration import (
    CALIBRATION_LIQUID,
    CalibrationPoint,
    CalibrationSession,
    CalibrationStep,
    default_targets,
    mass_to_volume_ul,
)
from tricca_autopipette.core.config_writer import (
    HIGH_RISK_BOUNDS,
    high_risk_bounds,
    set_config_value,
    set_config_values,
)
from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.gcode_manager import GCodeManager, render_gcode
from tricca_autopipette.core.json_config_manager import JsonConfigManager
from tricca_autopipette.core.location_manager import LocationManager
from tricca_autopipette.core.pipette_constants import (
    ConfigKey,
    CoordinateSystem,
    DefaultFilenames,
    DefaultPaths,
    HomingTargets,
    LocalConfigRoots,
)
from tricca_autopipette.core.pipette_exceptions import (
    NotALocationError,
    NotHomedError,
)
from tricca_autopipette.core.pipette_models import (
    AbsolutePlunger,
    FluidDisplacement,
    GantryKinematics,
    PipetteSyringeKinematics,
    ServoConfig,
    SystemConfig,
    TipState,
)
from tricca_autopipette.core.plates import Plate, PlateParams, TipBox
from tricca_autopipette.core.splits import parse_splits_spec
from tricca_autopipette.core.traversal import parse_well_ranges, well_id_to_rc
from tricca_autopipette.core.volume_converter import VolumeConverter
from tricca_autopipette.core.well import StrategyType, Well
from tricca_autopipette.daemon.interlock import (
    InterlockRefusal,
    parse_interlock_refusal,
)
from tricca_autopipette.daemon.interlock_model import InterlockModel
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    MoonrakerStateTracker,
    PlateAxis,
)
from tricca_autopipette.moonraker.moonraker_requests import MoonrakerRequests
from tricca_autopipette.moonraker.websocket_client import (
    JsonRpcError,
    WebSocketClient,
    as_dict,
)

logger = logging.getLogger(__name__)

WEBSOCKET_TIMEOUT_SECONDS = 10

#: Shared message for diagnostic methods that require an active Moonraker
#: connection (as opposed to `output_gcode`'s own "no client at all" case,
#: which degrades gracefully instead -- see its docstring).
_NOT_CONNECTED_MSG = "WebSocket not connected. Cannot communicate with pipette."
_NO_PLATES_MSG = "No plates configured in Klipper (no _PLATE_CFG)."

#: Moonraker gcodes subfolder holding immediate jobs, each named from a hash
#: of its G-code so a repeated press reuses the file (issue #353).
JOB_CACHE_DIR = "tap_cache"

#: Jog steps in mm, seeded on connect for the D-pad and plate jogs.
#: They match the kiosk Move page's step buttons (``.step-btn`` in
#: ``index.html``); a test keeps the two in step.
KIOSK_JOG_STEPS_MM = (0.1, 1.0, 10.0)


def job_cache_name(text: str) -> str:
    r"""Name an immediate job's file on Moonraker from its G-code (#353).

    Args:
        text: The file's full text.

    Returns:
        ``tap_cache/<first 16 hex digits of its SHA-256>.gcode``.

    Example:
        >>> job_cache_name("G28\n")
        'tap_cache/8080cd1d636d28b2.gcode'
    """
    return f"{JOB_CACHE_DIR}/{sha256(text.encode()).hexdigest()[:16]}.gcode"


def job_poll_delays(first_ms: int, max_ms: int) -> Iterator[float]:
    """Seconds to wait before each poll of a pending job (issue #356).

    Doubles from ``first_ms`` up to ``max_ms``, then stays there.

    Args:
        first_ms: The first wait, in ms.
        max_ms: The longest wait, in ms.

    Yields:
        Each wait, in seconds.

    Example:
        >>> from itertools import islice
        >>> list(islice(job_poll_delays(100, 1000), 6))
        [0.1, 0.2, 0.4, 0.8, 1.0, 1.0]
    """
    delay = min(first_ms, max_ms)
    while True:
        yield delay / 1000
        delay = min(delay * 2, max_ms)


#: Klipper's ``print_stats.state`` when a job has ended, as ``last_job``
#: reports it (Moonraker history's words, which clients already check).
_JOB_ENDS = {"complete": "completed", "error": "error", "cancelled": "cancelled"}


#: Set for the duration of AutoPipetteService.validate_protocol's dry-run
#: replay (issue #36). Checked directly by require_homed/
#: persist_tip_liquid_state/persist_tip_presence so all three no-op the same
#: way -- one mechanism, not three -- letting validation run on an unhomed
#: machine and never durably persist anything. A ContextVar rather than a
#: plain instance attribute per the issue's own decision: it's set and reset
#: within validate_protocol's own synchronous call stack (the same stack
#: every gated method it calls runs on), which is exactly what a ContextVar
#: is for -- see validate_protocol's docstring.


def _output_value(state: str, *, fan: bool) -> float | None:
    """Parse a ``trigger`` state: ``on``/``off``, or 0 to 1 for a fan.

    Args:
        state: The typed state, lower-cased.
        fan: Whether the output is a ``fan_generic``.

    Returns:
        The value to send (1/0 for on/off), or None if it isn't valid.

    Example:
        >>> _output_value("on", fan=False), _output_value("0.5", fan=True)
        (1, 0.5)
        >>> _output_value("0.5", fan=False) is None
        True
    """
    if state in ("on", "off"):
        return 1 if state == "on" else 0
    if not fan:
        return None
    try:
        value = float(state)
    except ValueError:
        return None
    return value if 0 <= value <= 1 else None


def _leading_comment(lines: list[str]) -> str:
    r"""Return a protocol's leading ``#`` comment block, its description.

    Args:
        lines: The protocol file's lines.

    Returns:
        The comment lines before the first command, ``#`` and one following
        space stripped, joined by newlines; "" if the file opens with a
        command. Blank lines before the first comment are skipped.

    Example:
        >>> _leading_comment(["", "# Add water.", "#", "# One box.", "home all"])
        'Add water.\n\nOne box.'
    """
    comment: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line.startswith("#"):
            if line or comment:
                break
            continue
        comment.append(line[1:].removeprefix(" "))
    return "\n".join(comment).strip()


# The safeties `set_safety` can turn off (issue #309).
SAFETIES = (
    "descent_check",
    "drawer_check",
    "plate_raise",
    "z_max",
    "xy_travel_height",
)
# Those Klipper holds, by their plate-macros.cfg `_SAFETY` variable: I2
# (#309), and I1/I4's tip-height checks, whose tip raise tapd skips (#388).
KLIPPER_SAFETIES = {"descent_check": "descent_check", "plate_raise": "plate_z_check"}

_dry_run: ContextVar[bool] = ContextVar("dry_run", default=False)


class RunAlreadyActiveError(Exception):
    """Raised when a run is requested while another run is in progress."""


class SafetyOffError(Exception):
    """Raised when a run is requested while a safety is turned off (#309)."""


class TipBelowTravelHeightError(ValueError):
    """Raised for an XY jog with the tip below ``travel_z`` or at unknown Z (#297).

    A ``ValueError`` so validation reports it as before; its own type lets
    the kiosk answer 409, a precondition the operator clears, not a bad value.
    """


class RunCancelledError(Exception):
    """Raised when a run is cancelled before its G-code reaches Moonraker."""


@dataclass
class RunStatus:
    """Status of the daemon's current (or most recent) protocol run.

    Attributes:
        status: One of "idle", "running", "done", "error".
        message: Human-readable status detail.
        run_id: Unique identifier for the run, or None if idle.
        filename: Protocol filename for the run, or None if idle.
        refusal: The Klipper interlock refusal behind this status (a print
            ended by one, or a refused resume), or None (issue #150).
        paused: Whether Klipper has the running print paused, at a ``break``
            or an empty tipbox, waiting for Resume.
        progress: How far through the uploaded G-code the print is, 0 to 1
            (Klipper's ``virtual_sdcard.progress``), or None before it starts.
        started: Whether Klipper has reported this run's print as printing.
            False while tapd is still preparing the G-code, when there is
            no print to pause yet.
    """

    status: Literal["idle", "running", "done", "error"]
    message: str = ""
    run_id: str | None = None
    filename: str | None = None
    refusal: InterlockRefusal | None = None
    paused: bool = False
    progress: float | None = None
    started: bool = False

    def to_dict(self) -> dict[str, Any]:
        """The JSON shape of ``run.status`` and ``notify_run_status``.

        Returns:
            Every field (``refusal`` as a dict or None) plus
            ``config_locked``.
        """
        return {**asdict(self), "config_locked": self.config_locked}

    @property
    def config_locked(self) -> bool:
        """Whether config changes are refused because a run is active."""
        return self.status == "running"


@dataclass
class _PendingJob:
    """An immediate job started on Klipper, not yet finished (issue #187).

    Attributes:
        filename: The G-code file's name, relative to the gcodes root.
        on_complete: Run if the job completes, or None.
    """

    filename: str
    on_complete: Callable[[], None] | None


@dataclass
class CommandResult:
    """Outcome of one typed command dispatched to ``AutoPipetteService``.

    The common return type for the structured, per-command methods (e.g.
    :meth:`AutoPipetteService.move`) that are gradually replacing the
    ``shell.exec``/cmd2-text-dispatch path. Adapters (cmd2 ``do_*`` methods,
    ``ControlServer``'s JSON-RPC dispatch) render ``message``/``data``
    directly rather than inferring success from captured stdout.

    Attributes:
        ok: True if the command completed as a normal (if possibly
            no-op) outcome. False for an expected "nothing to do" result
            (e.g. a relative move with all-zero offsets) -- genuine errors
            are raised as exceptions instead, not encoded here.
        message: Human-readable summary.
        data: Optional structured payload, or None.
    """

    ok: bool
    message: str
    data: dict[str, Any] | None = None


def require_homed(
    command_name: str,
) -> Callable[[Callable[..., CommandResult]], Callable[..., CommandResult]]:
    """Decorator factory: block an ``AutoPipetteService`` method until homed.

    Replaces ``HeadlessTapShell``'s ``_homed_interlock_hook`` (a cmd2
    postparsing hook, only reachable via cmd2 dispatch) with a check at
    the actual point of business logic -- works identically whether the
    method is reached via the interactive/``shell.exec`` cmd2 path, the
    protocol-file dispatch loop (Phase 2), or directly from
    ``ControlServer`` (Phase 1), none of which have to know about it.
    Raises :class:`NotHomedError` instead of the hook's ``stop=True`` +
    ``last_blocked_command`` side channel, so every caller gets one
    unambiguous signal instead of having to poll a mutable flag.

    Always checks before the wrapped method's own body runs, including
    before any "soft precondition" short-circuit (e.g. an all-zero
    relative move) the method itself might otherwise check first --
    consistent behavior across every gated method beats optimizing the
    homed check away for a no-op input.

    Short-circuited entirely (never even reads ``moonraker_state``) while
    :data:`_dry_run` is set -- issue #36's ``validate_protocol`` needs gated
    commands to run during a dry-run replay of an unhomed machine, since
    checking a file at the bench or in CI was the whole point.

    Args:
        command_name: Name to include in the raised ``NotHomedError``'s
            message (e.g. "move", or "pipette" for ``transfer``).

    Returns:
        Decorator wrapping the method with the homed check.
    """

    def decorator(
        func: Callable[..., CommandResult],
    ) -> Callable[..., CommandResult]:
        @functools.wraps(func)
        def wrapper(
            self: AutoPipetteService,
            *args: Any,  # ruff:ignore[any-type]
            **kwargs: Any,  # ruff:ignore[any-type]
        ) -> CommandResult:
            if not _dry_run.get():
                # Deliberate: the flag is the service's own state.
                if self._homing_invalidated:  # pyright: ignore[reportPrivateUsage]
                    raise NotHomedError(
                        command_name,
                        "Homing invalidated by a pipette/gantry/system config change",
                    )
                homed = (
                    self.moonraker_state is not None and self.moonraker_state.is_homed()
                )
                if not homed:
                    raise NotHomedError(command_name)
            return func(self, *args, **kwargs)

        return wrapper

    return decorator


def require_plunger_homed(
    command_name: str,
) -> Callable[[Callable[..., CommandResult]], Callable[..., CommandResult]]:
    """Decorator factory: block a stage-2 plunger move until P is homed.

    Issue #140, applied by issue #147 to every command that moves the
    syringe. Does nothing at stage 1 or without a P axis. At stage 2, outside
    a protocol batch, it first re-seeds the plunger model from live Klipper
    state (:meth:`AutoPipetteService._sync_plunger`: ``_PIPETTE_STATE.homed``
    and the stepper still enabled, then the reported P position), and
    refuses if the plunger isn't homed. Inside a batch the model carries over
    from the previous line, so a ``home pipette`` line earlier in the same
    protocol counts. During a dry run the model reads an unhomed plunger as
    ``0``, so nothing refuses, like :func:`require_homed`. An early,
    friendly refusal only: Klipper's ``G1`` wrapper (rule I6) and soft
    limits are the authority. Doesn't check the
    gantry: the plunger moves it gates are already ``require_homed``.

    A plunger target can be refused mid-command (outside the limits), after
    other G-code was buffered; outside a batch that G-code is discarded, so
    it can't ride along with the next command (a batch is rolled back by
    ``domain_state_snapshot`` instead).

    Args:
        command_name: Name to include in the raised ``NotHomedError``.

    Returns:
        Decorator wrapping the method with the plunger homed check.
    """

    def decorator(
        func: Callable[..., CommandResult],
    ) -> Callable[..., CommandResult]:
        @functools.wraps(func)
        def wrapper(
            self: AutoPipetteService,
            *args: Any,  # ruff:ignore[any-type]
            **kwargs: Any,  # ruff:ignore[any-type]
        ) -> CommandResult:
            # Deliberate: the plunger model is the service's own state.
            ap = self._autopipette  # pyright: ignore[reportPrivateUsage]
            batch = self.gcode_manager.is_batch_mode
            if not batch:
                self._sync_plunger()  # pyright: ignore[reportPrivateUsage]
            if ap.plunger is not None and ap.plunger.position_mm is None:
                raise NotHomedError(command_name, "Plunger not homed")
            try:
                return func(self, *args, **kwargs)
            except BaseException:
                if not batch:
                    ap.get_gcode()
                raise

        return wrapper

    return decorator


def refuse_while_running(
    func: Callable[..., CommandResult],
) -> Callable[..., CommandResult]:
    """Decorator: refuse a config change while a protocol run is active.

    Returns `AutoPipetteService.config_lock_refusal`'s ``ok=False`` result
    (``data={"reason": "run_active"}``) instead of calling the method, so the
    refusal is explicit and machine-readable rather than silent (issue #33).

    Args:
        func: The ``AutoPipetteService`` method to wrap.

    Returns:
        The wrapped method.
    """

    @functools.wraps(func)
    def wrapper(self: AutoPipetteService, *args: Any, **kwargs: Any) -> CommandResult:  # ruff:ignore[any-type]
        return self.config_lock_refusal() or func(self, *args, **kwargs)

    return wrapper


def refuse_print_during_run(
    func: Callable[..., CommandResult],
) -> Callable[..., CommandResult]:
    """Decorator: refuse a command that would start a print during a run.

    Outside a batch a command's G-code is started as its own print. Klipper
    accepts that while the run is paused, dropping the paused file, so the
    command is refused before it changes any state (issue #263). Goes
    outermost on every method that calls
    :meth:`AutoPipetteService.output_gcode`. Protocol lines and dry runs
    only buffer, so they pass; so does a service with no Moonraker client
    (``tapd --no-connect``), which starts no print.

    Args:
        func: The ``AutoPipetteService`` method to wrap.

    Returns:
        The wrapped method, which raises `RunAlreadyActiveError`.
    """

    @functools.wraps(func)
    def wrapper(self: AutoPipetteService, *args: Any, **kwargs: Any) -> CommandResult:  # ruff:ignore[any-type]
        status = self.get_status()
        if (
            status.config_locked
            and self.client is not None
            and not self.gcode_manager.is_batch_mode
            and not _dry_run.get()
        ):
            raise RunAlreadyActiveError(
                f"A protocol is {'paused' if status.paused else 'running'} "
                f"({status.filename}): cancel it before sending commands."
            )
        return func(self, *args, **kwargs)

    return wrapper


def _reset_wells_dip(plate: Plate) -> None:
    """Set every well of ``plate`` back to its ``dip_top`` (issue #323)."""
    for well in plate.wells:
        well.dip_curr = well.dip_top


#: Commands the kiosk's command entry (`AutoPipetteService.command`) may run:
#: motion, tips, pipetting and `reset_dip`. Config edits, file writes, raw
#: G-code, triggers and `break` stay `tap` and protocol-file only.
_KIOSK_COMMANDS = frozenset({
    "init",
    "home",
    "move",
    "move_loc",
    "move_rel",
    "plate_move",
    "plates_out",
    "plate_shake",
    "aspirate",
    "dispense",
    "pipette",
    "next_tip",
    "eject_tip",
    "dispose_tip",
    "change_tip",
    "reset_dip",
    "vol_to_mm",
})


#: The liquid fields the Settings page edits: every numeric `LiquidProfile`
#: override (low-risk, so no bounds beyond the model's own).
_LIQUID_SETTING_KEYS = (
    "viscosity_cP",
    "density_g_ml",
    "speed_aspirate",
    "speed_dispense",
    "wait_aspirate_ms",
    "wait_dispense_ms",
    "prewet_cycles",
    "prewet_vol_ul",
    "pre_air_gap_ul",
    "post_air_gap_ul",
)


def _setting_fields(
    model: BaseModel,
    keys: Iterable[str],
    source: tuple[str, str, str] | None,
    lead_mm: float,
) -> list[dict[str, Any]]:
    """Describe `model`'s fields for `AutoPipetteService.settings`.

    Args:
        model: The live model the values are read from.
        keys: Dotted field paths within `model`.
        source: `JsonConfigManager.setting_source`'s answer; None yields no
            fields, since there is nowhere to write them.
        lead_mm: The active pipette's screw lead, which scales the syringe
            motor bounds (`high_risk_bounds`).

    Returns:
        One field dict per key (see `AutoPipetteService.settings`).
    """
    if source is None:
        return []
    category, filename, prefix = source
    rows: list[dict[str, Any]] = []
    for key in keys:
        owner: object = model
        *parents, leaf = key.split(".")
        for part in parents:
            owner = getattr(owner, part)
        low, high = high_risk_bounds(type(owner), leaf, lead_mm) or (None, None)  # type: ignore[arg-type]
        rows.append({
            "key": key,
            "value": getattr(owner, leaf),
            "min": low,
            "max": high,
            "category": category,
            "filename": filename,
            "key_path": prefix + key,
        })
    return rows


def _pipette_state_triple(autopipette: AutoPipette) -> tuple[str, bool, str]:
    """Build the tip/liquid triple persisted to Moonraker's DB.

    One function so :func:`persist_tip_liquid_state`,
    :meth:`AutoPipetteService._apply_persisted_state`, and
    :meth:`AutoPipetteService.domain_state_snapshot`'s rollback can't
    independently drift out of sync on the tuple's shape -- they previously
    each built it inline.

    Args:
        autopipette: The domain object to read state off of.

    Returns:
        ``(tip_state.value, has_liquid, active_liquid)``.
    """
    state = autopipette.state
    return (state.tip_state.value, state.has_liquid, autopipette.active_liquid)


def persist_tip_liquid_state(
    func: Callable[..., CommandResult],
) -> Callable[..., CommandResult]:
    """Decorator: persist tip/liquid state to Moonraker's DB if it changed.

    Replaces ``HeadlessTapShell``'s ``_persist_tip_liquid_state_hook`` (a
    cmd2 postcmd hook) the same way :func:`require_homed` replaces the
    interlock hook -- applied directly to the state-mutating methods that
    need it, rather than firing generically after every cmd2 command.
    This also closes a real gap the hook left behind once Phase 1/2 gave
    these methods non-cmd2 call paths: a ``pipette.next_tip`` RPC call or
    a protocol-file line never went through cmd2 dispatch at all, so the
    hook never ran for them and tip/liquid state silently stopped
    persisting on those paths -- this decorator persists regardless of
    which path called the method.

    Runs in a ``finally`` block, so state is persisted even if the
    wrapped method raises partway through (e.g. a chunked ``pipette()``
    transfer erroring after already picking up a tip) -- physical reality
    (a tip is or isn't attached) doesn't roll back just because a later
    step failed.

    While :attr:`AutoPipetteService.gcode_manager`'s ``is_batch_mode`` is
    true (i.e. inside :meth:`AutoPipetteService.domain_state_snapshot`'s
    protocol-file dispatch loop), the write is deferred entirely rather
    than fired per line: nothing physical has happened yet at that point
    (no G-code has uploaded), so persisting mid-batch would just have to be
    undone again by a compile-time rollback. ``domain_state_snapshot``
    itself flushes once the outcome is known instead -- see its docstring.

    Also skipped entirely while :data:`_dry_run` is set (issue #36) --
    ``validate_protocol`` already wraps its replay in batch mode, so this is
    belt-and-suspenders with that deferral, but checking the same flag
    ``require_homed`` checks keeps all three decorators' dry-run behavior
    driven by one mechanism rather than two.

    Args:
        func: The ``AutoPipetteService`` method to wrap.

    Returns:
        The wrapped method.
    """

    @functools.wraps(func)
    def wrapper(self: AutoPipetteService, *args: Any, **kwargs: Any) -> CommandResult:  # ruff:ignore[any-type]
        try:
            return func(self, *args, **kwargs)
        finally:
            # This decorator is part of AutoPipetteService's own implementation
            # (same module, applied only to its methods), so reaching into the
            # service's privates here is deliberate rather than an outside
            # caller breaking encapsulation.
            if not _dry_run.get() and not self.gcode_manager.is_batch_mode:
                self._flush_tip_liquid_state()  # pyright: ignore[reportPrivateUsage]

    return wrapper


def persist_tip_presence(
    func: Callable[..., CommandResult],
) -> Callable[..., CommandResult]:
    """Decorator: persist per-tipbox consumed positions if they changed.

    The sibling of :func:`persist_tip_liquid_state`, for the *other* piece of
    state Klipper has no notion of: which tip positions are still occupied.
    Applied directly to the methods that consume or redeclare tips, so every
    call path -- control-plane RPC, protocol-file line, interactive shell --
    persists identically, the same reason the interlock is a decorator rather
    than a cmd2 hook.

    Runs in a ``finally`` block: a transfer that picks up a tip and then fails
    has still physically consumed that tip, and the record must reflect it.

    Deferred during batch mode the same way as :func:`persist_tip_liquid_state`
    -- see that decorator's docstring. Also skipped while :data:`_dry_run` is
    set, for the same reason.

    Args:
        func: The ``AutoPipetteService`` method to wrap.

    Returns:
        The wrapped method.
    """

    @functools.wraps(func)
    def wrapper(self: AutoPipetteService, *args: Any, **kwargs: Any) -> CommandResult:  # ruff:ignore[any-type]
        try:
            return func(self, *args, **kwargs)
        finally:
            # Same rationale as persist_tip_liquid_state: this decorator is
            # part of AutoPipetteService's own implementation.
            if not _dry_run.get() and not self.gcode_manager.is_batch_mode:
                self._flush_tip_presence()  # pyright: ignore[reportPrivateUsage]

    return wrapper


class AutoPipetteService:
    """Owns the Moonraker connection, domain layer, and run lifecycle.

    Attributes:
        client: WebSocket client connected (or connecting) to Moonraker, or
            None if constructed with ``connect_websocket=False``.
        mrr: Moonraker request builder.
        gcode_manager: G-code generation/buffering for this service's
            ``AutoPipette``.
        moonraker_state: Live Klipper state tracker, or None if ``client``
            is None.
    """

    def __init__(
        self,
        config_system: Path,
        config_gantry: Path | None,
        config_pipette: Path | None,
        config_locations: Path | None,
        config_liquids: Path | None,
        connect_websocket: bool = True,
        connect_local_websocket: bool = False,
    ) -> None:
        """Build the domain layer and Moonraker connection.

        Args:
            config_system: Path to master configuration file.
            config_gantry: Path to gantry configuration file (optional).
            config_pipette: Path to pipette model configuration file
                (optional).
            config_locations: Path to named locations configuration file
                (optional).
            config_liquids: Path to liquids configuration file (optional).
            connect_websocket: Whether to connect to Moonraker on startup.
            connect_local_websocket: Whether to connect to a local Moonraker
                for testing.
        """
        json_config_manager = JsonConfigManager()
        fn_system = (
            config_system.name if config_system else DefaultFilenames.CONFIG_SYSTEM
        )
        fn_gantry = (
            config_gantry.name if config_gantry else DefaultFilenames.CONFIG_GANTRY
        )
        fn_pipette = (
            config_pipette.name if config_pipette else DefaultFilenames.CONFIG_PIPETTE
        )
        fn_liquids = (
            config_liquids.name if config_liquids else DefaultFilenames.CONFIG_LIQUIDS
        )
        system_config = json_config_manager.load_configs(
            fn_system, fn_gantry, fn_pipette, fn_liquids
        )
        location_manager = LocationManager()
        self._load_locations(location_manager, system_config, config_locations)
        self._autopipette = AutoPipette(json_config_manager, location_manager)

        self.hostname = self._get_hostname()
        self.mrr = MoonrakerRequests()
        self.uri = (
            "ws://localhost/websocket"
            if connect_local_websocket
            else f"ws://{self.hostname}/websocket"
        )
        self.client: WebSocketClient | None = (
            WebSocketClient(self.uri) if connect_websocket else None
        )

        self.gcode_manager = GCodeManager(DefaultPaths.DIR_GCODE, self._autopipette)

        self.moonraker_state: MoonrakerStateTracker | None = None
        if self.client is not None:
            self.moonraker_state = MoonrakerStateTracker(self.client, self.mrr)

        self._last_persisted_state: tuple[str, bool, str | None] | None = None
        # Backs `_homing_invalidated`, set without the push it makes.
        self._homing_invalidated_flag = False
        # Safeties turned off at runtime (issue #309); never saved, so a
        # restart turns them back on.
        self._safeties_off: set[str] = set()
        # Last snapshot written to Moonraker's DB, so the decorator can skip
        # a round trip when nothing about tip occupancy changed.
        self._persisted_tip_presence: dict[str, Any] | None = None

        self._lock = asyncio.Lock()
        self._current = RunStatus(status="idle")
        # Makes a Cancel and the hand-off of a run's G-code to Moonraker
        # mutually exclusive: a Cancel before it stops the run in tapd, one
        # after it goes to Moonraker (issue #184).
        self._handoff_lock = threading.Lock()
        self._cancel_requested = False
        self._handed_off = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._broadcast_callback: Callable[[str, dict[str, Any]], None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._raw_subscriptions: set[str] = set()
        # method -> whatever handler (if any) was already registered on
        # `self.client` before subscribe_raw chained onto it -- restored by
        # unsubscribe_raw. See subscribe_raw's docstring.
        self._raw_subscription_priors: dict[str, Callable[[Any], None] | None] = {}
        # The one calibration session in progress, if any (issue #26).
        self._calibration: CalibrationSession | None = None
        # The immediate job last started, until Klipper reports how it
        # ended, and that outcome (issue #187).
        self._pending_job: _PendingJob | None = None
        self._last_job: dict[str, str] | None = None
        # The seeded kiosk button files pruning spares (issue #353).
        self._seed_names: frozenset[str] = frozenset()
        # While set, output_gcode collects each immediate job's G-code here
        # instead of running it (seeding, issue #353).
        self._capture: list[str] | None = None
        # Set once connect() is done, so seeding sees Klipper's axis config.
        self._connected_event = threading.Event()

    @staticmethod
    def _load_locations(
        location_manager: LocationManager,
        system_config: SystemConfig,
        config_locations: Path | None,
        *,
        replace: bool = False,
    ) -> None:
        """Populate the deck from the system config and the CLI override.

        Precedence, applied in order so later sources win on a name collision:

        1. The system config's ``locations`` section, if it declares any.
           Otherwise ``default_locations.json``, preserving the historical boot.
        2. ``--config-locations``, if given. This is *additive* -- it layers a
           protocol's deck on top of the machine's standing one rather than
           replacing it. Pass a full ``locations`` section in the system config
           instead if you want sole control.

        Args:
            location_manager: The manager to populate.
            system_config: The loaded system configuration.
            config_locations: Path from ``--config-locations``, or None.
            replace: Replace the current deck rather than adding to it.

        Raises:
            FileNotFoundError: If a referenced locations file doesn't exist.
            ValueError: If a locations source is invalid.
        """  # ruff: ignore[extraneous-docstring-exception]
        if system_config.locations.is_empty():
            location_manager.load_from_json(
                DefaultFilenames.CONFIG_LOCATIONS, replace=replace
            )
        else:
            location_manager.load_spec(system_config.locations.sources, replace=replace)

        if config_locations is not None:
            location_manager.load_from_json(config_locations.name)

    def _get_hostname(self) -> str:
        """Retrieve hostname from the loaded system configuration.

        Returns:
            Hostname or IP address from configuration.

        Raises:
            RuntimeError: If no hostname or IP configured.
        """
        network = self._autopipette.system_config.network
        ip_key = ConfigKey.Network.IP.lower()
        hostname_key = ConfigKey.Network.HOSTNAME.lower()
        hostname = network.get(ip_key) or network.get(hostname_key)

        if not hostname:
            raise RuntimeError(
                f"No hostname or IP configured in system.network. "
                f"Please set '{hostname_key}' or '{ip_key}' in the active "
                f"local system config (see config/README.md)."
            )
        return hostname

    def set_broadcast_callback(
        self, callback: Callable[[str, dict[str, Any]], None]
    ) -> None:
        """Register the callback used to push notifications to clients.

        Args:
            callback: Called with ``(method, params)`` whenever the daemon
                needs to push an unsolicited notification (e.g.
                ``notify_run_status``). Scheduled onto the service's event
                loop, so it may itself be a coroutine-scheduling function.
        """
        self._broadcast_callback = callback

    def connect(self) -> bool:
        """Connect to Moonraker, subscribe to state, replay the init script.

        Plain synchronous entry point for a caller with no event loop of
        its own (a zero-daemon REPL/script driving this class directly).
        :meth:`start` is the async equivalent, for the daemon.

        Returns:
            True if the Moonraker connection was established (or no
            connection was requested at all), False if it timed out.
        """
        connected = True
        if self.client is not None:
            # The kiosk's common button files (issue #353). Registered
            # before start() so it runs for the first connection too.
            self.client.on_connect(self._seed_on_connect)
            self.client.start()
            connected = self.client.wait_for_connection(WEBSOCKET_TIMEOUT_SECONDS)
            if not connected:
                logger.error(
                    "Failed to connect to Moonraker at startup; "
                    "WebSocketClient will keep retrying in the background"
                )

        if self.moonraker_state is not None:
            self.moonraker_state.start()
            self.moonraker_state.on_print_state_change(self._handle_print_state_change)
            self.moonraker_state.on_progress_change(self._handle_progress_change)
            self.moonraker_state.on_klippy_state_change(
                self._handle_klippy_state_change
            )
            self.moonraker_state.on_safety_change(self._handle_safety_change)
            persisted = self.moonraker_state.load_tip_liquid_state()
            self._apply_persisted_state(persisted)
            self._apply_persisted_tip_presence(self.moonraker_state.load_tip_presence())
            # Drawers loaded before Klipper could be read are checked now
            # (issue #142); a bad one stays loaded but can't be used.
            location_manager = self._autopipette.location_manager
            for problem in location_manager.set_axis_config(
                self.moonraker_state.axis_config
            ):
                logger.error("Drawer config rejected by Klipper's: %s", problem)

        self._run_startup_script()
        self._connected_event.set()
        return connected

    def disconnect(self) -> None:
        """Disconnect from Moonraker. Sync counterpart to :meth:`connect`."""
        if self.client is not None:
            self.client.stop()

    async def start(self) -> None:
        """Connect to Moonraker without blocking the daemon's event loop."""
        self._loop = asyncio.get_running_loop()
        await asyncio.to_thread(self.connect)

    async def stop(self) -> None:
        """Disconnect from Moonraker without blocking the daemon's event loop."""
        await asyncio.to_thread(self.disconnect)

    def _apply_persisted_state(self, values: dict[str, Any]) -> None:
        """Rehydrate tip/liquid state from a prior run.

        Args:
            values: Mapping as returned by
                ``MoonrakerStateTracker.load_tip_liquid_state`` — any subset
                of ``tip_state``/``has_liquid``/``current_liquid`` may be
                absent (e.g. first run, nothing persisted yet).
        """
        state = self._autopipette.state
        if "tip_state" in values:
            state.tip_state = TipState(values["tip_state"])
        if "has_liquid" in values:
            state.has_liquid = bool(values["has_liquid"])
        current_liquid = values.get("current_liquid")
        if current_liquid and current_liquid in self._autopipette.system_config.liquids:
            self._autopipette.switch_liquid(current_liquid)
        self._last_persisted_state = _pipette_state_triple(self._autopipette)

    def _apply_persisted_tip_presence(self, values: dict[str, Any]) -> None:
        """Rehydrate per-tipbox consumed positions from a prior run.

        Runs after the deck has been built from config, so it layers stored
        consumption onto boxes that are already registered. A box the config
        declared as partially used keeps that declaration only if no stored
        state exists for it -- the database is the more recent truth, since it
        reflects tips actually consumed since the file was written.

        Args:
            values: Mapping as returned by
                ``MoonrakerStateTracker.load_tip_presence``. Boxes absent from
                it stay as configured.
        """
        if not values:
            return

        manager = self._autopipette.location_manager.tipbox_manager
        skipped = manager.restore(values)

        if skipped:
            # Surfaced loudly: the operator's tip state is not what the
            # database thought, so those boxes are now assumed full.
            logger.warning(
                "Tipbox(es) %s were reconfigured since their state was saved; "
                "treating them as full. Check the tip inventory and correct "
                "it.",
                ", ".join(skipped),
            )

        self._persisted_tip_presence = manager.snapshot()

    def _flush_tip_liquid_state(self) -> None:
        """Write tip/liquid state to Moonraker's DB if it changed.

        The single source of truth for this write, shared by
        :func:`persist_tip_liquid_state`'s immediate (non-batch) path and
        :meth:`domain_state_snapshot`'s post-batch flush -- both compare
        against the same :attr:`_last_persisted_state` tracker, so whichever
        one actually persists the current value is the one that "wins,"
        and the other's dedup check then correctly sees nothing changed.
        """
        if self.moonraker_state is None:
            return
        snapshot = _pipette_state_triple(self._autopipette)
        if snapshot != self._last_persisted_state:
            self._last_persisted_state = snapshot
            self.moonraker_state.save_tip_liquid_state(*snapshot)

    def _flush_tip_presence(self) -> None:
        """Write per-tipbox consumed positions to Moonraker's DB if changed.

        The sibling of :meth:`_flush_tip_liquid_state`, for
        :func:`persist_tip_presence`/:meth:`domain_state_snapshot` in the
        same way.
        """
        if self.moonraker_state is None:
            return
        snapshot = self._autopipette.location_manager.tipbox_manager.snapshot()
        if snapshot != self._persisted_tip_presence:
            self._persisted_tip_presence = snapshot
            self.moonraker_state.save_tip_presence(snapshot)

    def _run_startup_script(self) -> None:
        """Replay ``core/.init_pipette`` once, mirroring interactive startup.

        Runs each line through :meth:`_dispatch_protocol_line`, the same
        per-line dispatch the protocol-file run loop uses, rather than
        cmd2's ``startup_script``/``cmdloop()`` mechanism (which this class
        no longer has access to at all, as of migration Phase 4).
        """
        startup_path = DefaultPaths.DIR_SHELL / ".init_pipette"
        if not startup_path.exists():
            return
        lines = [
            line
            for line in startup_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for line in lines:
            self._dispatch_protocol_line(line)

    def config_lock_refusal(self) -> CommandResult | None:
        """Report whether config changes are locked by an active run.

        Returns:
            None if config may change, else the ``ok=False`` result to return
            instead, with ``data={"reason": "run_active"}`` so a client can
            tell "locked" from "invalid".
        """
        if not self._current.config_locked:
            return None
        return CommandResult(
            ok=False,
            message=(
                f"Configuration is locked while a protocol is running "
                f"({self._current.filename})."
            ),
            data={"reason": "run_active"},
        )

    async def dispatch_config(self, func: Callable[[], CommandResult]) -> CommandResult:
        """`dispatch` a config change, refusing at once if a run is active.

        Checks before waiting on the dispatch lock, which a run holds for its
        whole replay, so a refused change comes back immediately instead of
        after the replay.

        Args:
            func: A zero-argument callable wrapping a config-change method.

        Returns:
            The refusal, or whatever ``func`` returns.
        """
        return self.config_lock_refusal() or await self.dispatch(func)

    async def dispatch(self, func: Callable[[], CommandResult]) -> CommandResult:
        """Run one synchronous typed command method under the dispatch lock.

        ``ControlServer`` calls this for every structured (``movement.*``
        and successors) RPC method so they serialize against
        ``_run_protocol`` -- without this, a ``move`` request arriving
        mid-protocol could race with G-code generation on the same
        ``AutoPipette``/``GCodeManager`` state.

        Args:
            func: A zero-argument callable wrapping one of the typed command
                methods below, e.g. ``lambda: self.move(args)``.

        Returns:
            Whatever ``func`` returns.
        """

        def seeded() -> CommandResult:
            self._seed_drawer_model()
            return func()

        async with self._lock:
            return await asyncio.to_thread(seeded)

    def _seed_drawer_model(self) -> None:
        """Seed the compile-time drawer-position model from live state (#142).

        Called at the start of every protocol, dry run and dispatched command,
        so the model starts from where the drawers really are rather than
        where an earlier command left them.
        """
        self._autopipette.location_manager.seed_drawer_positions(
            self._live_drawer_positions()
        )

    def _live_drawer_positions(self) -> dict[str, float]:
        """Return each drawer's live position (mm), as Klipper reports it.

        Only a homed plate counts: an unhomed one's position means nothing,
        so its drawer stays at an unknown position (fail-closed).

        Returns:
            Plate name to its live position, for every homed plate Klipper
            reports a position for (TAP-3's ``axis_position``).
        """
        state = self.moonraker_state
        if state is None:
            return {}
        positions: dict[str, float] = {}
        for plate in self.axis_config.plates:
            position = state.axis_position(plate.letter)
            if position is not None and state.is_plate_homed(plate.name):
                positions[plate.name] = position
        return positions

    # ==================== Movement commands ====================
    #
    # The first group of commands migrated off cmd2-text dispatch (see
    # CLAUDE.md's ports-and-adapters migration notes). Each method here is
    # the sole owner of its command's business logic -- ControlServer
    # dispatches the matching movement.* RPC method straight here, with no
    # cmd2 involved on that path at all.

    def require_plates_homed(self, command_name: str, plates: Iterable[str]) -> None:
        """Refuse a plate command unless gantry Z and every named plate are homed.

        Issue #140, for TAP-4's plate commands; nothing calls it yet. A
        method rather than a decorator like :func:`require_homed`, since the
        plates come from the command's arguments. An early, friendly refusal
        only: Klipper's interlock (rules I1/I4) is the authority. Reads live
        Klipper state, never a local flag; honours ``_homing_invalidated``
        like :func:`require_homed`, and is skipped while :data:`_dry_run` is
        set.

        Args:
            command_name: Name to include in the raised ``NotHomedError``.
            plates: Plate names (``plate1``...) the command moves.

        Raises:
            NotHomedError: Homing was invalidated by a config change, Z isn't
                homed, or a named plate isn't (named in the message).
        """
        if _dry_run.get():
            return
        if self._homing_invalidated:
            raise NotHomedError(
                command_name,
                "Homing invalidated by a pipette/gantry/system config change",
            )
        state = self.moonraker_state
        if state is None or "z" not in state.homed_axes:
            raise NotHomedError(command_name, "Z not homed")
        for plate in plates:
            if not state.is_plate_homed(plate):
                raise NotHomedError(command_name, f"{plate} not homed")

    @refuse_print_during_run
    @persist_tip_liquid_state
    def init(self) -> CommandResult:
        """Initialise the pipette: coordinate system, speed, and full homing.

        Returns immediately; the job's outcome arrives later as
        ``last_job`` (issue #187). Only a completed job clears
        ``_homing_invalidated`` and models the plates out.

        Returns:
            Result saying homing has started.
        """
        autopipette = self._autopipette
        autopipette.init_pipette(self._plunger_axis())
        self.output_gcode(
            autopipette.get_gcode(),
            on_complete=self._full_home_complete,
        )
        return CommandResult(ok=True, message="Initialisation and homing started.")

    def _full_home_complete(self) -> None:
        """A full home finished: homing is trustworthy and the plates are in."""
        self._homing_invalidated = False
        self._model_plates_out(p.name for p in self.axis_config.plates)

    def _model_plates_out(self, plates: Iterable[str]) -> None:
        """Record plates as out (0 mm) in the compile-time drawer model.

        Where homing (``HOME_PLATE``, also run by bare ``G28``'s
        ``[homing_override]``) and ``PLATES_OUT`` leave them.

        Args:
            plates: Plate names.
        """
        for plate in plates:
            self._autopipette.location_manager.set_drawer_position(plate, 0.0)

    @property
    def axis_config(self) -> AxisConfig:
        """Klipper's plate/plunger axis config; "not configured" when unconnected."""
        state = self.moonraker_state
        return state.axis_config if state is not None else AxisConfig()

    def _plunger_axis(self) -> str | None:
        pipette = self.axis_config.pipette
        return pipette.letter if pipette is not None else None

    def _sync_plunger(self) -> None:
        """Set ``AutoPipette.plunger`` from Klipper's live state (issue #147).

        None unless Klipper's plunger axis is at stage 2. Otherwise the
        model is seeded from the reported P position if the plunger is
        homed, else left unknown (moves refuse), except during a dry run,
        where an unhomed plunger reads as ``0`` so validation still checks
        the limits.

        Raises:
            ValueError: Stage 2 without soft limits, or with limits that
                aren't ``min < 0`` and ``max <= 0``: tapd's frame
                (aspiration negative, D26) wouldn't match Klipper's, so fail
                closed rather than fall back to stage-1 commands Klipper
                refuses.
        """
        ap = self._autopipette
        pipette = self.axis_config.pipette
        if pipette is None or pipette.stage < 2:
            ap.plunger = None
            return
        low, high = pipette.position_min, pipette.position_max
        if low is None or high is None or not low < 0 or high > 0:
            raise ValueError(
                f"Klipper's stage-2 plunger limits are {low}...{high}; tapd "
                "needs a negative minimum and a maximum of at most 0 "
                "(aspiration is negative). Fix the Klipper config."
            )
        state = self.moonraker_state
        position = (
            state.axis_position(pipette.letter)
            if state is not None and state.is_plunger_homed()
            else None
        )
        if position is None and _dry_run.get():
            position = 0.0
        ap.plunger = AbsolutePlunger(pipette.letter, low, high, position)

    @refuse_print_during_run
    @persist_tip_liquid_state
    def home(self, args: HomeArgs) -> CommandResult:
        """Home one or more motors on the pipette.

        With Klipper's plate/plunger axes configured (issue #146), ``all``
        relies on bare ``G28`` for the plates and plunger, ``pipette`` homes
        the plunger with ``G28 P``, and ``plates`` / a plate's name (or its
        axis letter) emit ``G28 <letter>...``. Only a completed ``all`` clears
        ``_homing_invalidated``. Without them, behavior is unchanged.

        Returns immediately; the job's outcome arrives later as ``last_job``
        (issue #187), and the plates homed are modelled in only once it
        completes.

        Args:
            args: Motor specification (x, y, z, pipette, all, servo,
                plates, or a plate name/letter).

        Returns:
            Result saying homing has started.

        Raises:
            ValueError: If ``args.motors`` is not a recognized target, or is
                ``plates`` with no plates configured.
        """
        autopipette = self._autopipette
        motors = args.motors.lower()
        all_plates = {p.name: p.letter for p in self.axis_config.plates}
        plates = {
            name: letter
            for name, letter in all_plates.items()
            if motors in {name.lower(), letter.lower()}
        }

        if motors == "plates":
            if not all_plates:
                raise ValueError(
                    "No plates configured in Klipper (no _PLATE_CFG); nothing to home."
                )
            plates = all_plates

        if plates:
            autopipette.home_plates(plates)
            self.output_gcode(
                autopipette.get_gcode(),
                on_complete=lambda: self._model_plates_out(plates),
            )
            return CommandResult(
                ok=True, message=f"Homing {', '.join(plates)} started."
            )

        if motors not in HomingTargets.VALID_MOTORS:
            extra = {"plates", *all_plates} if all_plates else set[str]()
            valid = ", ".join(sorted(HomingTargets.VALID_MOTORS | extra))
            raise ValueError(
                f"'{motors}' is not a valid motor specification. Valid options: {valid}"
            )

        if motors in HomingTargets.MOTOR_SPECIAL:
            # "all" -- delegate to init_pipette() so coordinate system and
            # speed are always reset alongside homing (identical to init()).
            autopipette.init_pipette(self._plunger_axis())
            self.output_gcode(
                autopipette.get_gcode(), on_complete=self._full_home_complete
            )
            return CommandResult(
                ok=True, message="Homing all motors started (full init)."
            )

        method_name = HomingTargets.MOTOR_METHODS[motors]
        if motors == "pipette":
            autopipette.home_pipette_motors(self._plunger_axis())
        else:
            getattr(autopipette, method_name)()
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=f"Homing {motors} started.")

    # ==================== Plate drawer commands (issue #143) ====================
    #
    # Klipper's plate macros carry the interlock (umbrella §6.3); these refuse
    # early with a clear message and keep the compile-time drawer model
    # (issue #142) in step with what they emit.

    def _plate(self, plate: str) -> PlateAxis:
        """Resolve a plate by name or axis letter, case-insensitively.

        Args:
            plate: Plate name (``plate1``...) or its axis letter.

        Returns:
            Klipper's config for that plate.

        Raises:
            ValueError: If no plates are configured, or none matches.
        """
        plates = self.axis_config.plates
        if not plates:
            raise ValueError(_NO_PLATES_MSG)
        key = plate.lower()
        for candidate in plates:
            if key in {candidate.name.lower(), candidate.letter.lower()}:
                return candidate
        valid = ", ".join(f"{p.name} ({p.letter})" for p in plates)
        raise ValueError(f"Unknown plate '{plate}'. Valid: {valid}")

    def _plate_target(self, plate: PlateAxis, target: str) -> float:
        """Resolve a ``plate_move`` target to mm and check it against travel.

        A stop name from the plate's ``drawers`` entry wins over reading the
        target as a number.

        Args:
            plate: The plate being moved.
            target: A stop name, or a position in mm.

        Returns:
            The position (mm).

        Raises:
            ValueError: An unknown stop (listing the valid ones), or a
                position outside the plate's travel.
        """
        drawer = self._autopipette.location_manager.drawers.get(plate.name)
        if drawer is not None and target in drawer.stops:
            position = drawer.stops[target]
        else:
            try:
                position = float(target)
            except ValueError:
                if drawer is None:
                    raise ValueError(
                        f"{plate.name} has no named stops (no 'drawers' entry); "
                        f"give a position in mm."
                    ) from None
                raise ValueError(
                    f"Unknown stop '{target}' for {plate.name}. "
                    f"Valid: {', '.join(sorted(drawer.stops))}"
                ) from None
        # Klipper's PLATE_MOVE refuses below 0 whatever position_min says.
        low = max(0.0, plate.position_min or 0.0)
        high = math.inf if plate.position_max is None else plate.position_max
        if not low <= position <= high:
            raise ValueError(
                f"Position {position:g} mm is outside {plate.name}'s travel "
                f"({low:g} to {high:g} mm)."
            )
        return position

    def _raise_tip_for_plates(self) -> None:
        """Raise the tip to ``z_safe`` unless Z is known to be there (D49).

        Klipper refuses ``PLATE_MOVE``/``PLATES_OUT`` with the tip below
        ``z_safe`` (raw Z > ``z_safe``; Z0 is fully raised). Known Z is live
        ``gcode_move`` Z, outside a batch only: in a protocol or dry run
        live Z is where the tip was before the batch, not where its earlier
        lines leave it, so the raise is always emitted there. Unknown Z gets
        the raise too; raising to ``z_safe`` is always safe. A tip already
        above ``z_safe`` (raw Z <= ``z_safe``) is left alone rather than
        lowered to it. ``z_safe`` not discovered raises to Z0. Nothing while
        the ``plate_raise`` safety is off (issue #388).
        """
        if not self._autopipette.plate_raise:
            return
        z_safe = self.axis_config.z_safe or 0.0
        z = None if self.gcode_manager.is_batch_mode else self._live_z()
        if z is None or z > z_safe:
            self._autopipette.raise_tip(z_safe)

    def _live_z(self) -> float | None:
        """Live raw Z from ``gcode_move``, or None if Z isn't homed or known.

        Returns:
            The live Z (mm), or None.
        """
        state = self.moonraker_state
        if state is None or "z" not in state.homed_axes:
            return None
        return state.axis_position("Z")

    def _below_travel_z(self) -> bool:
        """Whether the tip may be below ``travel_z`` (issue #297).

        Z is live ``gcode_move`` Z outside a batch, and the last Z the
        protocol emitted inside one (unknown at its start). Unknown counts
        as below. Always False while the ``xy_travel_height`` safety is off.

        Returns:
            True if Z is unknown or lower than ``travel_z`` (raw Z larger).
        """
        ap = self._autopipette
        if not ap.xy_travel_height:
            return False
        z = ap.z_now if self.gcode_manager.is_batch_mode else self._live_z()
        return z is None or z > ap.gantry.travel_z

    def _raise_to_travel_z(self, *, jog: bool = False) -> None:
        """Raise the tip to ``travel_z`` before an XY move, if it may be below.

        Args:
            jog: Raise at the gantry's jog Z speed (issue #368).
        """
        if self._below_travel_z():
            ap = self._autopipette
            ap.raise_tip(ap.gantry.travel_z, before="an XY move", jog=jog)

    @staticmethod
    def _plate_offset(offset: str) -> float:
        """Read a ``plate_move --rel`` offset.

        Args:
            offset: The offset in mm, as typed.

        Returns:
            The offset (mm).

        Raises:
            ValueError: Not a finite number (a stop name is no offset).
        """
        try:
            value = float(offset)
        except ValueError:
            value = math.nan
        if not math.isfinite(value):
            raise ValueError(f"--rel needs an offset in mm, got '{offset}'.")
        return value

    def _plate_now(self, plate: PlateAxis) -> float:
        """Where a plate is now, for a relative move (issue #215).

        Live ``gcode_move`` position outside a batch; in a protocol or dry
        run, the compile-time drawer model, since live position is where the
        drawer was before the batch, not where its earlier lines leave it.

        Args:
            plate: The plate being moved.

        Returns:
            Its position (mm).

        Raises:
            ValueError: The position is unknown.
        """
        state = self.moonraker_state
        if self.gcode_manager.is_batch_mode:
            now = self._autopipette.location_manager.drawer_positions.get(plate.name)
        else:
            now = None if state is None else state.axis_position(plate.letter)
        if now is None:
            raise ValueError(
                f"{plate.name}'s position is unknown; home it or move it to a "
                f"stop or position first."
            )
        return now

    @refuse_print_during_run
    def plate_move(self, args: PlateMoveArgs) -> CommandResult:
        """Move a plate drawer to a named stop or a position (``PLATE_MOVE``).

        With ``rel``, the target is the current position (:meth:`_plate_now`)
        plus ``target`` mm, at the gantry's ``plate_jog_speed`` unless a
        speed is given (issue #215). Gated by :meth:`require_plates_homed`
        (Z and that plate); everything is checked before any G-code is
        emitted, and a target outside travel is refused, never clamped.
        Raises the tip to ``z_safe`` first (:meth:`_raise_tip_for_plates`).
        Updates the compile-time drawer model: at once in a batch, else
        only once Moonraker reports the job completed (issue #241).

        Args:
            args: Plate (name or letter), target (stop or mm, or an offset
                with ``rel``), optional speed.

        Returns:
            Result describing the move.

        Raises:
            ValueError: No plates configured, unknown plate or stop, a
                position outside the plate's travel, a bad speed, or (with
                ``rel``) a bad offset or an unknown current position.
            NotHomedError: Z or the plate isn't homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        plate = self._plate(args.plate)
        speed = args.speed
        if args.rel:
            target = str(self._plate_now(plate) + self._plate_offset(args.target))
            if speed is None:
                speed = self._autopipette.gantry.plate_jog_speed / 60
        else:
            target = args.target
        position = self._plate_target(plate, target)
        if speed is not None and not (math.isfinite(speed) and speed > 0):
            raise ValueError(f"Invalid speed {speed}: must be positive (mm/s).")
        self.require_plates_homed("plate_move", [plate.name])
        autopipette = self._autopipette
        self._raise_tip_for_plates()
        autopipette.plate_move(plate.name, position, speed)
        self.output_gcode(
            autopipette.get_gcode(),
            on_complete=lambda: autopipette.location_manager.set_drawer_position(
                plate.name, position
            ),
        )
        return CommandResult(
            ok=True, message=f"Moving {plate.name} to {position:g} mm."
        )

    @refuse_print_during_run
    def plates_out(self) -> CommandResult:
        """Move every plate drawer out (``PLATES_OUT``).

        Klipper's macro moves every plate, so every plate must be homed.
        Raises the tip to ``z_safe`` first, and models every plate out, like
        :meth:`plate_move`.

        Returns:
            Result describing the move.

        Raises:
            ValueError: No plates configured.
            NotHomedError: Z or any plate isn't homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        names = [p.name for p in self.axis_config.plates]
        if not names:
            raise ValueError(_NO_PLATES_MSG)
        self.require_plates_homed("plates_out", names)
        self._raise_tip_for_plates()
        self._autopipette.plates_out()
        self.output_gcode(
            self._autopipette.get_gcode(),
            on_complete=lambda: self._model_plates_out(names),
        )
        return CommandResult(ok=True, message="Moving every plate out.")

    @refuse_print_during_run
    def plate_shake(self, args: PlateShakeArgs) -> CommandResult:
        """Mix by shaking a plate drawer in a sinusoid (issue #379).

        Moves the drawer to the middle of its travel, emits one
        ``PLATE_SHAKE`` per cycle (``round(seconds x freq)``, at least one,
        so Pause and Cancel land within a cycle), then moves it back to
        where it was (:meth:`_plate_now`). Every check runs before any
        G-code: duration, the range (middle ± radius inside travel), peak
        speed ``2πfr`` against ``_PLATE_CFG.limit_velocity`` and peak
        acceleration ``4π²f²r`` against ``limit_accel``; a speed or
        acceleration refusal gives the highest frequency for that radius.
        Klipper's macro checks again. Raises the tip and updates the drawer
        model like :meth:`plate_move`.

        Args:
            args: Plate (name or letter), frequency (Hz), radius (mm), and
                seconds and/or minutes, added together.

        Returns:
            Result describing the shake.

        Raises:
            ValueError: Klipper has no ``PLATE_SHAKE``, an unknown plate, a
                bad duration, frequency or radius, a check failing, or an
                unknown drawer position.
            NotHomedError: Z or the plate isn't homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        plate = self._plate(args.plate)
        axes = self.axis_config
        v_max, a_max = axes.limit_velocity, axes.limit_accel
        if not (axes.plate_shake and v_max and a_max and plate.position_max):
            raise ValueError(
                "Plate shake is not available: Klipper has no PLATE_SHAKE macro "
                "(or no plate limits in _PLATE_CFG)."
            )
        seconds = (args.seconds or 0.0) + (args.minutes or 0.0) * 60
        if not (math.isfinite(seconds) and seconds > 0):
            raise ValueError("Give a positive duration: --seconds or --minutes.")
        f, r = args.freq, args.radius
        if not (math.isfinite(f) and f > 0):
            raise ValueError(f"Invalid frequency {f}: must be positive (Hz).")
        if not (math.isfinite(r) and r > 0):
            raise ValueError(f"Invalid radius {r}: must be positive (mm).")
        low = max(0.0, plate.position_min or 0.0)
        centre = (low + plate.position_max) / 2
        if centre - r < low or centre + r > plate.position_max:
            raise ValueError(
                f"A {r:g} mm radius about {centre:g} mm is outside "
                f"{plate.name}'s travel ({low:g} to {plate.position_max:g} mm); "
                f"radius at most {centre - low:g} mm."
            )
        f_max = min(v_max / (2 * math.pi * r), math.sqrt(a_max / r) / (2 * math.pi))
        peak_v, peak_a = 2 * math.pi * f * r, (2 * math.pi * f) ** 2 * r
        if peak_v > v_max or peak_a > a_max:
            what = (
                f"peak speed {peak_v:.1f} mm/s is over {v_max:g} mm/s"
                if peak_v > v_max
                else f"peak acceleration {peak_a:.0f} mm/s² is over {a_max:g} mm/s²"
            )
            raise ValueError(
                f"Too fast: {what}. For a {r:g} mm radius the highest "
                f"frequency is {math.floor(f_max * 100) / 100:.2f} Hz."
            )
        cycles = max(1, round(seconds * f))
        self.require_plates_homed("plate_shake", [plate.name])
        start = self._plate_now(plate)
        autopipette = self._autopipette
        self._raise_tip_for_plates()
        autopipette.plate_move(plate.name, centre)
        for _ in range(cycles):
            autopipette.plate_shake(plate.name, f, r)
        autopipette.plate_move(plate.name, start)
        self.output_gcode(
            autopipette.get_gcode(),
            on_complete=lambda: autopipette.location_manager.set_drawer_position(
                plate.name, start
            ),
        )
        return CommandResult(
            ok=True,
            message=(
                f"Shaking {plate.name}: {cycles} cycle(s) at {f:g} Hz, "
                f"±{r:g} mm about {centre:g} mm, then back to {start:g} mm."
            ),
        )

    def plates(self) -> CommandResult:
        """Report each plate drawer's live state, as Klipper reports it.

        Returns:
            Result with ``data["plates"]``: per plate ``name``, ``letter``,
            ``homed``, ``position`` (mm, None if unknown), ``stop`` (the
            nearest named stop within ``park_tol``, else ``out`` at 0 or
            ``in`` at ``position_max``, else None) and ``tip_safe`` (homed and within
            ``park_tol`` of one of Klipper's tip-safe positions, interlock
            rule I2), plus from the plate's drawer ``opens`` (``left``/
            ``right``, None if unset) and ``stops`` (name to mm, empty
            without a drawer; issue #308), and the plate's travel,
            ``position_min``/``position_max`` (mm, Klipper's). Also
            ``data["plunger"]`` (issue #372): ``letter``, ``stage``,
            ``homed``, ``position`` (mm, None unless homed) and
            ``position_min``/``position_max`` (Klipper's soft limits), or
            None without a P axis. ``data["shake"]`` (issue #379):
            ``available`` (Klipper has ``PLATE_SHAKE``) and the plates'
            ``limit_velocity``/``limit_accel``. ``ok=False`` with neither
            plates nor a plunger configured.
        """
        axes = self.axis_config
        state = self.moonraker_state
        if not (axes.plates or axes.pipette) or state is None:
            return CommandResult(ok=False, message=_NO_PLATES_MSG)
        plunger: dict[str, Any] | None = None
        if axes.pipette is not None:
            homed = state.is_plunger_homed()
            plunger = {
                "letter": axes.pipette.letter,
                "stage": axes.pipette.stage,
                "homed": homed,
                "position": state.axis_position(axes.pipette.letter) if homed else None,
                "position_min": axes.pipette.position_min,
                "position_max": axes.pipette.position_max,
            }
        tol = axes.park_tol or 0.0
        drawers = self._autopipette.location_manager.drawers
        rows: list[dict[str, Any]] = []
        for plate in axes.plates:
            homed = state.is_plate_homed(plate.name)
            position = state.axis_position(plate.letter)
            drawer = drawers.get(plate.name)
            stop: str | None = None
            tip_safe = False
            if position is not None:
                ends = {"out": 0.0, "in": plate.position_max}
                # A named stop wins; the ends of travel are the fallback.
                for stops in (drawer.stops if drawer is not None else {}, ends):
                    near = [
                        (abs(position - mm), name)
                        for name, mm in stops.items()
                        if mm is not None and abs(position - mm) <= tol
                    ]
                    if near:
                        stop = min(near)[1]
                        break
                tip_safe = homed and any(
                    abs(position - safe) <= tol for safe in plate.safe_stops
                )
            rows.append({
                "name": plate.name,
                "letter": plate.letter,
                "homed": homed,
                "position": position,
                "stop": stop,
                "tip_safe": tip_safe,
                "position_min": plate.position_min,
                "position_max": plate.position_max,
                "opens": drawer.opens if drawer is not None else None,
                "stops": dict(drawer.stops) if drawer is not None else {},
            })
        return CommandResult(
            ok=True,
            message=f"{len(rows)} plate(s).",
            data={
                "plates": rows,
                "plunger": plunger,
                "shake": {
                    "available": axes.plate_shake,
                    "limit_velocity": axes.limit_velocity,
                    "limit_accel": axes.limit_accel,
                },
            },
        )

    @refuse_print_during_run
    @require_plunger_homed("plunger_jog")
    @persist_tip_liquid_state
    def plunger_jog(self, args: PlungerJogArgs) -> CommandResult:
        """Move the plunger by a volume, where the tip is (issue #377).

        The travel is the active curve's for ``|volume_ul|``
        (:meth:`AutoPipette.operate_syringe`, the conversion pipetting
        uses), at the pipette's aspirate or dispense speed. At stage 2 it is
        an absolute ``G1 P`` (a target past Klipper's limits is refused,
        never clamped), at stage 1 the relative ``MANUAL_STEPPER`` move. No
        gantry move, so the gantry needn't be homed. tapd can't tell whether
        the tip was in liquid, so afterwards its contents are unknown:
        liquid may be present, amount and air gaps unknown, as after a
        restart. Also a protocol-file command: in a batch the stage-2
        target comes from the compile-time model, and the state change is
        rolled back with the rest of a failed or dry run.

        Args:
            args: Signed volume in μL: positive aspirates, negative
                dispenses.

        Returns:
            Result describing the move.

        Raises:
            ValueError: A zero or non-finite volume, or a stage-2 target
                outside the plunger's limits.
            NotHomedError: Stage 2 and the plunger isn't homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        volume = args.volume_ul
        if not math.isfinite(volume) or volume == 0:
            raise ValueError(
                f"Invalid volume {volume}: must be a non-zero number of μL."
            )
        ap = self._autopipette
        direction = (
            FluidDisplacement.aspiration if volume > 0 else FluidDisplacement.dispense
        )
        ap.operate_syringe(direction, abs(volume))
        self.output_gcode(ap.get_gcode())
        state = ap.state
        state.has_liquid = True
        state.liquid_ul = state.pre_air_gap_ul = state.post_air_gap_ul = 0.0
        verb = "Aspirating" if volume > 0 else "Dispensing"
        return CommandResult(
            ok=True, message=f"{verb} {abs(volume):g} μL with the plunger."
        )

    @refuse_print_during_run
    @require_homed("move")
    @persist_tip_liquid_state
    def move(self, args: MoveArgs) -> CommandResult:
        """Move to absolute XYZ coordinates; an axis left None stays put.

        Args:
            args: Target x/y/z coordinates in millimeters (None = stay).

        Returns:
            Result describing the completed move.

        Raises:
            NotHomedError: If the pipette is not homed.
            ValueError: If no axis is given.
        """  # ruff: ignore[extraneous-docstring-exception]
        if args.x is None and args.y is None and args.z is None:
            raise ValueError(
                "move needs at least one axis ('-' leaves one where it is)"
            )
        autopipette = self._autopipette
        target = " ".join(
            f"{axis}:{'stay' if value is None else value}"
            for axis, value in (("X", args.x), ("Y", args.y), ("Z", args.z))
        )
        # note_action here (rather than inside move_axes itself) because
        # move_axes is also the raw positioning primitive under
        # aspirate/dispense/tip-handling (via move_to), which already log
        # their own, higher-level action -- logging every move would
        # duplicate or drown those out.
        autopipette.note_action(f"Moving to {target}")
        if args.x is not None or args.y is not None:
            self._raise_to_travel_z(jog=args.jog)
        autopipette.move_axes(x=args.x, y=args.y, z=args.z, jog=args.jog)
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=f"Moving to {target}")

    @refuse_print_during_run
    @require_homed("move_loc")
    @persist_tip_liquid_state
    def move_loc(self, args: MoveLocArgs) -> CommandResult:
        """Move to a named location, optionally a specific plate well.

        Args:
            args: Location name and an optional well, as a name (``A1``,
                issue #292) or zero-based row/col indices.

        Returns:
            Result describing the completed move.

        Raises:
            NotHomedError: If the pipette is not homed.
            NotALocationError: If ``args.name_loc`` is not a defined location
                (raised by ``LocationManager.get_coordinate``).
            ValueError: If only one of row/col is given for a plate location,
                a well is given with row/col or for a coordinate, or the
                well is outside the plate.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        row, col = args.row, args.col
        if args.well is not None:
            if row is not None or col is not None:
                raise ValueError("Give a well name or --row/--col, not both.")
            loc = autopipette.location_manager.locations.get(args.name_loc)
            if loc is None:
                raise NotALocationError(args.name_loc)
            if not isinstance(loc, Plate):
                raise ValueError(f"'{args.name_loc}' is a coordinate; it has no wells.")
            row, col = well_id_to_rc(args.well, loc.num_row, loc.num_col)
        coor = autopipette.get_deck_coordinate(args.name_loc, row, col)
        autopipette.note_action(
            f"Moving to '{args.name_loc}' "
            f"(X:{coor.x:.2f} Y:{coor.y:.2f} Z:{coor.z:.2f})"
        )
        self._raise_to_travel_z(jog=args.jog)
        autopipette.move_to(coor, jog=args.jog)
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(
            ok=True,
            message=(
                f"Moving to '{args.name_loc}' "
                f"(X:{coor.x:.2f} Y:{coor.y:.2f} Z:{coor.z:.2f})"
            ),
        )

    @refuse_print_during_run
    @require_homed("move_rel")
    @persist_tip_liquid_state
    def move_rel(self, args: MoveRelArgs) -> CommandResult:
        """Move relative to the current position.

        Switches to relative coordinate mode, performs the movement, then
        switches back to absolute mode.

        Args:
            args: Relative x/y/z offsets in millimeters (0 if unspecified).

        Returns:
            Result describing the completed move, or an ``ok=False`` no-op
            result if all offsets are zero.

        Raises:
            NotHomedError: If the pipette is not homed (checked before the
                all-zero-offset no-op case, unlike the pre-Phase-3 behavior --
                see ``require_homed``'s docstring).
            TipBelowTravelHeightError: An XY offset with the tip below
                ``travel_z`` or at an unknown Z (issue #297).
        """  # ruff: ignore[extraneous-docstring-exception]
        # Exact sentinel check, not an arithmetic result: args.x/y/z are the
        # literal user-supplied offsets (default 0.0 when omitted), and an
        # isclose() tolerance would silently swallow a genuinely tiny
        # requested move as a no-op.
        if (
            args.x == 0.0  # ruff:ignore[float-equality-comparison]
            and args.y == 0.0  # ruff:ignore[float-equality-comparison]
            and args.z == 0.0  # ruff:ignore[float-equality-comparison]
        ):
            return CommandResult(
                ok=False, message="No movement — all offsets are zero."
            )
        if (args.x != 0 or args.y != 0) and self._below_travel_z():
            raise TipBelowTravelHeightError(
                "Raise the tip first: it is below the XY travel height "
                f"(Z{self._autopipette.gantry.travel_z:g}) or its height is unknown."
            )

        autopipette = self._autopipette
        coor = Coordinate(x=args.x, y=args.y, z=args.z)

        parts: list[str] = []
        if args.x != 0:
            parts.append(f"X{args.x:+.2f}")
        if args.y != 0:
            parts.append(f"Y{args.y:+.2f}")
        if args.z != 0:
            parts.append(f"Z{args.z:+.2f}")
        autopipette.note_action(f"Moving relative: {' '.join(parts)}")

        autopipette.set_coor_sys(CoordinateSystem.RELATIVE)
        autopipette.move_to(coor, jog=args.jog)
        autopipette.set_coor_sys(CoordinateSystem.ABSOLUTE)
        self.output_gcode(autopipette.get_gcode())

        return CommandResult(ok=True, message=f"Moving relative: {' '.join(parts)}")

    # ==================== Pipette commands ====================
    #
    # Second group migrated off shell.exec/cmd2-text dispatch. Every method
    # here is gated (see PipetteCommands._GATED_COMMANDS-equivalent list in
    # HeadlessTapShell) -- unlike movement, all of aspirate/dispense/
    # transfer/next_tip/eject_tip/dispose_tip/change_tip require a homed
    # machine.
    #
    # Soft, non-exceptional preconditions (no tip attached, no liquid in
    # tip, a non-positive volume) are checked inside the method body, i.e.
    # after `@require_homed` -- since Phase 3 the decorator always runs
    # first, so an unhomed call now raises `NotHomedError` even for an
    # input that would otherwise have been a no-op `CommandResult(ok=False,
    # ...)`. This is a deliberate consistency fix: 6 of these 10 gated
    # methods already checked homed-first before Phase 3, and a decorator
    # wrapping the whole method can't cheaply special-case "homed check
    # after this one soft precondition" per method anyway. Domain
    # exceptions (`NoTipboxError`, `TipAlreadyOnError`, `NotALocationError`,
    # `NoWasteContainerError`) propagate uncaught, same as the movement
    # group.

    @refuse_print_during_run
    @require_homed("aspirate")
    @require_plunger_homed("aspirate")
    @persist_tip_liquid_state
    def aspirate(self, args: AspirateArgs) -> CommandResult:
        """Aspirate liquid from a source without dispensing.

        Args:
            args: Volume, source location, and aspirate options.

        Returns:
            Result describing the completed aspiration, or an ``ok=False``
            result if there's no tip attached or the volume isn't positive.

        Raises:
            NotHomedError: If the pipette is not homed (checked before the
                soft no-tip/non-positive-volume no-op cases -- see
                ``require_homed``'s docstring).
            NotALocationError: If ``args.source`` is not a defined location.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette

        if autopipette.state.tip_state != TipState.ATTACHED:
            return CommandResult(
                ok=False, message="No tip attached. Pick up a tip first."
            )
        if args.vol_ul <= 0:
            return CommandResult(ok=False, message="Volume must be greater than zero.")

        autopipette.aspirate_volume(
            volume=args.vol_ul,
            source=args.source,
            src_row=args.src_row,
            src_col=args.src_col,
            pre_air_gap_ul=args.pre_air_gap_ul,
            post_air_gap_ul=args.post_air_gap_ul,
            prewet_cycles=args.prewet_cycles,
            prewet_vol_ul=args.prewet_vol_ul,
            air_gap_rise_mm=args.air_gap_rise_mm,
        )
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(
            ok=True, message=f"Aspirated {args.vol_ul} μL from {args.source}"
        )

    @refuse_print_during_run
    @require_homed("dispense")
    @require_plunger_homed("dispense")
    @persist_tip_liquid_state
    def dispense(self, args: DispenseArgs) -> CommandResult:
        """Dispense previously-aspirated liquid to a destination.

        Args:
            args: Destination location and dispense options.

        Returns:
            Result describing the completed dispense, or an ``ok=False``
            result if there's no liquid in the tip.

        Raises:
            NotHomedError: If the pipette is not homed (checked before the
                soft no-liquid-in-tip no-op case -- see ``require_homed``'s
                docstring).
            NotALocationError: If ``args.dest`` (or a ``--splits``
                destination) is not a defined location.
            ValueError: If ``--splits`` is malformed or names a bad well.
            NoWasteContainerError: If liquid will be left for the waste and
                there is no waste container.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette

        if not autopipette.state.has_liquid:
            return CommandResult(ok=False, message="No liquid in tip. Aspirate first.")

        if args.splits:
            splits = parse_splits_spec(args.splits)
            targets = autopipette.resolve_splits(autopipette.state.liquid_ul, splits)
            autopipette.dispense_to(targets, wiggle=args.wiggle)
            message = "Dispensed to " + ", ".join(
                f"{s.dest}:{s.vol_ul:g}" for s in splits
            )
        else:
            autopipette.dispense_volume(
                dest=args.dest,
                dest_row=args.dest_row,
                dest_col=args.dest_col,
                volume=args.volume,
                wiggle=args.wiggle,
            )
            if args.volume is not None:
                message = f"Dispensed {args.volume} μL to {args.dest}"
            else:
                message = f"Dispensed all liquid to {args.dest}"
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=message)

    @refuse_print_during_run
    @require_homed("pipette")
    @require_plunger_homed("pipette")
    @persist_tip_liquid_state
    @persist_tip_presence
    def transfer(self, args: PipetteArgs) -> CommandResult:
        """Transfer liquid from source to destination (the ``pipette`` command).

        Named ``transfer`` here (and in the ``pipette.*`` control-plane
        namespace) to avoid a ``pipette.pipette`` stutter -- the interactive
        command name stays ``pipette``.

        Args:
            args: Full transfer parameters (volume, source, dest, tip/prewet_cycles/
                wiggle options).

        Returns:
            Result describing the completed transfer, or an ``ok=False``
            result if the volume isn't positive.

        Raises:
            NotHomedError: If the pipette is not homed (checked before the
                soft non-positive-volume no-op case -- see ``require_homed``'s
                docstring).
            NoTipboxError: If a tip pickup is needed but no tipbox is
                configured.
            TipAlreadyOnError: If a tip is already attached when one is
                needed.
            NoWasteContainerError: If liquid will be left for the waste and
                there is no waste container, or the tip goes to waste with
                neither a container nor a known origin slot to fall back to.
            NoTipOriginError: If ``--tip_end return`` and the tip's origin
                slot is unknown.
            ValueError: If ``--keep_tip`` conflicts with ``--tip_end``.
            NotALocationError: If ``args.source``/``args.dest`` (or a
                ``--splits`` destination) is not a defined location.
            ValueError: If a ``--splits`` spec fails validation against the
                deck -- see ``AutoPipette.resolve_splits``.
            VolumeCapacityError: If the requested volume exceeds usable
                syringe capacity.
        """  # ruff: ignore[extraneous-docstring-exception]
        if args.vol_ul <= 0:
            return CommandResult(ok=False, message="Volume must be greater than zero.")

        autopipette = self._autopipette
        tip_end = autopipette.resolve_tip_end(args.tip_end, args.keep_tip)

        if args.splits:
            try:
                splits = parse_splits_spec(args.splits)
            except ValueError as exc:
                return CommandResult(ok=False, message=str(exc))

            autopipette.pipette_splits(
                vol_ul=args.vol_ul,
                source=args.source,
                splits=splits,
                src_row=args.src_row,
                src_col=args.src_col,
                tipbox_name=args.tipbox_name,
                pre_air_gap_ul=args.pre_air_gap_ul,
                post_air_gap_ul=args.post_air_gap_ul,
                prewet_cycles=args.prewet_cycles,
                prewet_vol_ul=args.prewet_vol_ul,
                air_gap_rise_mm=args.air_gap_rise_mm,
                wiggle=args.wiggle,
                tip_end=tip_end,
            )
            destination = ", ".join(f"{s.dest}:{s.vol_ul}" for s in splits)
            split_count = len(splits)
        else:
            autopipette.pipette(
                vol_ul=args.vol_ul,
                source=args.source,
                dest=args.dest,
                disp_vol_ul=args.disp_vol_ul,
                src_row=args.src_row,
                src_col=args.src_col,
                dest_row=args.dest_row,
                dest_col=args.dest_col,
                tipbox_name=args.tipbox_name,
                pre_air_gap_ul=args.pre_air_gap_ul,
                post_air_gap_ul=args.post_air_gap_ul,
                prewet_cycles=args.prewet_cycles,
                prewet_vol_ul=args.prewet_vol_ul,
                air_gap_rise_mm=args.air_gap_rise_mm,
                wiggle=args.wiggle,
                tip_end=tip_end,
            )
            destination = args.dest
            split_count = 0

        features: list[str] = []
        if args.prewet_cycles:
            features.append(f"prewet×{args.prewet_cycles}")
        if args.wiggle:
            features.append("wiggle")
        if tip_end != "waste":
            features.append(f"tip_end={tip_end}")
        if split_count:
            features.append(f"splits×{split_count}")

        comment = f"\n; Pipette {args.vol_ul} μL from {args.source} to {destination}"
        if features:
            comment += f" [{', '.join(features)}]"
        comment += "\n"

        # A comment block, not a Klipper command -- the explicit GCode casts
        # are GCodeBuffer's documented escape hatch.
        self.output_gcode([GCode(comment), *autopipette.get_gcode(), GCode("\n")])
        return CommandResult(
            ok=True,
            message=(
                f"Pipetting complete ({args.vol_ul} μL: {args.source} → {destination})"
            ),
        )

    @refuse_print_during_run
    @require_homed("next_tip")
    @persist_tip_liquid_state
    @persist_tip_presence
    def next_tip(self) -> CommandResult:
        """Pick up the next available tip from the tipbox.

        Returns:
            Result describing the completed pickup.

        Raises:
            NotHomedError: If the pipette is not homed.
            NoTipboxError: If no tipbox is configured.
            TipAlreadyOnError: If a tip is already attached.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        autopipette.next_tip()
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message="Tip picked up.")

    @refuse_print_during_run
    @require_homed("eject_tip")
    @persist_tip_liquid_state
    def eject_tip(self) -> CommandResult:
        """Eject the current tip in place (does not move to waste).

        Returns:
            Result describing the completed ejection, or an ``ok=False``
            result if there's no tip attached.

        Raises:
            NotHomedError: If the pipette is not homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        if autopipette.state.tip_state != TipState.ATTACHED:
            return CommandResult(
                ok=False, message="No tip attached — nothing to eject."
            )

        autopipette.eject_tip()
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(
            ok=True,
            message=(
                "Tip ejected at current position. "
                "Note: tip was not moved to the waste container."
            ),
        )

    @refuse_print_during_run
    @require_homed("dispose_tip")
    @persist_tip_liquid_state
    def dispose_tip(self) -> CommandResult:
        """Dispose the current tip in the waste container.

        Returns:
            Result describing the completed disposal, or an ``ok=False``
            result if there's no tip attached.

        Raises:
            NotHomedError: If the pipette is not homed.
            NoWasteContainerError: If no waste container is configured.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        if autopipette.state.tip_state != TipState.ATTACHED:
            return CommandResult(
                ok=False, message="No tip attached — nothing to dispose."
            )

        autopipette.dispose_tip()
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message="Tip disposed.")

    @refuse_print_during_run
    @require_homed("change_tip")
    @persist_tip_liquid_state
    @persist_tip_presence
    def change_tip(self, args: ChangeTipArgs | None = None) -> CommandResult:
        """Put away the current tip (if any) and pick up a fresh one.

        Args:
            args: Where the old tip goes; defaults to waste (which falls back
                to its origin slot with no waste container).

        Returns:
            Result describing the completed change.

        Raises:
            NotHomedError: If the pipette is not homed.
            NoTipboxError: If no tipbox is configured.
            NoWasteContainerError: If the old tip goes to waste with neither
                a container nor a known origin slot to fall back to.
            NoTipOriginError: If ``--tip_end return`` and the old tip's
                origin slot is unknown.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        if autopipette.state.tip_state == TipState.ATTACHED:
            autopipette.finish_tip(args.tip_end if args else "waste")

        autopipette.next_tip()
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message="Tip changed.")

    # ==================== Configuration commands ====================
    #
    # Third group migrated off cmd2-text dispatch. None of these are
    # gated (no @require_homed). The read-only reporting commands this
    # CommandSet exposes (list_liquids, ls) are handled by the
    # "Reporting (read-only)" methods further down this file, which return
    # structured data -- table rendering itself stays in each driving
    # adapter (see cli/report_tables.py), not here.

    @persist_tip_liquid_state
    def switch_liquid(self, liquid_name: str) -> CommandResult:
        """Switch to a different liquid profile.

        Args:
            liquid_name: Name of the liquid profile to activate.

        Returns:
            Result naming the new liquid, with its key parameters
            (``viscosity_cP``, ``speed_aspirate``, ``prewet_cycles``,
            ``pre_air_gap_ul``, ``post_air_gap_ul``) in ``data`` for
            adapters that want to render them individually.

        Raises:
            ValueError: If ``liquid_name`` is not a loaded liquid profile.
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        autopipette.switch_liquid(liquid_name)
        liquid = autopipette.system_config.liquids[liquid_name]

        return CommandResult(
            ok=True,
            message=f"Switched to liquid: {liquid_name}",
            data={
                "viscosity_cP": liquid.viscosity_cP,
                "speed_aspirate": liquid.speed_aspirate,
                "prewet_cycles": liquid.prewet_cycles,
                "pre_air_gap_ul": liquid.pre_air_gap_ul,
                "post_air_gap_ul": liquid.post_air_gap_ul,
            },
        )

    @persist_tip_liquid_state
    def load_liquid(self, filename: str) -> CommandResult:
        """Load a new liquid profile from a JSON file.

        Args:
            filename: Liquid config filename (looked up under
                ``config/liquids/``).

        Returns:
            Result naming the loaded profile.

        Raises:
            FileNotFoundError: If the file doesn't exist.
            ValueError: If the file's contents are an invalid liquid profile.
        """  # ruff: ignore[extraneous-docstring-exception]
        liquid = self._autopipette.config_manager.load_liquid(filename)
        # Reloading the active liquid's profile must reach the syringe params.
        self._autopipette.apply_config()
        return CommandResult(
            ok=True,
            message=f"Loaded liquid profile: {liquid.name}",
            data={"name": liquid.name, "viscosity_cP": liquid.viscosity_cP},
        )

    @refuse_while_running
    def unload_liquid(self, liquid_name: str) -> CommandResult:
        """Remove a liquid profile from the loaded set (its file is untouched).

        Args:
            liquid_name: Name of the loaded liquid profile.

        Returns:
            Result naming the unloaded profile, or ``ok=False`` if it isn't
            loaded or is the active liquid.
        """
        if liquid_name == self._autopipette.active_liquid:
            return CommandResult(
                ok=False,
                message=(
                    f"'{liquid_name}' is the active liquid; switch_liquid to "
                    "another one first."
                ),
            )
        manager = self._autopipette.config_manager
        try:
            self._apply_config_change(lambda: manager.unload_liquid(liquid_name))
        except ValueError as e:
            return CommandResult(ok=False, message=str(e))
        return CommandResult(ok=True, message=f"Unloaded liquid: {liquid_name}")

    @refuse_while_running
    def set_safety(self, name: str, enabled: bool) -> CommandResult:
        """Turn a tapd safety off for maintenance, or back on (issue #309).

        Runtime only: a ``tapd`` restart turns every safety back on. While
        one is off, ``run.start`` is refused and the G-code header says so.

        Args:
            name: ``z_max`` (the Z travel bound), ``drawer_check`` (the
                drawer-stop check), ``xy_travel_height`` (the raise to
                ``travel_z`` before an XY move), or Klipper's
                ``descent_check`` (I2) or ``plate_raise`` (the tip raise
                before a plate move, and I1/I4's checks).
            enabled: True to turn it on, False to turn it off.

        Returns:
            Result naming the change, or ``ok=False`` for an unknown name.
        """
        if name not in SAFETIES:
            return CommandResult(
                ok=False,
                message=f"Unknown safety '{name}'. Valid: {', '.join(SAFETIES)}",
            )
        if name in KLIPPER_SAFETIES:
            return self._set_klipper_safety(name, enabled)
        if enabled:
            self._safeties_off.discard(name)
            logger.info("Safety %s turned on", name)
        else:
            self._safeties_off.add(name)
            logger.warning("Safety %s turned OFF", name)
        self._apply_safeties(self.safeties_off)
        self._broadcast_status()
        return CommandResult(
            ok=True, message=f"Safety {name} {'on' if enabled else 'OFF'}"
        )

    def _set_klipper_safety(self, name: str, enabled: bool) -> CommandResult:
        """Set one of Klipper's ``_SAFETY`` switches (issues #309, #388).

        Sent straight to Klipper, not as a print. Its state is what Klipper
        then reports (`safeties_off`), not this request.

        Args:
            name: A `KLIPPER_SAFETIES` name.
            enabled: True to turn it on, False for off.

        Returns:
            Result naming the change; ``ok=False`` when Klipper lacks the
            variable or plates, or refuses the command.
        """
        variable = KLIPPER_SAFETIES[name]
        state = self.moonraker_state
        if (
            state is None
            or state.safety_variable(variable) is None
            or not self.axis_config.plates
        ):
            return CommandResult(
                ok=False,
                message=f"Safety {name} unavailable: Klipper has no plates "
                f"or no _SAFETY {variable} (update plate-macros.cfg)",
            )
        script = self._autopipette.gcode_commands.set_gcode_variable(
            "_SAFETY", variable, enabled
        )
        try:
            self._send_moonraker_control(self.mrr.printer_gcode_script(script))
        except JsonRpcError as exc:
            reason = str(exc.error.get("message") or exc)
            return CommandResult(ok=False, message=f"Klipper refused: {reason}")
        if enabled:
            logger.info("Safety %s turned on", name)
        else:
            logger.warning("Safety %s turned OFF", name)
        return CommandResult(
            ok=True, message=f"Safety {name} {'on' if enabled else 'OFF'}"
        )

    def _klipper_safeties(self, value: bool | None) -> set[str]:
        """The Klipper safeties whose variable Klipper reports as ``value``.

        Args:
            value: False for those off, None for those it hasn't reported.

        Returns:
            Their `KLIPPER_SAFETIES` names; all of them for None without
            a Moonraker connection.
        """
        state = self.moonraker_state
        return {
            name
            for name, variable in KLIPPER_SAFETIES.items()
            if (None if state is None else state.safety_variable(variable)) is value
        }

    @property
    def safeties_off(self) -> set[str]:
        """The safeties turned off: tapd's, plus Klipper's it reports off.

        An unknown Klipper switch (no variable, or not reported yet) isn't
        off; only Klipper saying False is.
        """
        return self._safeties_off | self._klipper_safeties(False)

    def _apply_safeties(self, off: set[str]) -> None:
        """Pass the safety flags into the domain layer.

        Args:
            off: Names of the safeties to turn off; the rest are on.
        """
        self._autopipette.z_max_check = "z_max" not in off
        self._autopipette.location_manager.drawer_check = "drawer_check" not in off
        # Klipper enforces it; the domain only names it in the G-code header.
        self._autopipette.descent_check = "descent_check" not in off
        # Klipper's switch; the domain skips its tip raise before a drawer move.
        self._autopipette.plate_raise = "plate_raise" not in off
        self._autopipette.xy_travel_height = "xy_travel_height" not in off

    @refuse_while_running
    def load_pipette(self, filename: str) -> CommandResult:
        """Make a pipette profile the active pipette, live.

        The swap invalidates homing until the next ``init``/``home all``,
        since the syringe's mechanical limits may differ (issue #33).
        Refused while a protocol runs; a protocol's own ``load_pipette``
        line goes through `swap_pipette_in_protocol` instead.

        Args:
            filename: Pipette config filename (shared or local root).

        Returns:
            Result naming the new pipette, or ``ok=False`` if the file is
            missing or invalid (nothing changes then).
        """
        try:
            return self.swap_pipette_in_protocol(filename)
        except (FileNotFoundError, ValueError) as e:
            return CommandResult(ok=False, message=str(e))

    def swap_pipette_in_protocol(self, filename: str) -> CommandResult:
        """Swap the active pipette from a protocol line (dual-pipette heads).

        Not run-locked: the protocol holds the run. Raises rather than
        returning ``ok=False``, so a bad filename aborts the protocol
        instead of carrying on with the wrong pipette. A compile-time
        failure or a dry run puts the original back (`domain_state_snapshot`).

        Args:
            filename: Pipette config filename (shared or local root).

        Returns:
            Result naming the new pipette.

        Raises:
            FileNotFoundError: If the file is missing.
            ValueError: If the file is invalid.
        """  # ruff: ignore[extraneous-docstring-exception]
        manager = self._autopipette.config_manager
        self._apply_config_change(lambda: manager.load_pipette(filename))
        name = self._autopipette.pipette_model.name
        return CommandResult(
            ok=True,
            message=f"Loaded pipette: {name}. Home the machine before moving.",
            data={"name": name},
        )

    @refuse_while_running
    def switch_system(self, filename: str) -> CommandResult:
        """Switch the active local system profile live, without restarting.

        Loads the profile as a fresh start would (dropping runtime pipette/
        gantry/liquid loads), re-points ``system/active.json`` at it, and
        invalidates homing until the next ``init``/``home all`` (issue #33,
        absorbing #67).

        Args:
            filename: A profile in the local root's ``system/`` directory.

        Returns:
            Result naming the profile, or ``ok=False`` if it doesn't exist or
            won't load (nothing changes then).
        """
        profiles = {p.name: p for p in LocalConfigRoots.list_system_configs()}
        if filename not in profiles:
            return CommandResult(
                ok=False,
                message=(
                    f"No system profile {filename!r}; available: {sorted(profiles)}"
                ),
            )
        manager = self._autopipette.config_manager
        try:
            self._apply_config_change(lambda: manager.load_system_config(filename))
        except (FileNotFoundError, ValueError) as e:
            return CommandResult(ok=False, message=str(e))
        LocalConfigRoots.set_active_system(profiles[filename])
        self._homing_invalidated = True
        return CommandResult(
            ok=True,
            message=(
                f"Switched to system profile {filename}. "
                "Home the machine before moving."
            ),
            data={"filename": filename},
        )

    @refuse_print_during_run
    def set(self, args: SetArgs) -> CommandResult:
        """Set a gantry configuration variable, emitting G-code immediately.

        Args:
            args: Variable name (SPEED_FACTOR, VELOCITY_MAX, or ACCEL_MAX)
                and its new numeric value.

        Returns:
            Result describing the change, or an ``ok=False`` result if
            ``args.var`` isn't a recognized variable.
        """
        autopipette = self._autopipette
        var_name = args.var.upper()

        if var_name == "SPEED_FACTOR":
            autopipette.set_speed_factor(args.value)
            self.output_gcode(autopipette.get_gcode())
            return CommandResult(ok=True, message=f"Set {var_name} = {args.value}")
        if var_name == "VELOCITY_MAX":
            autopipette.set_max_velocity(args.value)
            self.output_gcode(autopipette.get_gcode())
            return CommandResult(ok=True, message=f"Set {var_name} = {args.value} mm/s")
        if var_name == "ACCEL_MAX":
            autopipette.set_max_accel(args.value)
            self.output_gcode(autopipette.get_gcode())
            return CommandResult(
                ok=True, message=f"Set {var_name} = {args.value} mm/s²"
            )
        return CommandResult(
            ok=False,
            message=(
                f"Unknown variable '{var_name}'. "
                "Available: SPEED_FACTOR, VELOCITY_MAX, ACCEL_MAX"
            ),
        )

    def coor(self, args: CoorArgs) -> CommandResult:
        """Define a named coordinate location.

        Args:
            args: Location name and x/y/z coordinates in millimeters.

        Returns:
            Result describing the created coordinate.
        """
        autopipette = self._autopipette
        coord = Coordinate(x=args.x, y=args.y, z=args.z)
        autopipette.location_manager.set_coordinate(args.name, coord)
        return CommandResult(
            ok=True,
            message=(
                f"Created coordinate '{args.name}' (X={args.x}, Y={args.y}, Z={args.z})"
            ),
        )

    def plate(self, args: PlateArgs) -> CommandResult:
        """Define a plate at a named location.

        Args:
            args: Plate name, type, dimensions, position, and dip strategy.

        Returns:
            Result describing the created plate.

        Raises:
            TypeError: If the plate factory produces a type mismatched with
                ``args.plate_type`` (see ``LocationManager.set_plate``).
        """  # ruff: ignore[extraneous-docstring-exception]
        well = Well(
            coor=Coordinate(x=args.x, y=args.y, z=args.z),
            dip_top=args.dip_top,
            dip_btm=args.dip_btm,
            strategy_type=StrategyType(args.dip_func),
            well_diameter=args.well_diameter,
        )
        plate_params = PlateParams(
            plate_type=args.plate_type,
            well_template=well,
            num_row=args.num_row,
            num_col=args.num_col,
            spacing_row=args.spacing_row,
            spacing_col=args.spacing_col,
        )

        self._autopipette.location_manager.set_plate(args.name, plate_params)
        return CommandResult(
            ok=True,
            message=(
                f"Created plate '{args.name}' ({args.plate_type}, "
                f"{args.num_row}×{args.num_col} wells) at "
                f"X={args.x}, Y={args.y}, Z={args.z}"
            ),
        )

    def _reset_dip_trackers(self) -> None:
        """Reset every non-tipbox plate well's ``dip_curr`` to ``dip_top``.

        The cylinder dip strategy advances ``dip_curr`` toward ``dip_btm`` as
        liquid is removed. Every run assumes fresh stocks, so that depth must
        not carry over from a previous run. Tipboxes are skipped (they track
        real consumed-tip state).
        """
        loc_mgr = self._autopipette.location_manager
        for location in loc_mgr.locations.values():
            if isinstance(location, Plate) and not isinstance(location, TipBox):
                _reset_wells_dip(location)

    def reset_dip(self, args: ResetPlateArgs) -> CommandResult:
        """Reset one plate's wells' dip tracker back to ``dip_top``.

        Manual/debug counterpart of the automatic reset at protocol start.

        Args:
            args: Name of the plate (or singleton well plate) to reset.

        Returns:
            Result describing the reset, or ``ok=False`` if the name doesn't
            exist or isn't a non-tipbox plate.
        """
        loc_mgr = self._autopipette.location_manager
        if not loc_mgr.has_location(args.name):
            return CommandResult(ok=False, message=f"Location '{args.name}' not found.")
        location = loc_mgr.locations[args.name]
        if not isinstance(location, Plate) or isinstance(location, TipBox):
            return CommandResult(
                ok=False, message=f"'{args.name}' is not a well plate."
            )
        _reset_wells_dip(location)
        return CommandResult(
            ok=True, message=f"Reset '{args.name}' dip tracker to dip_top."
        )

    def reset_plate(self, args: ResetPlateArgs) -> CommandResult:
        """Reset a specific plate's current position to the origin well.

        Args:
            args: Name of the plate to reset.

        Returns:
            Result describing the reset, or an ``ok=False`` result if
            ``args.name`` doesn't exist or isn't a plate.
        """
        loc_mgr = self._autopipette.location_manager

        if not loc_mgr.has_location(args.name):
            return CommandResult(ok=False, message=f"Location '{args.name}' not found.")

        location = loc_mgr.locations[args.name]
        if not isinstance(location, Plate):
            return CommandResult(ok=False, message=f"'{args.name}' is not a plate.")

        location.reset()
        return CommandResult(
            ok=True, message=f"Reset plate '{args.name}' to position 0"
        )

    def reset_plates(self) -> CommandResult:
        """Reset all plates to their origin well.

        Returns:
            Result describing how many plates were reset, or an
            ``ok=False`` result if there are none.
        """
        loc_mgr = self._autopipette.location_manager
        plate_names = loc_mgr.get_plate_names()

        if not plate_names:
            return CommandResult(ok=False, message="No plates to reset.")

        for name in plate_names:
            plate = loc_mgr.locations[name]
            if isinstance(plate, Plate):
                plate.reset()
        return CommandResult(
            ok=True, message=f"Reset {len(plate_names)} plate(s) to origin."
        )

    def del_loc(self, args: DelLocArgs) -> CommandResult:
        """Delete a named location or plate.

        Args:
            args: Name of the location to delete.

        Returns:
            Result describing the deletion, or an ``ok=False`` result if
            ``args.name`` doesn't exist.
        """
        loc_mgr = self._autopipette.location_manager

        if not loc_mgr.has_location(args.name):
            return CommandResult(ok=False, message=f"Location '{args.name}' not found.")

        loc_mgr.remove_location(args.name)
        return CommandResult(ok=True, message=f"Deleted location '{args.name}'.")

    def clear_locs(self) -> CommandResult:
        """Delete all locations and plates.

        Returns:
            Result describing how many locations were cleared, or an
            ``ok=False`` result if there were none.
        """
        loc_mgr = self._autopipette.location_manager
        count = len(loc_mgr.locations)

        if count == 0:
            return CommandResult(ok=False, message="No locations to clear.")

        loc_mgr.clear()
        return CommandResult(ok=True, message=f"Cleared {count} location(s).")

    def save_locations(self, filename: str) -> CommandResult:
        """Save current locations to a JSON file in the local root's ``locations/``.

        Args:
            filename: Output filename.

        Returns:
            Result naming the saved file.
        """
        self._autopipette.location_manager.save_to_json(filename)
        return CommandResult(ok=True, message=f"Saved locations to {filename}")

    @refuse_while_running
    def set_config_value(
        self, category: str, filename: str, key_path: str, value: object
    ) -> CommandResult:
        """Set one value in one config file, and apply it live.

        A thin adapter over `config_writer.set_config_value` (copy-on-write
        from the shared repo, rejected if the result would not load, written
        atomically), followed by a hot-reload (issue #33): a locations file
        the deck holds entries from is re-read, a plate-template edit re-reads
        every loaded locations file, and any other category rebuilds the
        system config. Tip consumption and plate cursors survive the reload.

        Args:
            category: ``system``, ``gantry``, ``pipettes``, ``liquids``,
                ``locations`` or ``plates``.
            filename: Bare filename within that category.
            key_path: Dotted key path, e.g. ``syringe.max_volume_ul``.
            value: New JSON value.

        Returns:
            Result naming the written file, or ``ok=False`` with the reason a
            write was refused (nothing is written in that case) or could not
            be applied live (the file was written; the live state is
            unchanged).
        """
        try:
            path = set_config_value(
                category,
                filename,
                key_path,
                value,
                lead_mm=self._autopipette.pipette_model.syringe.lead_mm,
            )
        except (ValueError, FileNotFoundError) as e:
            return CommandResult(ok=False, message=str(e))
        message = f"Set {key_path} = {value!r} in {path}"
        location_manager = self._autopipette.location_manager
        try:
            if category == "locations":
                self._reload_locations([filename])
            elif category == "plates":
                self._reload_locations(location_manager.loaded_files())
            else:
                self._apply_config_change(self._autopipette.config_manager.reload)
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            return CommandResult(
                ok=False,
                message=f"{message}, but it could not be applied live: {e}",
                data={"path": str(path)},
            )
        return CommandResult(ok=True, message=message, data={"path": str(path)})

    def _apply_config_change(self, change: Callable[[], object]) -> None:
        """Run a config-manager change, then re-derive the live domain state.

        If the effective pipette model or gantry changed, homing is
        invalidated until the next full ``init``/``home all``: the machine's
        mechanical limits may have changed, so Moonraker's homed state can't
        be trusted (issue #33). If the system config's ``locations`` changed,
        the deck is rebuilt from it.

        Args:
            change: Mutates the config manager; all-or-nothing on failure.
        """
        ap = self._autopipette
        before = (ap.pipette_model, ap.gantry)
        before_locations = ap.system_config.locations
        change()
        ap.apply_config()
        if (ap.pipette_model, ap.gantry) != before:
            if self._homing_invalidated:
                self._broadcast_status()  # the setter only pushes a flip
            self._homing_invalidated = True
        if ap.system_config.locations != before_locations:
            with self._preserving_deck_state():
                self._load_locations(
                    ap.location_manager, ap.system_config, None, replace=True
                )

    def _reload_locations(self, filenames: list[str]) -> None:
        """Re-read loaded locations files (see `LocationManager.reload_source`).

        Args:
            filenames: Locations files to re-read; ones the deck holds nothing
                from are skipped.
        """
        with self._preserving_deck_state():
            for filename in filenames:
                self._autopipette.location_manager.reload_source(filename)

    @contextmanager
    def _preserving_deck_state(self) -> Generator[None]:
        """Carry tip consumption and plate cursors across a deck rebuild.

        A box or plate whose shape changed starts fresh (see
        `TipBoxManager.restore`/`LocationManager.restore_cursors`).

        Yields:
            Control, while the deck is rebuilt.
        """
        location_manager = self._autopipette.location_manager
        tips = location_manager.tipbox_manager.snapshot()
        cursors = location_manager.snapshot_cursors()
        try:
            yield
        finally:
            # Also on failure: a multi-file reload may have applied some files.
            location_manager.tipbox_manager.restore(tips)
            location_manager.restore_cursors(cursors)

    @persist_tip_presence
    def load_locations(self, args: LoadLocationsArgs) -> CommandResult:
        """Load locations from a JSON file, adding to the current deck.

        Loading is additive so a deck can be composed from reusable groups;
        pass ``--replace`` for the old wipe-then-load behavior.

        Args:
            args: Filename under ``config/locations/`` and the replace flag.

        Returns:
            Result summarizing how many coordinates/plates are now loaded.

        Raises:
            FileNotFoundError: If the file doesn't exist.
            ValueError: If the file's contents are invalid.

        Note:
            A failed load leaves the existing deck untouched -- the file is
            fully parsed before anything is applied.
        """  # ruff: ignore[extraneous-docstring-exception]
        location_manager = self._autopipette.location_manager
        location_manager.load_from_json(args.filename, replace=args.replace)
        coords = location_manager.get_coordinate_names()
        plates = location_manager.get_plate_names()
        verb = "Replaced deck with" if args.replace else "Loaded"
        return CommandResult(
            ok=True,
            message=(
                f"{verb} locations from {args.filename}; deck now holds "
                f"{len(coords)} coordinate(s), {len(plates)} plate(s)"
            ),
        )

    @persist_tip_presence
    def unload_locations(self, args: UnloadLocationsArgs) -> CommandResult:
        """Remove a single location from the deck by name.

        Args:
            args: Name of the location to unload.

        Returns:
            Result naming the unloaded location, or an ``ok=False`` result if
            no location by that name is loaded.
        """
        if not self._autopipette.location_manager.unload(args.name):
            return CommandResult(ok=False, message=f"No such location: {args.name}")
        return CommandResult(ok=True, message=f"Unloaded location: {args.name}")

    # ==================== Tip inventory ====================
    #
    # Klipper has no notion of which tip positions are occupied, so these
    # commands are how an operator reconciles the daemon's record with the
    # physical boxes after reloading or swapping one.

    @persist_tip_presence
    def reset_tips(self, args: ResetTipsArgs) -> CommandResult:
        """Mark one tipbox as full, after physically reloading it.

        Args:
            args: Name of the tipbox to reset.

        Returns:
            Result naming the box and its tip count, or an ``ok=False`` result
            if no tipbox by that name is registered.
        """
        manager = self._autopipette.location_manager.tipbox_manager
        try:
            manager.reset_tips(args.name)
        except NotALocationError:
            return CommandResult(ok=False, message=f"No such tipbox: {args.name}")

        box = manager.boxes[args.name]
        return CommandResult(
            ok=True, message=f"Reset {args.name}: {box.remaining} tip(s) available"
        )

    @persist_tip_presence
    def disable_tipbox(self, args: ResetTipsArgs) -> CommandResult:
        """Stop drawing tips from a box, keeping its place and tip state.

        For a box that isn't physically on the deck. Persisted with the tip
        state, so it stays disabled across a restart.

        Args:
            args: Name of the tipbox.

        Returns:
            The result, or ``ok=False`` if no tipbox by that name is loaded.
        """
        return self._set_tipbox_enabled(args.name, False)

    @persist_tip_presence
    def enable_tipbox(self, args: ResetTipsArgs) -> CommandResult:
        """Draw tips from a disabled box again.

        Args:
            args: Name of the tipbox.

        Returns:
            The result, or ``ok=False`` if no tipbox by that name is loaded.
        """
        return self._set_tipbox_enabled(args.name, True)

    def _set_tipbox_enabled(self, name: str, enabled: bool) -> CommandResult:
        """Shared body of `enable_tipbox`/`disable_tipbox`.

        Args:
            name: Tipbox location name.
            enabled: Whether tips may be drawn from it.

        Returns:
            The result, or ``ok=False`` for an unknown box.
        """
        manager = self._autopipette.location_manager.tipbox_manager
        try:
            manager.set_enabled(name, enabled)
        except NotALocationError:
            return CommandResult(ok=False, message=f"No such tipbox: {name}")
        return CommandResult(
            ok=True, message=f"{name} {'enabled' if enabled else 'disabled'}"
        )

    @persist_tip_presence
    def reset_tips_all(self) -> CommandResult:
        """Mark every registered tipbox as full.

        Returns:
            Result summarizing the boxes reset and the total tips available.
        """
        manager = self._autopipette.location_manager.tipbox_manager
        if not manager.has_boxes():
            return CommandResult(ok=False, message="No tipboxes are loaded.")

        manager.reset_all()
        return CommandResult(
            ok=True,
            message=(
                f"Reset {len(manager.boxes)} tipbox(es): "
                f"{manager.remaining} tip(s) available"
            ),
        )

    @persist_tip_presence
    def set_tips(self, args: SetTipsArgs) -> CommandResult:
        """Declare exactly which positions of a tipbox hold tips.

        Replaces the box's state rather than adding to it, so it can both
        consume and restore positions -- the intended way to correct drift
        between the daemon's record and the physical box.

        Args:
            args: Tipbox name, well ranges, and whether the ranges name the
                available positions rather than the consumed ones.

        Returns:
            Result summarizing the box's new tip count, or an ``ok=False``
            result if the box is unknown or a range is invalid.
        """
        manager = self._autopipette.location_manager.tipbox_manager
        box = manager.boxes.get(args.name)
        if box is None:
            return CommandResult(ok=False, message=f"No such tipbox: {args.name}")

        try:
            listed = parse_well_ranges(args.ranges, box.num_row, box.num_col)
        except ValueError as e:
            return CommandResult(ok=False, message=str(e))

        # --available names what remains, so invert to get the consumed set.
        consumed = set(range(len(box.wells))) - listed if args.available else listed
        manager.set_consumed(args.name, consumed)

        return CommandResult(
            ok=True,
            message=(f"{args.name}: {box.remaining}/{box.capacity} tip(s) available"),
        )

    def tips(self, args: TipsArgs) -> CommandResult:
        """Report tip availability per box.

        Data only -- the ASCII map is rendered by ``cli/report_tables.py`` so
        the local and remote shells display it identically.

        Args:
            args: Optional box name to narrow to, and whether to include the
                state persisted in Moonraker's database for comparison.

        Returns:
            Result whose ``data`` holds a ``boxes`` list of per-box records
            and, when requested, a ``persisted`` mapping to diff against.
        """
        manager = self._autopipette.location_manager.tipbox_manager

        if args.name is not None:
            if args.name not in manager.boxes:
                return CommandResult(ok=False, message=f"No such tipbox: {args.name}")
            boxes = [manager.describe(args.name)]
        else:
            boxes = manager.describe_all()

        data: dict[str, Any] = {
            "boxes": boxes,
            "total_remaining": manager.remaining,
            "total_capacity": manager.capacity,
        }

        if args.db:
            data["persisted"] = (
                self.moonraker_state.load_tip_presence()
                if self.moonraker_state is not None
                else {}
            )

        return CommandResult(
            ok=True,
            message=f"{manager.remaining}/{manager.capacity} tip(s) available",
            data=data,
        )

    # ==================== Utility commands ====================
    #
    # Fourth group migrated off shell.exec/cmd2-text dispatch. None of these
    # are in the homed-interlock's gated set. Unlike ConfigurationCommands'
    # excluded list_liquids/ls, every command here is migrated: even the
    # read-only ones (webcam, vol_to_mm, mm_to_vol) do a real domain
    # computation/lookup rather than rendering a `rich.table.Table`, so a
    # non-CLI client could plausibly want them too.

    @refuse_print_during_run
    def wait(self, args: WaitArgs) -> CommandResult:
        """Insert a timed pause into the G-code output.

        Args:
            args: Duration in milliseconds.

        Returns:
            Result describing the wait, or an ``ok=False`` result if
            ``args.ms`` isn't positive.
        """
        if args.ms <= 0:
            return CommandResult(
                ok=False, message="Wait duration must be greater than zero."
            )

        autopipette = self._autopipette
        autopipette.gcode_wait(args.ms)
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=f"Wait: {args.ms:.0f} ms")

    @refuse_print_during_run
    def trigger(self, args: TriggerArgs) -> CommandResult:
        """Set a Klipper output pin or generic fan (issue #348).

        The channel is a discovered output's name (``axis_config.outputs``)
        or a ``system_config.trigger_pins`` alias for one. A pin takes
        ``on``/``off``; a fan also takes a fraction 0 to 1. An alias whose
        target wasn't discovered is driven as a pin, as before discovery.
        Not homed-gated: it drives aux hardware, not the gantry.

        Args:
            args: Channel name and desired state.

        Returns:
            ``ok=True`` once the ``M400`` + ``SET_PIN``/``SET_FAN_SPEED``
            G-code is queued, or ``ok=False`` naming the valid
            channels/states.
        """
        channel = args.channel.lower()
        state = args.state.lower()
        aliases = self._autopipette.system_config.trigger_pins
        outputs = {o.name: o for o in self.axis_config.outputs}

        name = aliases.get(channel, channel)
        if channel not in aliases and name not in outputs:
            valid = ", ".join(sorted({*aliases, *outputs})) or "(none configured)"
            return CommandResult(
                ok=False, message=f"Invalid channel '{channel}'. Valid: {valid}"
            )
        fan = name in outputs and outputs[name].kind == "fan_generic"
        value = _output_value(state, fan=fan)
        if value is None:
            valid = "off, on, or 0 to 1" if fan else "off, on"
            return CommandResult(
                ok=False, message=f"Invalid state '{state}'. Valid: {valid}"
            )

        autopipette = self._autopipette
        autopipette.set_output(name, value, fan=fan)
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=f"Trigger '{channel}' {state}")

    def outputs(self) -> CommandResult:
        """List Klipper's named output pins and generic fans (issue #348).

        Returns:
            Result with ``data["outputs"]``: per output ``name``, ``kind``
            (``output_pin``/``fan_generic``) and ``value`` (live state, None
            while unknown), in Klipper's config order.
        """
        state = self.moonraker_state
        rows = [
            {
                "name": o.name,
                "kind": o.kind,
                "value": state.output_value(o.name) if state is not None else None,
            }
            for o in self.axis_config.outputs
        ]
        message = f"{len(rows)} output(s)" if rows else "No outputs configured"
        return CommandResult(ok=True, message=message, data={"outputs": rows})

    def _outputs_off(self) -> None:
        """Turn every discovered output and fan off (Cancel, issue #348).

        Sent straight to Klipper, not as a print. A failure is logged, not
        raised: the cancel itself already went out.
        """
        outputs = self.axis_config.outputs
        if not outputs or self.client is None or not self.client.is_connected():
            return
        commands = self._autopipette.gcode_commands
        script = "".join(
            commands.set_fan_speed(o.name, 0)
            if o.kind == "fan_generic"
            else commands.set_pin(o.name, 0)
            for o in outputs
        )
        try:
            self.client.send_jsonrpc(self.mrr.printer_gcode_script(script))
        except Exception:
            logger.warning("Could not turn the outputs off", exc_info=True)

    @refuse_print_during_run
    def gcode_print(self, args: GcodePrintArgs) -> CommandResult:
        """Send a message to be displayed on the pipette screen.

        Args:
            args: Message to display.

        Returns:
            Result describing the queued message, or an ``ok=False``
            result if the message is empty.
        """
        if not args.msg.strip():
            return CommandResult(ok=False, message="Message cannot be empty.")

        autopipette = self._autopipette
        autopipette.gcode_print(args.msg)
        self.output_gcode(autopipette.get_gcode())
        return CommandResult(ok=True, message=f"Display message queued: {args.msg}")

    def webcam_url(self) -> CommandResult:
        """Look up the deck camera's stream URL in Moonraker (issue #242).

        Asks Moonraker's ``server.webcams.list`` and takes the first enabled
        webcam. Moonraker may report a URL as a path relative to its own
        host, so a relative URL is resolved against the host tapd reaches
        Moonraker at: ``localhost`` under ``--local-connect`` (where the
        system config's hostname is unused, and may be a placeholder),
        else that hostname.

        Returns:
            Result with the stream URL in ``message`` and ``data["url"]``,
            plus ``data["snapshot_url"]`` (None if the camera has none) and
            ``data["name"]``. ``ok=False`` with "No camera configured" when
            no webcam is enabled or Moonraker isn't connected, and with
            "Camera lookup failed: <reason>" when the Moonraker call errors
            or times out.
        """
        no_camera = CommandResult(ok=False, message="No camera configured")
        if self.client is None or not self.client.is_connected():
            return no_camera
        try:
            response = self.client.send_jsonrpc(self.mrr.server_webcams_list())
        except JsonRpcError as exc:
            reason = str(exc.error.get("message") or exc)
            return CommandResult(ok=False, message=f"Camera lookup failed: {reason}")
        except (RuntimeError, TimeoutError) as exc:
            # What send_jsonrpc raises besides JsonRpcError: a dropped
            # connection (RuntimeError) or no reply in time.
            return CommandResult(ok=False, message=f"Camera lookup failed: {exc}")
        result = cast("dict[str, Any]", response.get("result") or {})
        webcams = cast("list[dict[str, Any]]", result.get("webcams") or [])
        cam = next((c for c in webcams if c.get("enabled")), None)
        if cam is None:
            return no_camera
        base = f"http://{urlsplit(self.uri).netloc}/"
        url = urljoin(base, str(cam["stream_url"]))
        snapshot = str(cam.get("snapshot_url") or "")
        data: dict[str, Any] = {
            "url": url,
            "snapshot_url": urljoin(base, snapshot) if snapshot else None,
            "name": cam.get("name"),
        }
        return CommandResult(ok=True, message=url, data=data)

    @refuse_while_running
    def command(self, line: str) -> CommandResult:
        """Run one typed command line, as the kiosk's command entry sends it.

        The line goes through the same dispatch a protocol line does, so the
        same parsers, homed gates and bounds apply. Only
        :data:`_KIOSK_COMMANDS` may run this way, one line at a time, and
        never while a protocol runs.

        Args:
            line: One command, e.g. ``move_rel --x 5``.

        Returns:
            The command's result, or ``ok=False`` for a refused line or bad
            arguments. Anything else the command raises (``NotHomedError``)
            propagates, as from its own RPC.
        """
        if "\n" in line or "\r" in line:
            return CommandResult(ok=False, message="Enter one command at a time.")
        try:
            tokens = self._tokenize_protocol_line(line)
            if tokens is None or tokens[0] not in _KIOSK_COMMANDS:
                return CommandResult(
                    ok=False,
                    message=(
                        f"{line.strip()!r} can't be run from the kiosk. "
                        f"Allowed: {', '.join(sorted(_KIOSK_COMMANDS))}."
                    ),
                )
            return self._dispatch_protocol_line(line)
        except ValueError as exc:
            return CommandResult(ok=False, message=str(exc))

    def vol_to_mm(self, args: VolToMmArgs) -> CommandResult:
        """Convert a volume in microliters to plunger travel in mm.

        Uses the active liquid's calibration curve.

        Args:
            args: Volume in microliters.

        Returns:
            Result with the travel (``data["travel_mm"]``) and its round trip
            back to μL, or an, or an
            ``ok=False`` result if the volume isn't positive.
        """
        if args.vol <= 0:
            return CommandResult(ok=False, message="Volume must be greater than zero.")

        converter = self._autopipette.volume_converter
        travel_mm = converter.vol_to_mm(args.vol)
        return CommandResult(
            ok=True,
            message=f"{args.vol} μL = {travel_mm} mm",
            data={
                "travel_mm": travel_mm,
                "round_trip_vol": converter.mm_to_vol(travel_mm),
            },
        )

    def mm_to_vol(self, travel_mm: float) -> CommandResult:
        """Convert plunger travel in mm to a volume in microliters.

        Inverse of :meth:`vol_to_mm`, using the active liquid's
        calibration curve.

        Args:
            travel_mm: Plunger travel in millimetres.

        Returns:
            Result with the volume in ``message``/``data``, or an
            ``ok=False`` result if ``travel_mm`` is negative.
        """
        if travel_mm < 0:
            return CommandResult(ok=False, message="Travel cannot be negative.")

        converter = self._autopipette.volume_converter
        vol = converter.mm_to_vol(travel_mm)
        return CommandResult(
            ok=True, message=f"{travel_mm} mm = {vol:.2f} μL", data={"vol": vol}
        )

    # ==================== G-code file management ====================
    #
    # Moved here from cli/tap_shell.py in migration Phase 4 (see CLAUDE.md).
    # Previously fire-and-forget (a bare `threading.Thread` reporting success/
    # failure via `add_alert`/`perror`, since the interactive shell's caller
    # had no other way to observe a background thread's outcome); now plain
    # blocking calls on `Future.result()`, so upload failures propagate as
    # real exceptions -- through the control-plane error envelope for the
    # daemon (which wraps these in `asyncio.to_thread`), and directly to the
    # standalone shell's `except` blocks.

    def upload_gcode(self, filename: str, file_path: Path) -> str:
        """Upload a G-code file to the pipette, without starting execution.

        Args:
            filename: Name for the file on the server.
            file_path: Local path to the G-code file.

        Returns:
            The server-side path the file was uploaded to.

        Raises:
            RuntimeError: If there is no WebSocket client.
            Exception: Whatever ``WebSocketClient.upload_gcode_file``'s
                future raises (e.g. ``WebSocketClient.UploadError``).
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.client is None:
            raise RuntimeError(
                "WebSocket client not initialized. Cannot upload G-code."
            )
        future = self.client.upload_gcode_file(filename, str(file_path))
        return future.result()

    def upload_gcode_result(self, file_name: str, file_path: Path) -> CommandResult:
        """``upload_gcode``, wrapped as a ``CommandResult`` for RPC dispatch.

        Args:
            file_name: Name for the file on the server.
            file_path: Local path to the G-code file.

        Returns:
            Result naming the server-side path.

        Raises:
            RuntimeError: If there is no WebSocket client.
            Exception: Whatever the upload raises.
        """  # ruff: ignore[extraneous-docstring-exception]
        server_path = self.upload_gcode(file_name, file_path)
        return CommandResult(
            ok=True, message=f"Upload successful. Server path: {server_path}"
        )

    def upload_and_execute_gcode(
        self, filename: str, file_path: Path, delete_file: bool = False
    ) -> str:
        """Upload a G-code file and immediately start execution.

        Args:
            filename: Name for the file on the server.
            file_path: Local path to the G-code file.
            delete_file: Whether to delete the local file after a
                successful upload.

        Returns:
            The server-side path the file was uploaded to.

        Raises:
            RuntimeError: If there is no WebSocket client.
            Exception: Whatever the upload or the ``printer.print.start``
                RPC raises.
        """  # ruff: ignore[extraneous-docstring-exception]
        server_path = self.upload_gcode(filename, file_path)
        self.client.send_jsonrpc(self.mrr.printer_print_start(filename))  # type: ignore[union-attr]
        if delete_file:
            file_path.unlink()
        return server_path

    def output_gcode(
        self,
        gcode: list[GCode],
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        """Buffer G-code, or run it now as an immediate job.

        Operates in two modes based on ``GCodeManager`` state:

        1. Batch mode: appends to the buffer for later combined upload.
        2. Immediate mode: starts it as a print of ``tap_cache/<hash>.gcode``
           (:func:`job_cache_name`), uploading the file only if Moonraker
           doesn't have it yet (issue #353), as the pending immediate job:
           how it ends (polled from Klipper's ``print_stats``, issue #356)
           is reported as ``last_job`` (issue #187), None again while the
           next job is pending. While seeding (``_capture`` set) the text is
           only collected.

        Args:
            gcode: List of G-code command strings.
            on_complete: Run once the job completes (immediate mode), or at
                once in batch mode, where the run's compile-time model moves
                on with the buffer. Not run if the job fails, nor while
                seeding.

        Raises:
            OSError: If the G-code file can't be written.
            Exception: Whatever the upload-and-execute call raises, once
                actually connected (see the "no client at all" note below).

        Note:
            If there is no WebSocket client at all (``connect_websocket=
            False``, e.g. ``tapd --no-connect``, a documented local-testing
            mode -- see CLAUDE.md), this logs and returns rather than
            raising: every gated command calls this as a side effect of
            emitting G-code, and hard-failing all of them just because
            there's no live Moonraker connection would defeat the point of
            that mode. Contrast with :meth:`upload_gcode`/
            :meth:`upload_and_execute_gcode` themselves, which do raise for
            "no client" -- appropriate for their direct, explicit callers
            (e.g. the ``upload``/``ws.upload`` diagnostic command), where a
            silent no-op would be a confusing surprise instead.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.gcode_manager.is_batch_mode:
            self.gcode_manager.add_gcode(gcode)
            if on_complete is not None:
                on_complete()
            return

        text = render_gcode(gcode)
        if self._capture is not None:
            self._capture.append(text)
            return

        if self.client is None:
            logger.error("Cannot upload G-code: no WebSocket client configured.")
            return

        name = job_cache_name(text)
        uploaded = self._ensure_uploaded(name, text)
        if self.moonraker_state is not None:
            self.moonraker_state.clear_gcode_error()
        self.client.send_jsonrpc(self.mrr.printer_print_start(name))
        if self._pending_job is not None:
            logger.warning(
                "Starting %s while %s is still pending: Moonraker never "
                "reported how it finished.",
                name,
                self._pending_job.filename,
            )
        job = _PendingJob(name, on_complete)
        self._pending_job = job
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(self._poll_job(job), self._loop)
        if self._last_job is not None:
            self._last_job = None
            self._broadcast_status()
        if uploaded:
            self._prune_job_cache()

    # ==================== Immediate-job cache (issue #353) ====================
    #
    # Every upload costs Moonraker's metadata scan, ~1.1 s on a CB1. An
    # immediate job's file is named from its content and kept, so a repeat
    # press only starts it; the kiosk's common buttons are uploaded on
    # connect so even a first press is fast.

    def _ensure_uploaded(self, name: str, text: str) -> bool:
        """Upload ``text`` as ``name`` unless Moonraker already has it.

        Args:
            name: Path relative to the gcodes root (:func:`job_cache_name`).
            text: The file's text.

        Returns:
            Whether it was uploaded.

        Raises:
            RuntimeError: If there is no WebSocket client.
            OSError: If the local temp file can't be written.
            Exception: Whatever the metadata check (other than "not found")
                or the upload raises.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        try:
            response = self.client.send_jsonrpc(
                self.mrr.server_files_metadata(name), expect_error=True
            )
            if as_dict(response.get("result")):
                return False
        except JsonRpcError:
            pass  # Not there yet.
        temp_dir = self.gcode_manager.gcode_path / "temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(suffix=".gcode", dir=temp_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            self.upload_gcode(name, Path(temp_name))
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return True

    def _prune_job_cache(self) -> None:
        """Delete the oldest cached jobs beyond ``immediate_job_cache_files``.

        Seeded kiosk button files aren't counted or deleted, and the pending
        job (the one printing) is never deleted. A failure is logged, not
        raised: the job already started.
        """
        client = self.client
        if client is None:
            return
        limit = self._autopipette.system_config.immediate_job_cache_files
        pending = self._pending_job.filename if self._pending_job else None
        try:
            response = client.send_jsonrpc(
                self.mrr.server_files_get_directory(f"gcodes/{JOB_CACHE_DIR}")
            )
            listing = as_dict(response.get("result")).get("files")
            files = [as_dict(f) for f in cast("list[Any]", listing or [])]
            files.sort(key=lambda f: f.get("modified") or 0, reverse=True)
            names = [
                f"{JOB_CACHE_DIR}/{f['filename']}"
                for f in files
                if isinstance(f.get("filename"), str)
            ]
            stale = [n for n in names if n not in self._seed_names][limit:]
            for name in stale:
                if name != pending:
                    client.send_jsonrpc(self.mrr.server_files_delete(f"gcodes/{name}"))
        except Exception:
            logger.warning(
                "Could not prune Moonraker's %s/", JOB_CACHE_DIR, exc_info=True
            )

    def _seed_gcode(self) -> dict[str, str]:
        """Build the kiosk's common button files, without running anything.

        Each press goes through the same service method a real one does,
        with ``output_gcode`` capturing instead of running and the state a
        dry run would restore put back, so the bytes (and the name) match
        a real press now: the D-pad's jogs on every axis, direction and
        step, Home, Plates out, each homed plate's jog steps from where it
        is, and each output on and off. A press that refuses is skipped.
        Call under the dispatch lock.

        Returns:
            File name to text.
        """
        config = self.axis_config
        presses: list[Callable[[], object]] = [self.init]
        for step in KIOSK_JOG_STEPS_MM:
            for sign in (1, -1):
                offset = sign * step
                presses += [
                    functools.partial(self.move_rel, MoveRelArgs(*xyz, jog=True))
                    for xyz in (
                        (offset, 0.0, 0.0),
                        (0.0, offset, 0.0),
                        (0.0, 0.0, offset),
                    )
                ]
                presses += [
                    functools.partial(
                        self.plate_move,
                        PlateMoveArgs(plate.name, str(offset), None, rel=True),
                    )
                    for plate in config.plates
                ]
        if config.plates:
            presses.append(self.plates_out)
        presses += [
            functools.partial(self.trigger, TriggerArgs(output.name, state))
            for output in config.outputs
            for state in ("on", "off")
        ]

        captured: list[str] = []
        self._capture = captured
        token = _dry_run.set(True)
        try:
            with self.domain_state_snapshot(restore="always"):
                for press in presses:
                    try:
                        press()
                    except Exception as e:
                        logger.debug("Not seeding a press: %s", e)
                    self._autopipette.get_gcode()  # Drop what a refusal left.
        finally:
            _dry_run.reset(token)
            self._capture = None
        return {job_cache_name(text): text for text in captured}

    def _upload_missing(self, files: dict[str, str]) -> None:
        """Upload each seeded file Moonraker doesn't have; log failures.

        Args:
            files: File name to text, as :meth:`_seed_gcode` builds them.
        """
        self._seed_names = frozenset(files)
        for name, text in files.items():
            try:
                self._ensure_uploaded(name, text)
            except Exception as e:
                logger.warning("Could not seed %s: %s", name, e)

    def _seed_on_connect(self) -> None:
        """Seed the kiosk's button files once connected (issue #353).

        Runs on the client's connect thread, after :meth:`connect` is done
        (Klipper's axis config is read by then). The files are built under
        the dispatch lock, on the event loop, then uploaded outside it, so
        no command waits on the uploads. Without a running loop (``connect``
        called with no daemon) it does nothing.
        """
        loop = self._loop
        if loop is None or not loop.is_running() or self.client is None:
            return
        self._connected_event.wait()

        async def build() -> dict[str, str]:
            async with self._lock:
                return await asyncio.to_thread(self._seed_gcode)

        try:
            files = asyncio.run_coroutine_threadsafe(build(), loop).result()
        except Exception:
            logger.warning("Could not build the seed files", exc_info=True)
            return
        self._upload_missing(files)

    # ==================== WebSocket diagnostics ====================
    #
    # Migrated off cmd2/`WebSocketCommands` in Phase 4 (see CLAUDE.md) --
    # this group is diagnostic tooling rather than pipetting business logic,
    # but needed real service methods + control-plane RPCs once `shell.exec`
    # (its only path to a remote `tap` client) was removed. `subscribe`/
    # `unsubscribe` register a handler on this service's own Moonraker
    # connection that re-broadcasts matching notifications to every
    # connected control-plane client as `notify_raw_event` -- the daemon's
    # existing push mechanism (see `_broadcast_callback`), generalized
    # rather than duplicated -- since an arbitrary Python callback
    # registered by one remote client can't itself cross the wire.

    def ws_status(self) -> CommandResult:
        """Report the status of this service's own Moonraker connection.

        Returns:
            Result with ``ok`` mirroring connection state and connection/
            queue/handler/pending-request details in ``data``. ``uri`` is
            always present (even with no client, e.g. `tapd --no-connect`)
            since it's just the resolved config value, not a live property
            of the connection -- callers that only need "what pipette is
            this daemon configured for" (e.g. the `tap` startup splash)
            don't need to distinguish that case from a live one.
        """
        if self.client is None:
            return CommandResult(
                ok=False,
                message="WebSocket client not initialized.",
                data={"connected": False, "uri": self.uri},
            )
        connected = self.client.is_connected()
        data = {
            "connected": connected,
            "uri": self.uri,
            "queued_messages": len(self.client),
            "handlers": sorted(self.client.handlers),
            "pending_requests": self.client.pending_count,
        }
        message = "WebSocket connected." if connected else "WebSocket disconnected."
        return CommandResult(ok=connected, message=message, data=data)

    def ping_moonraker(self) -> CommandResult:
        """Ping Moonraker directly and measure round-trip time.

        Returns:
            Result describing the round trip.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
            TimeoutError: If the ping times out.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.client is None or not self.client.is_connected():
            raise RuntimeError(_NOT_CONNECTED_MSG)
        start = time.monotonic()
        response = self.client.send_jsonrpc(self.mrr.server_info(), timeout=5.0)
        elapsed_ms = (time.monotonic() - start) * 1000
        if "result" in response:
            return CommandResult(
                ok=True, message=f"Pong! (Round-trip: {elapsed_ms:.1f}ms)"
            )
        return CommandResult(
            ok=False, message="Response received but contained no result."
        )

    def query_endstops(self) -> CommandResult:
        """Query live endstop trigger state from Klipper.

        Sends Moonraker's structured ``printer.query_endstops.status`` RPC
        (``MoonrakerRequests.printer_query_endstops_status``) rather than
        sending ``QUERY_ENDSTOPS`` as G-code and parsing its free-text
        reply, so the reported names and states are exactly what Klipper
        returns, unmodified -- including whatever name it assigns the
        pipette's ``MANUAL_STEPPER`` endstop, which isn't recorded anywhere
        in this repo's config (it lives in the host's Klipper config).
        Read-only and not gated by the homed interlock: unlike
        ``move``/``aspirate``/etc., this doesn't move anything, and is
        exactly the kind of check useful *before* homing.

        Returns:
            Result with each endstop's name -> state ("open" or
            "TRIGGERED", Klipper's own vocabulary) in
            ``data["endstops"]``.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
            TimeoutError: If the request times out.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.client is None or not self.client.is_connected():
            raise RuntimeError(_NOT_CONNECTED_MSG)
        request = self.mrr.printer_query_endstops_status()
        response = self.client.send_jsonrpc(request, timeout=5.0)
        endstops: dict[str, Any] = response.get("result") or {}
        return CommandResult(
            ok=True,
            message=f"{len(endstops)} endstop(s) reported.",
            data={"endstops": endstops},
        )

    def see_calibration(self, liquid_name: str | None) -> CommandResult:
        """Report a liquid's effective calibration curve and its fitted line.

        Shows the raw (volume, plunger-travel) calibration points Klipper's
        ``MANUAL_STEPPER`` motion is fit from -- via the same
        liquid-overrides-pipette merge every other technique parameter
        uses (``JsonConfigManager.get_merged_syringe_params``) -- plus the
        resulting linear fit's slope/intercept, so an operator can sanity
        check the numbers a live run would actually use without cross
        referencing config files by hand.

        Args:
            liquid_name: Liquid profile to inspect, or None to use whatever
                liquid is currently active.

        Returns:
            Result with the points and fit in ``data``: ``liquid`` (name
            inspected), ``source`` ("liquid override" or "pipette
            default"), ``volumes_ul``/``travel_mm`` (the calibration
            points, parallel lists), and ``slope``/``intercept`` such that
            ``travel_mm == slope * volume_ul + intercept``.

        Raises:
            ValueError: If ``liquid_name`` is not a loaded liquid profile.
            RuntimeError: If neither the liquid nor the pipette has
                calibration data configured (mirrors
                ``AutoPipette._init_volume_converter``'s own check -- a
                live system can't actually run in this state, but a
                caller inspecting an unusual pipette config could still
                hit it here).
        """  # ruff: ignore[extraneous-docstring-exception]
        autopipette = self._autopipette
        name = liquid_name or autopipette.active_liquid

        merged = autopipette.config_manager.get_merged_syringe_params(name)
        volumes = merged["calibration_volumes"]
        travel_mm = merged["calibration_mm"]
        if volumes is None or travel_mm is None:
            raise RuntimeError(
                "No calibration data available. "
                f"Check pipette '{autopipette.pipette_model.name}' "
                f"and liquid '{name}' configs."
            )

        liquid = autopipette.system_config.liquids[name]
        source = (
            "liquid override"
            if liquid.calibration_volumes is not None
            else "pipette default"
        )

        converter = VolumeConverter(volumes, travel_mm)
        slope, intercept = converter.get_fit_coefficients()

        return CommandResult(
            ok=True,
            message=(
                f"Calibration for '{name}' ({source}, {len(volumes)} points): "
                f"travel_mm = {slope:.6f} * volume_ul + {intercept:.6f}"
            ),
            data={
                "liquid": name,
                "source": source,
                "volumes_ul": volumes,
                "travel_mm": travel_mm,
                "slope": slope,
                "intercept": intercept,
            },
        )

    def send_raw(self, method: str, params: dict[str, Any] | None) -> CommandResult:
        """Send an arbitrary JSON-RPC request to Moonraker and await a reply.

        Args:
            method: Moonraker JSON-RPC method name.
            params: Optional method parameters.

        Returns:
            Result with the raw response in ``data["response"]``.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
            TimeoutError: If the request times out.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.client is None or not self.client.is_connected():
            raise RuntimeError(_NOT_CONNECTED_MSG)
        request = self.mrr.gen_request(method, params)
        response = self.client.send_jsonrpc(request, timeout=5.0)
        return CommandResult(
            ok=True,
            message=f"Response received for '{method}'.",
            data={"response": response},
        )

    def notify_raw(self, method: str, params: dict[str, Any] | None) -> CommandResult:
        """Send a fire-and-forget JSON-RPC notification to Moonraker.

        Args:
            method: Moonraker JSON-RPC method name.
            params: Optional method parameters.

        Returns:
            Result confirming the notification was sent.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """
        if self.client is None or not self.client.is_connected():
            raise RuntimeError(_NOT_CONNECTED_MSG)
        self.client.send_notification(method, params)
        return CommandResult(ok=True, message=f"Notification sent: {method}")

    def subscribe_raw(self, method: str) -> CommandResult:
        """Subscribe to a raw Moonraker notification method.

        Matching notifications are re-broadcast to every connected
        control-plane client as ``notify_raw_event``.

        ``WebSocketClient.register_handler`` holds only one callback per
        method, and ``moonraker_state.py``'s ``MoonrakerStateTracker``
        already owns ``"notify_status_update"`` to drive the homed-axes
        interlock for the daemon's whole uptime -- so this chains onto
        whatever handler (if any) was already registered for ``method``
        instead of replacing it, calling both on every notification. A
        naive replace would silently and permanently stop that tracking
        the moment any control-plane client subscribed raw to the same
        method (e.g. the kiosk's Move page, issue #86).

        Args:
            method: Notification method name to subscribe to.

        Returns:
            Result confirming the subscription.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        if method not in self._raw_subscriptions:
            self._raw_subscriptions.add(method)
            prior_handler = self.client.handlers.get(method)
            self._raw_subscription_priors[method] = prior_handler

            def _relay(
                params: Any,  # ruff:ignore[any-type]
                _prior: Callable[[Any], None] | None = prior_handler,
            ) -> None:
                if _prior is not None:
                    _prior(params)
                self._forward_raw_notification(method, params)

            self.client.register_handler(method, _relay)
        if method == "notify_status_update" and self.moonraker_state is not None:
            # Pushes are diffs: send the new subscriber the baseline (#258).
            self.moonraker_state.refresh()
        return CommandResult(ok=True, message=f"Subscribed to '{method}'.")

    def _forward_raw_notification(self, method: str, params: Any) -> None:  # ruff:ignore[any-type]
        """Re-broadcast a subscribed raw Moonraker notification.

        Args:
            method: The notification method that fired.
            params: The notification's raw params.
        """
        if self._broadcast_callback is not None:
            self._broadcast_callback(
                "notify_raw_event", {"method": method, "params": params}
            )

    def unsubscribe_raw(self, method: str) -> CommandResult:
        """Unsubscribe from a raw Moonraker notification method.

        Restores whatever handler ``subscribe_raw`` found already registered
        for ``method`` (e.g. ``MoonrakerStateTracker``'s own
        ``"notify_status_update"`` handler), rather than unregistering
        unconditionally -- see ``subscribe_raw``'s docstring.

        Args:
            method: Notification method name to unsubscribe from.

        Returns:
            Result describing whether a subscription was actually removed.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        if method in self._raw_subscriptions:
            prior_handler = self._raw_subscription_priors.pop(method, None)
            if prior_handler is not None:
                self.client.register_handler(method, prior_handler)
            else:
                self.client.unregister_handler(method)
            self._raw_subscriptions.discard(method)
            return CommandResult(ok=True, message=f"Unsubscribed from '{method}'.")
        return CommandResult(
            ok=False, message=f"Not currently subscribed to '{method}'."
        )

    def read_message(self) -> CommandResult:
        """Pop and return the next message from the WebSocket queue.

        Returns:
            Result with the message in ``data``, or an ``ok=False`` result
            if the queue is empty.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        message = self.client.pop_message()
        if message is None:
            return CommandResult(ok=False, message="No messages in queue.")
        return CommandResult(
            ok=True,
            message="Message read.",
            data={
                "type": message.type.value,
                "message_data": message.data,
                "remaining": len(self.client),
            },
        )

    def read_all_messages(self) -> CommandResult:
        """Drain and return every message from the WebSocket queue.

        Returns:
            Result with the messages in ``data["messages"]``.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        messages = self.client.get_queued_messages()
        return CommandResult(
            ok=True,
            message=f"{len(messages)} message(s).",
            data={
                "messages": [
                    {"type": m.type.value, "message_data": m.data} for m in messages
                ]
            },
        )

    def clear_message_queue(self) -> CommandResult:
        """Discard all messages from the WebSocket queue.

        Returns:
            Result describing how many messages were cleared.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        count = self.client.clear_queue()
        return CommandResult(
            ok=True, message=f"Cleared {count} message(s).", data={"cleared": count}
        )

    def reconnect_websocket(self) -> CommandResult:
        """Reconnect the WebSocket and restore notification handlers.

        Closes the current connection, opens a new one to the same URI,
        and re-registers all previously registered notification handlers
        and ``on_connect`` callbacks, which renew server-side state such as
        the status subscription on the new connection (issue #258).

        Returns:
            Result describing whether reconnection succeeded.

        Raises:
            RuntimeError: If there is no WebSocket client.
        """
        if self.client is None:
            raise RuntimeError("WebSocket client not initialized.")
        existing_handlers = self.client.handlers
        self.client.stop()

        new_client = WebSocketClient(self.uri)
        for method, callback in existing_handlers.items():
            new_client.register_handler(method, callback)
        for connect_callback in self.client.connect_callbacks:
            new_client.on_connect(connect_callback)
        # Before start: the callbacks send on the new client as it connects.
        # The stopped old one is no use even if this connect times out, since
        # the new one keeps retrying.
        self.client = new_client
        if self.moonraker_state is not None:
            self.moonraker_state.client = new_client
        new_client.start()

        if new_client.wait_for_connection(timeout=10):
            return CommandResult(
                ok=True,
                message="WebSocket reconnected.",
                data={"handlers_restored": len(existing_handlers)},
            )
        return CommandResult(ok=False, message="Failed to reconnect.")

    # ==================== Calibration (issue #26) ====================
    #
    # A gravimetric calibration session: dispense water at each target
    # volume, weigh it, fit, and save the curve as the active pipette's base
    # curve. One session at a time, advanced strictly in order; every step
    # is its own method + control-plane RPC + `calibrate <action>` in tap.
    # Not protocol-file commands, and refused while a run is active.

    @refuse_while_running
    @require_homed("calibrate start")
    def calibrate_start(self, args: CalibrateStartArgs) -> CommandResult:
        """Begin a calibration session.

        Args:
            args: Source and destination locations, and optional targets.

        Returns:
            Result with the session in ``data``, or ``ok=False`` naming why
            it can't start.

        Raises:
            NotHomedError: If the pipette is not homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        ap = self._autopipette

        def refuse(message: str) -> CommandResult:
            return self._calibration_result(message, ok=False)

        if self._calibration is not None:
            return refuse(
                "A calibration is already in progress; finish or abort it first."
            )
        if ap.state.tip_state != TipState.ATTACHED or ap.state.has_liquid:
            return refuse("Need a clean, empty tip on first: pick up a tip.")
        missing = [
            n
            for n in (args.source, args.dest)
            if not ap.location_manager.has_location(n)
        ]
        if missing:
            return refuse(f"Unknown location(s): {', '.join(missing)}.")
        usable = ap.usable_capacity_ul()
        targets = args.volumes_ul or default_targets(usable)
        if len(targets) < 2 or not all(0 < v <= usable for v in targets):
            return refuse(
                f"Need at least 2 target volumes, each in (0, {usable:g}] uL."
            )
        water = ap.system_config.liquids.get(CALIBRATION_LIQUID)
        density = water.density_g_ml if water is not None else None
        if density is None or density <= 0:
            return refuse(
                f"The '{CALIBRATION_LIQUID}' liquid profile needs a positive "
                "density_g_ml."
            )
        source = ap.config_manager.setting_source("pipette")
        assert source is not None  # only a missing *liquid* has no source
        if ap.active_liquid != CALIBRATION_LIQUID:
            self.switch_liquid(CALIBRATION_LIQUID)
        self._calibration = CalibrationSession(
            config_category=source[0],
            config_file=source[1],
            key_prefix=source[2],
            source=args.source,
            dest=args.dest,
            density_g_ml=density,
            targets_ul=targets,
        )
        return self._calibration_result("Calibration started.")

    @refuse_while_running
    @require_homed("calibrate dispense")
    @require_plunger_homed("calibrate dispense")
    @persist_tip_liquid_state
    def calibrate_dispense(self) -> CommandResult:
        """Aspirate the next target volume of water and dispense it all.

        Uses the ordinary `AutoPipette.aspirate_volume`/`dispense_volume`
        motion with no air gaps, so the metered dispense's plunger travel is
        the whole story; that travel (`AutoPipette.last_syringe_travel_mm`)
        is what gets recorded, not the target volume.

        Returns:
            Result with the session in ``data``, or ``ok=False`` if it's not
            this step's turn.

        Raises:
            NotHomedError: If the pipette is not homed.
        """  # ruff: ignore[extraneous-docstring-exception]
        session = self._calibration_turn("dispense")
        if isinstance(session, CommandResult):
            return session
        ap = self._autopipette
        if ap.state.tip_state != TipState.ATTACHED or ap.state.has_liquid:
            return self._calibration_result(
                "Need a clean, empty tip on to dispense: pick up a tip.", ok=False
            )
        target = session.targets_ul[session.index]
        ap.aspirate_volume(
            target, session.source, pre_air_gap_ul=0.0, post_air_gap_ul=0.0
        )
        ap.dispense_volume(session.dest, volume=target)
        self.output_gcode(ap.get_gcode())
        session.points.append(
            CalibrationPoint(target_ul=target, travel_mm=ap.last_syringe_travel_mm)
        )
        return self._calibration_result(
            f"Dispensed point {session.index + 1}/{len(session.targets_ul)} "
            f"({target:g} uL target, {ap.last_syringe_travel_mm:.4f} mm travel). "
            "Weigh it and record the mass."
        )

    @refuse_while_running
    def calibrate_record(self, mass_g: float) -> CommandResult:
        """Record the weighed mass of the last dispense.

        The measured volume is ``mass_g / density_g_ml * 1000``, with water's
        density from its liquid profile.

        Args:
            mass_g: Measured mass in grams.

        Returns:
            Result with the session in ``data``, or ``ok=False`` if it's not
            this step's turn or the mass isn't a positive number.
        """
        session = self._calibration_turn("record")
        if isinstance(session, CommandResult):
            return session
        if not (math.isfinite(mass_g) and mass_g > 0):
            return self._calibration_result(
                f"Mass must be a positive number of grams, got {mass_g}.", ok=False
            )
        point = session.points[-1]
        point.mass_g = mass_g
        point.volume_ul = mass_to_volume_ul(mass_g, session.density_g_ml)
        session.previewed = False
        return self._calibration_result(
            f"Recorded {mass_g:g} g = {point.volume_ul:.3f} uL for point "
            f"{len(session.points)}/{len(session.targets_ul)}."
        )

    def calibrate_preview(self) -> CommandResult:
        """Fit the measured points and show them against the current curve.

        Returns:
            Result whose ``data`` adds ``fit`` and ``current``, each shaped
            like `see_calibration`'s data (``volumes_ul``/``travel_mm``
            parallel lists plus ``slope``/``intercept``), or ``ok=False`` if
            not every point is recorded yet.
        """
        session = self._calibration_turn("preview", "commit")
        if isinstance(session, CommandResult):
            return session
        syringe = self._autopipette.pipette_model.syringe
        fit = _curve(*session.measured())
        current = (
            _curve(syringe.calibration_volumes, syringe.calibration_mm)
            if syringe.calibration_volumes is not None
            and syringe.calibration_mm is not None
            else None
        )
        session.previewed = True
        result = self._calibration_result(
            f"Fit: travel_mm = {fit['slope']:.6f} * volume_ul + "
            f"{fit['intercept']:.6f}"
            + (
                f" (current: {current['slope']:.6f} * volume_ul + "
                f"{current['intercept']:.6f})"
                if current is not None
                else ""
            )
            + ". Commit to save, or abort."
        )
        assert result.data is not None
        result.data.update(fit=fit, current=current)
        return result

    @refuse_while_running
    def calibrate_commit(self) -> CommandResult:
        """Save the measured curve as the active pipette's base curve.

        Writes ``syringe.calibration_volumes``/``calibration_mm`` together
        (`config_writer.set_config_values`: copy-on-write into the local
        root, validated, atomic), applies it live, and ends the session.

        Returns:
            Result naming the written file, or ``ok=False`` if not previewed
            yet or the write was refused (the session is kept then).
        """
        session = self._calibration_turn("commit")
        if isinstance(session, CommandResult):
            return session
        source = self._autopipette.config_manager.setting_source("pipette")
        prefix = session.key_prefix
        if source != (session.config_category, session.config_file, prefix):
            return self._calibration_result(
                f"The active pipette changed from {session.config_file} to "
                f"{source[1] if source else None} during calibration; abort and "
                "start again.",
                ok=False,
            )
        volumes, travel = session.measured()
        try:
            path = set_config_values(
                session.config_category,
                session.config_file,
                {
                    f"{prefix}syringe.calibration_volumes": volumes,
                    f"{prefix}syringe.calibration_mm": travel,
                },
            )
        except (ValueError, FileNotFoundError) as e:
            return self._calibration_result(str(e), ok=False)
        self._calibration = None
        homing_invalidated = self._homing_invalidated
        try:
            self._apply_config_change(self._autopipette.config_manager.reload)
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            return self._calibration_result(
                f"Saved to {path}, but it could not be applied live: {e}", ok=False
            )
        finally:
            # A new curve moves no mechanical limit, so it forces no re-home.
            self._homing_invalidated = homing_invalidated
        return self._calibration_result(
            f"Saved {len(volumes)}-point calibration to {path}."
        )

    def calibrate_status(self) -> CommandResult:
        """Report the calibration session in progress, if any.

        Returns:
            Result with the session (or ``{"active": False}``) in ``data``.
        """
        if self._calibration is None:
            return self._calibration_result("No calibration in progress.")
        return self._calibration_result(
            f"Calibration in progress: next step '{self._calibration.step}'."
        )

    def calibrate_abort(self) -> CommandResult:
        """Discard the calibration session; nothing is saved.

        Returns:
            Result confirming the abort, or ``ok=False`` if none was active.
        """
        if self._calibration is None:
            return self._calibration_result("No calibration in progress.", ok=False)
        self._calibration = None
        return self._calibration_result("Calibration aborted; nothing was saved.")

    def _calibration_turn(
        self, step: CalibrationStep, *also: CalibrationStep
    ) -> CalibrationSession | CommandResult:
        """Check that `step` is what the calibration session accepts next.

        Args:
            step: The step being attempted.
            *also: Other session steps during which it is accepted too.

        Returns:
            The session if it is, else an ``ok=False`` result naming the step
            that is due.
        """
        session = self._calibration
        if session is None:
            return self._calibration_result(
                "No calibration in progress; start one first.",
                ok=False,
            )
        if session.step not in (step, *also):
            return self._calibration_result(
                f"Can't {step} now: the next calibration step is '{session.step}'.",
                ok=False,
            )
        return session

    def _calibration_result(self, message: str, ok: bool = True) -> CommandResult:
        """Build a result carrying the current session state.

        Args:
            message: Human-readable summary.
            ok: Whether the step succeeded.

        Returns:
            Result with the session (or ``{"active": False}``) in ``data``.
        """
        session = self._calibration
        data: dict[str, Any] = {"active": session is not None}
        if session is not None:
            data.update(session.to_dict())
        return CommandResult(ok=ok, message=message, data=data)

    # ==================== Reporting (read-only) ====================
    #
    # Migrated off `ConfigurationCommands`' `ls`/`list_liquids` in Phase 4
    # (see CLAUDE.md) -- these return structured data rather than a
    # `rich.table.Table`; presentation (table rendering) is each driving
    # adapter's job (see `cli/report_tables.py`, used by `RemoteTapShell`).

    def list_locations(self) -> CommandResult:
        """List all defined locations (coordinates and plates).

        Returns:
            Result with ``data["locations"]``: a list of dicts with
            ``name``/``type``/``x``/``y``/``z``/``details`` keys, plus
            ``drawer``/``stop`` for a location linked to a drawer stop
            (issue #142), and ``data["deck_grid"]``: the system config's
            slot boundaries (``x_edges``/``y_edges``) or None.
        """
        loc_mgr = self._autopipette.location_manager
        grid = self._autopipette.system_config.deck_grid
        rows: list[dict[str, Any]] = []
        for name in sorted(loc_mgr.get_all_names()):
            location = loc_mgr.locations[name]
            if isinstance(location, Plate):
                origin = location.wells[0].coor if location.wells else None
                rows.append({
                    "name": name,
                    "type": location.__class__.__name__,
                    "x": origin.x if origin else None,
                    "y": origin.y if origin else None,
                    "z": origin.z if origin else None,
                    "num_row": location.num_row,
                    "num_col": location.num_col,
                    "details": (
                        f"{location.num_row}x{location.num_col} "
                        f"[{location.current_row},{location.current_col}]"
                    ),
                })
            else:
                rows.append({
                    "name": name,
                    "type": "Coordinate",
                    "x": location.x,
                    "y": location.y,
                    "z": location.z,
                    "details": "",
                })
            if name in loc_mgr.drawer_links:
                drawer, stop = loc_mgr.drawer_links[name]
                rows[-1].update(drawer=drawer, stop=stop)
        return CommandResult(
            ok=bool(rows),
            message=f"{len(rows)} location(s)." if rows else "No locations defined.",
            data={"locations": rows, "deck_grid": grid and grid.model_dump()},
        )

    def list_plates(self) -> CommandResult:
        """List all defined plates.

        Returns:
            Result with ``data["plates"]``: a list of dicts with
            ``name``/``type``/``dimensions``/``current``/``wells`` keys.
        """
        loc_mgr = self._autopipette.location_manager
        rows: list[dict[str, Any]] = []
        for name in sorted(loc_mgr.get_plate_names()):
            plate = loc_mgr.locations[name]
            if not isinstance(plate, Plate):
                continue
            rows.append({
                "name": name,
                "type": plate.__class__.__name__,
                "dimensions": f"{plate.num_row}x{plate.num_col}",
                "current": f"{plate.current_row},{plate.current_col}",
                "wells": plate.num_row * plate.num_col,
            })
        return CommandResult(
            ok=bool(rows),
            message=f"{len(rows)} plate(s)." if rows else "No plates defined.",
            data={"plates": rows},
        )

    def list_liquids(self) -> CommandResult:
        """List all loaded liquid profiles.

        Returns:
            Result with ``data["liquids"]`` (list of dicts with
            ``name``/``active``/``viscosity_cP``/``has_custom_speed``/
            ``prewet_cycles``/``pre_air_gap_ul``/``post_air_gap_ul`` keys)
            and ``data["active_liquid"]``.
        """
        liquids = self._autopipette.system_config.liquids
        active = self._autopipette.active_liquid
        rows = [
            {
                "name": name,
                "active": name == active,
                "viscosity_cP": liquid.viscosity_cP,
                "has_custom_speed": bool(liquid.speed_aspirate),
                "prewet_cycles": liquid.prewet_cycles or 0,
                "pre_air_gap_ul": liquid.pre_air_gap_ul,
                "post_air_gap_ul": liquid.post_air_gap_ul,
            }
            for name, liquid in sorted(liquids.items())
        ]
        message = (
            f"{len(rows)} liquid profile(s)." if rows else "No liquid profiles loaded."
        )
        return CommandResult(
            ok=bool(rows),
            message=message,
            data={"liquids": rows, "active_liquid": active},
        )

    def system_summary(self) -> CommandResult:
        """Summarize the loaded system configuration.

        Returns:
            Result with a flat ``data`` dict of system/pipette/gantry/
            network settings, plus ``extra_axes``: Klipper's plate and
            plunger axis config (`AxisConfig` as a dict; no plates and
            ``pipette`` None when Klipper doesn't define them), and
            ``drawers``: each loaded drawer's ``stops``, ``pipetting``
            stops, modelled ``position`` (None if unknown) and ``source``.
        """
        ap = self._autopipette
        config = ap.system_config
        axes = self.axis_config
        data = {
            "system_name": config.system_name,
            "version": config.version,
            "pipette_model": ap.pipette_model.name,
            "pipette_design": ap.pipette_model.design_type,
            "max_volume_ul": ap.syringe.max_volume_ul,
            "active_liquid": ap.active_liquid,
            "gantry_speed_xy": ap.gantry.speed_xy,
            "gantry_speed_z": ap.gantry.speed_z,
            "gantry_accel_max": ap.gantry.accel_max,
            "hostname": config.network.get("hostname"),
            "port": config.network.get("port"),
            "system_profile": ap.config_manager.system_file,
            "system_profiles": [p.name for p in LocalConfigRoots.list_system_configs()],
            "extra_axes": asdict(axes),
            "drawers": {
                name: {
                    "stops": drawer.stops,
                    "pipetting": list(drawer.pipetting),
                    "position": ap.location_manager.drawer_positions.get(name),
                    "source": drawer.source,
                }
                for name, drawer in ap.location_manager.drawers.items()
            },
        }
        return CommandResult(ok=True, message="System configuration.", data=data)

    def settings(self) -> CommandResult:
        """Report every editable setting and the file an edit to it must go to.

        What the kiosk Settings page renders (issue #33 slice c). Each field
        is ``{"key", "value", "min", "max", "category", "filename",
        "key_path"}``: ``value`` is the live value, ``min``/``max`` its
        `HIGH_RISK_BOUNDS` (None for low-risk fields), and ``category``/
        ``filename``/``key_path`` the ``config.set_value`` arguments that
        change it -- resolved by `JsonConfigManager.setting_source`, so an
        edit lands where it takes effect. Pipette and gantry fields are the
        high-risk ones in `HIGH_RISK_BOUNDS`; liquid fields are the numeric
        `LiquidProfile` overrides.

        Returns:
            Result with ``data`` keys ``system_profile``/``system_profiles``,
            ``pipette`` (``name``, ``file``, ``files``, ``fields``),
            ``gantry`` (``fields``) and ``liquids`` (``active``, ``files``,
            ``loaded``: one ``{"name", "active", "fields"}`` per loaded
            liquid).
        """
        ap = self._autopipette
        manager = ap.config_manager
        pipette_source = manager.setting_source("pipette")
        pipette_keys = [
            f"{'servo' if owner is ServoConfig else 'syringe'}.{name}"
            for owner, name in HIGH_RISK_BOUNDS
            if owner in {PipetteSyringeKinematics, ServoConfig}
        ]
        gantry_keys = [n for o, n in HIGH_RISK_BOUNDS if o is GantryKinematics]
        liquids = ap.system_config.liquids
        lead = ap.pipette_model.syringe.lead_mm
        data = {
            "system_profile": manager.system_file,
            "system_profiles": [p.name for p in LocalConfigRoots.list_system_configs()],
            "pipette": {
                "name": ap.pipette_model.name,
                "file": pipette_source[1]
                if pipette_source and pipette_source[0] == "pipettes"
                else None,
                "files": sorted(LocalConfigRoots.list_files("pipettes")),
                "fields": _setting_fields(
                    ap.pipette_model, pipette_keys, pipette_source, lead
                ),
            },
            "gantry": {
                "fields": _setting_fields(
                    ap.gantry, gantry_keys, manager.setting_source("gantry"), lead
                )
            },
            "liquids": {
                "active": ap.active_liquid,
                "files": sorted(LocalConfigRoots.list_files("liquids")),
                "loaded": [
                    {
                        "name": name,
                        "active": name == ap.active_liquid,
                        "fields": _setting_fields(
                            liquids[name],
                            _LIQUID_SETTING_KEYS,
                            manager.setting_source("liquid", name),
                            lead,
                        ),
                    }
                    for name in sorted(liquids)
                ],
            },
        }
        return CommandResult(ok=True, message="Editable settings.", data=data)

    # ==================== Run lifecycle ====================

    async def start_run(self, filename: str) -> RunStatus:
        """Start executing a protocol file.

        Args:
            filename: Bare filename under ``protocols/`` (e.g. "A1.pipette").

        Returns:
            The run's initial status. This returns as soon as the run is
            *started*, not when it finishes — ``do_run`` can block for an
            arbitrarily long time (e.g. at a ``break``, waiting on a remote
            client), so the actual protocol replay runs as a background
            task rather than being awaited here; completion (or a
            halt/error) is reported later via the broadcast callback as
            ``notify_run_status``.

        Raises:
            RunAlreadyActiveError: If a run is already in progress.
            SafetyOffError: If a safety is turned off.
            FileNotFoundError: If the protocol file does not exist.
        """
        if off := self.safeties_off:
            raise SafetyOffError(
                f"Safety off: {', '.join(sorted(off))}. "
                "Turn it back on before running a protocol."
            )
        async with self._lock:
            if self._current.status == "running":
                raise RunAlreadyActiveError(
                    f"A protocol is already running: {self._current.filename}"
                )

            try:
                LocalConfigRoots.resolve("protocols", filename)
            except FileNotFoundError as e:
                raise FileNotFoundError(f"Protocol not found: {e}") from e

            run_id = str(uuid.uuid4())
            with self._handoff_lock:
                self._cancel_requested = False
                self._handed_off = False
            self._current = RunStatus(
                status="running",
                message=f"Running {filename}",
                run_id=run_id,
                filename=filename,
            )
            self._broadcast_status()

        task = asyncio.create_task(self._run_protocol(filename, run_id))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        return self._current

    async def _run_protocol(self, filename: str, run_id: str) -> None:
        """Replay a protocol file and update run status with the outcome.

        Args:
            filename: Bare filename under ``protocols/``.
            run_id: The run's id, as set by :meth:`start_run`.

        Note:
            Holds ``self._lock`` for the whole replay so other structured
            (``movement.*``/etc.) requests from other clients can't
            interleave G-code generation with this run (see
            :meth:`dispatch`). ``cancel_run``/``pause_run``/``resume_run``
            deliberately bypass this lock — see their docstrings.

            Does not set ``self._current`` to "done" on success: real
            completion is detected later, asynchronously, via Moonraker's
            ``print_stats`` transition (see ``_apply_print_state_change``),
            not by this method returning -- ``upload_and_execute_gcode``
            only starts the print job.
        """
        async with self._lock:
            try:
                await asyncio.to_thread(self._run_protocol_sync, filename)
            except RunCancelledError:
                self._current = RunStatus(
                    status="error",
                    message="Protocol cancelled before it started",
                    run_id=run_id,
                    filename=filename,
                )
                self._broadcast_status()
            except Exception as exc:
                self._current = RunStatus(
                    status="error",
                    message=f"Protocol error: {exc}",
                    run_id=run_id,
                    filename=filename,
                )
                self._broadcast_status()

    @contextmanager
    def domain_state_snapshot(
        self, *, restore: Literal["on_error", "always"] = "on_error"
    ) -> Generator[None]:
        """Snapshot deck/pipette state, restoring it depending on the outcome.

        Captures six things a protocol replay can advance: every plate
        well's cylinder dip tracker (``Well.dip_curr``, issue #323), the
        compile-time drawer-position model
        (``LocationManager.drawer_positions``, issue #142), which
        locations/tipboxes are registered at all
        (:meth:`LocationManager.snapshot_membership` -- undoes
        ``del_loc``/``clear_locs``/``load_locations``/``unload_locations``),
        every registered tipbox's consumed-position map
        (:meth:`TipBoxManager.snapshot`), every plate's traversal cursor
        (:meth:`LocationManager.snapshot_cursors`), and the pipette's
        tip/liquid state (``AutoPipette.state.tip_state``/``tip_origin``/
        ``has_liquid`` plus ``active_liquid``, and the stage-2 plunger model
        with the gantry accel it restores, issue #147). Membership is restored first,
        before the other three: doing so brings back the exact original objects, so the
        per-object presence/cursor restores that follow always find a
        shape-matched target -- a location reconfigured under the same name
        mid-run is therefore fully restored, not merely detected and left as
        the (wrong) replacement.

        Issue #35's compile-time-rollback use (the default, ``restore=
        "on_error"``) treats the two outcomes asymmetrically: a body that
        raises is restored to exactly the pre-enter snapshot, while a body
        that completes normally is left as-is -- a *runtime* failure (after
        G-code has already uploaded and started executing physically) is
        deliberately not caught by this context manager at all, since by
        then the caller (:meth:`_run_protocol_sync`) is already past the
        ``with`` block. Issue #36's dry-run use passes ``restore="always"``,
        since every dry-run outcome -- success or failure -- means nothing
        should be left standing.

        The ``persist_tip_presence``/``persist_tip_liquid_state`` decorators
        defer their own Moonraker ``server.database`` writes while
        :attr:`gcode_manager`'s ``is_batch_mode`` is true (i.e. for the whole
        body this context manager wraps), so nothing is durably written
        until the outcome here is known: a body that raises is restored
        purely in-memory, with nothing in the database to undo, while a body
        that completes normally (``restore="on_error"``) triggers exactly
        one flush of the final, advanced state. ``restore="always"`` never
        flushes, matching its "nothing should be left standing" semantics.

        Args:
            restore: ``"on_error"`` (default) restores only if the wrapped
                body raises, discarding the snapshot on normal completion.
                ``"always"`` restores unconditionally on exit, regardless of
                outcome.

        Yields:
            Nothing; used purely for its enter/exit side effects.
        """
        autopipette = self._autopipette
        location_manager = autopipette.location_manager
        tipbox_manager = location_manager.tipbox_manager

        membership_snapshot = location_manager.snapshot_membership()
        tip_presence_snapshot = tipbox_manager.snapshot()
        cursor_snapshot = location_manager.snapshot_cursors()
        # Each well's cylinder dip tracker (issue #323); membership is
        # restored first, so these are the original well objects.
        dip_snapshot = [
            (well, well.dip_curr)
            for location in location_manager.locations.values()
            if isinstance(location, Plate)
            for well in location.wells
        ]
        drawer_positions_snapshot = dict(location_manager.drawer_positions)
        state = autopipette.state
        pipette_state_snapshot = (
            state.tip_state,
            state.tip_origin,
            state.has_liquid,
            autopipette.active_liquid,
        )
        tip_contents_snapshot = (
            state.liquid_ul,
            state.pre_air_gap_ul,
            state.post_air_gap_ul,
        )
        # The stage-2 plunger model and the gantry accel its moves restore
        # (issue #147).
        motion_snapshot = (copy.copy(autopipette.plunger), autopipette.gantry_accel)
        # A protocol's load_pipette line (dual-pipette heads) and the homing
        # invalidation it brings.
        config_manager = autopipette.config_manager
        pipette_snapshot = config_manager.snapshot_pipette()
        homing_invalidated_snapshot = self._homing_invalidated

        def _restore() -> None:
            # Restoring membership first means every name in
            # tip_presence_snapshot/cursor_snapshot maps back onto the exact
            # object it was captured from -- shape mismatches from a
            # same-name reconfiguration mid-run can no longer happen, and
            # neither can a mid-run registration surviving rollback.
            location_manager.restore_membership(membership_snapshot)
            tipbox_manager.restore(tip_presence_snapshot)
            location_manager.restore_cursors(cursor_snapshot)
            for well, dip_curr in dip_snapshot:
                well.dip_curr = dip_curr
            location_manager.drawer_positions = drawer_positions_snapshot

            tip_state, tip_origin, has_liquid, active_liquid = pipette_state_snapshot
            state.tip_state = tip_state
            state.tip_origin = tip_origin
            state.has_liquid = has_liquid
            state.liquid_ul, state.pre_air_gap_ul, state.post_air_gap_ul = (
                tip_contents_snapshot
            )
            if config_manager.snapshot_pipette() != pipette_snapshot:
                config_manager.restore_pipette(pipette_snapshot)
                autopipette.apply_config()
            self._homing_invalidated = homing_invalidated_snapshot
            autopipette.plunger, autopipette.gantry_accel = motion_snapshot
            if active_liquid != autopipette.active_liquid:
                autopipette.switch_liquid(active_liquid)
            # Discard any G-code comment (e.g. from the switch_liquid call
            # just above, or from a prior line in the now-aborted batch,
            # such as its own switch_liquid) that accumulated in the domain
            # object's buffer but was never drained via output_gcode --
            # nothing here physically happened, so none of it may ride
            # along with a future run's uploaded G-code.
            autopipette.get_gcode()
            # Nothing was ever written to Moonraker's DB during the batch
            # (persist_tip_presence/persist_tip_liquid_state defer while
            # is_batch_mode is true), so there's nothing to undo there.

        def _flush() -> None:
            try:
                self._flush_tip_presence()
                self._flush_tip_liquid_state()
            except Exception:
                logger.exception(
                    "Failed to persist domain state after a successful "
                    "protocol run; the run itself still succeeded"
                )

        try:
            yield
        except BaseException:
            try:
                _restore()
            except Exception:
                logger.exception(
                    "Failed to roll back domain state after a protocol "
                    "failure; the original error still takes precedence"
                )
            raise
        else:
            if restore == "always":
                _restore()
            else:
                _flush()

    def _read_protocol_lines(self, filename: str) -> list[str]:
        """Resolve and read a protocol file's raw lines.

        Shared by :meth:`_run_protocol_sync` and :meth:`validate_protocol`
        so file-loading behavior (path resolution, encoding-error handling)
        can't silently diverge between a real run and a dry-run validation
        of the same file.

        Args:
            filename: Bare filename under ``protocols/``.

        Returns:
            The file's lines, split on newlines -- not yet stripped or
            filtered for blanks/comments, since the two callers do that
            differently (one discards blanks/comments up front, the other
            needs each line's original 1-indexed position for findings).

        Raises:
            FileNotFoundError: If the file doesn't exist in the shared or
                local protocols directory.
            ValueError: If the file can't be decoded as UTF-8.
        """  # ruff: ignore[extraneous-docstring-exception]
        proto_path = LocalConfigRoots.resolve("protocols", filename)
        try:
            return proto_path.read_text(encoding="utf-8-sig").splitlines()
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Error reading protocol file (encoding issue): {exc}"
            ) from exc

    def _run_protocol_sync(self, filename: str) -> None:
        """Synchronous half of :meth:`_run_protocol`; runs in a worker thread.

        Replaces the old ``_execute_line_sync(f"run {filename}")`` (text
        dispatch through cmd2's ``runcmds_plus_hooks``) with a real per-line
        loop over :data:`_LINE_DISPATCH`, calling each line's typed
        ``AutoPipetteService`` method directly. This structurally removes
        two bug classes at once: there's no longer a filename to
        shell-requote (``shlex.quote`` is gone -- the path is just used
        directly, not re-parsed as command text), and a raised exception
        is the one unambiguous "this line failed" signal, rather than
        inferring it from cmd2's overloaded ``bool`` return value.

        The per-line dispatch loop is wrapped in :meth:`domain_state_snapshot`
        (issue #35) -- see that method's docstring for the compile-time-vs
        -runtime-failure distinction this relies on.

        Args:
            filename: Bare filename under ``protocols/``.

        Raises:
            ValueError: If the file can't be decoded as UTF-8.
            RunCancelledError: If the run was cancelled before its G-code
                was handed to Moonraker (rolled back, like a compile-time
                failure).
            Exception: Whatever a dispatched line's service method itself
                raises (e.g. ``NotALocationError``, a not-homed
                ``RuntimeError``) -- propagates uncaught, aborting the rest
                of the protocol (and rolled back, same as above). An
                exception raised by the upload itself is a runtime failure
                and is not rolled back.
        """  # ruff: ignore[extraneous-docstring-exception]
        lines = self._read_protocol_lines(filename)

        commands = [
            line.strip()
            for line in lines
            if line.strip() and not line.strip().startswith("#")
        ]
        if not commands:
            self._end_run("done", "Nothing to run: the protocol is empty")
            return

        gcode_manager = self.gcode_manager
        handoff_held = False
        try:
            # domain_state_snapshot wraps exactly the dispatch loop, not the
            # upload below it -- see its docstring for why that boundary is
            # the compile-time/runtime-failure line.
            with (
                self.domain_state_snapshot(),
                gcode_manager.batch_mode(),
                self._pausing_when_out_of_tips(),
            ):
                # Seed the stage-2 plunger model once, at protocol start.
                self._sync_plunger()
                self._seed_drawer_model()
                self._reset_dip_trackers()
                self._autopipette.z_now = None  # unknown at protocol start
                for line in commands:
                    self._dispatch_protocol_line(line)
                # Held from here until the upload has started the print, so
                # a Cancel either lands before (raised inside the snapshot,
                # so nothing compiled is kept) or waits and goes to Moonraker.
                self._handoff_lock.acquire()
                handoff_held = True
                if self._cancel_requested:
                    raise RunCancelledError(filename)

            gcode_buffer = gcode_manager.get_buffer()
            if not gcode_buffer:
                self._end_run("done", "Nothing to run: no G-code to send")
                return

            # Output filename is always a flat .gcode file regardless of
            # any subdirectory in the input path -- intentional (matches
            # the interactive shell's do_run).
            output_filename = Path(filename).with_suffix(".gcode").name
            file_path = gcode_manager.write_gcode_file(
                gcode_buffer, output_filename, append_header=True
            )
            if self.client is None:
                # See output_gcode's docstring: no client at all (e.g.
                # `tapd --no-connect`) is a graceful no-op, not a hard
                # failure -- the G-code file is still written to disk.
                logger.error("Cannot upload G-code: no WebSocket client configured.")
                return
            self.upload_and_execute_gcode(output_filename, file_path, delete_file=True)
            self._handed_off = True
        finally:
            if handoff_held:
                self._handoff_lock.release()
            gcode_manager.clear_buffer()

    def _end_run(self, status: Literal["done", "error"], message: str) -> None:
        """End the active run, if there is one, and push its status.

        Args:
            status: How it ended.
            message: Why, for the operator.
        """
        if self._current.status != "running":
            return
        self._current = RunStatus(
            status=status,
            message=message,
            run_id=self._current.run_id,
            filename=self._current.filename,
        )
        self._broadcast_status()

    @contextmanager
    def _pausing_when_out_of_tips(self) -> Generator[None]:
        """Let an empty tipbox pause the machine for a reload, for a run.

        Outside a run there is no print to pause, so running out raises.

        Yields:
            Nothing; used for its enter/exit side effects.
        """
        self._autopipette.pause_when_out_of_tips = True
        try:
            yield
        finally:
            self._autopipette.pause_when_out_of_tips = False

    @contextmanager
    def _all_safeties_on(self) -> Generator[None]:
        """Check with every safety on, whatever the toggles say (issue #309).

        Yields:
            Nothing; used for its enter/exit side effects.
        """
        self._apply_safeties(set())
        try:
            yield
        finally:
            self._apply_safeties(self.safeties_off)

    @staticmethod
    def _tokenize_protocol_line(line: str) -> tuple[str, list[str]] | None:
        """Split one protocol-file line into a command name and its rest-args.

        Factored out of :meth:`_dispatch_protocol_line` so
        :meth:`validate_protocol` (issue #36) can peek at a line's command
        name -- to special-case ``break``/``save_locations`` before ever
        reaching the real dispatch tables -- without duplicating the
        comment/blank/shlex handling.

        Args:
            line: One raw line from a protocol file (may be blank, a ``;``
                comment, or real command text).

        Returns:
            ``(command_name, rest_args)``, or None for a no-op line (blank,
            or a ``;``-prefixed comment -- see :meth:`_dispatch_protocol_line`'s
            docstring for why ``;`` is tolerated here).

        Raises:
            ValueError: If the line can't be tokenized (unbalanced quotes).
        """
        if line.strip().startswith(";"):
            return None
        try:
            argv = shlex.split(line)
        except ValueError as exc:
            raise ValueError(f"Could not parse line: {line!r}") from exc
        if not argv:
            return None
        return argv[0], argv[1:]

    def _dispatch_protocol_line(self, line: str) -> CommandResult:
        """Dispatch one protocol-file line to its typed service method.

        ``break`` is special-cased: it isn't a real ``AutoPipetteService``
        method, it emits a ``PAUSE`` via ``AutoPipette.pause``, so the
        machine stops at that point of the run. A line starting with
        ``;`` is treated as a no-op comment -- cmd2 used to treat ``;`` as a
        default statement terminator, so ad hoc ``; some note`` lines in
        some real committed protocol files parsed as an empty statement
        rather than an error; that tolerance is preserved explicitly here
        now that cmd2 itself is gone. A handful of commands that take a
        single bare string argument (``switch_liquid``, ``load_liquid``,
        ``save_locations``) are looked up in :data:`_STR_ARG_DISPATCH`
        instead of :data:`_LINE_DISPATCH`, since they don't have an argparse
        parser/``*Args`` dataclass pair. (``load_locations`` used to be one
        of them; it moved to :data:`_LINE_DISPATCH` when it gained
        ``--replace``.) Any
        other command name not found in either table -- a typo, or a
        genuinely nonexistent command -- is reported as an ``ok=False``
        result rather than raised, preserving the tolerant (error-but-
        don't-abort) behavior this had even before migration Phase 4.

        Args:
            line: One non-blank, non-comment line from a protocol file.

        Returns:
            The command's result. The run loop only cares whether this
            raised, but callers (e.g. tests) can still inspect it.

        Raises:
            ValueError: If the line can't be tokenized, or a recognized
                command's arguments fail to parse.
            Exception: Whatever the underlying service method raises.
        """  # ruff: ignore[extraneous-docstring-exception]
        tokens = self._tokenize_protocol_line(line)
        if tokens is None:
            return CommandResult(ok=True, message="")
        command_name, rest = tokens

        if command_name == "break":
            # The protocol compiles before anything moves, so the pause has
            # to be in the G-code for the machine to stop here.
            self._autopipette.pause("Protocol break: press Resume to continue")
            self.output_gcode(self._autopipette.get_gcode())
            return CommandResult(ok=True, message="Break: the machine pauses here.")

        str_arg_method = _STR_ARG_DISPATCH.get(command_name)
        if str_arg_method is not None:
            if rest:
                arg = rest[0]
            elif command_name == "save_locations":
                arg = "custom_locations.json"
            else:
                raise ValueError(f"'{command_name}' requires an argument: {line!r}")
            return str_arg_method(self, arg)

        spec = _LINE_DISPATCH.get(command_name)
        if spec is None:
            logger.warning("Unknown command in protocol file: %r", line)
            return CommandResult(ok=False, message=f"Unknown command: {command_name!r}")

        if spec.parser is None or spec.args_cls is None:
            return spec.method(self)

        try:
            namespace = spec.parser.parse_args(rest)
        except SystemExit as exc:
            raise ValueError(
                f"Invalid arguments for '{command_name}': {line!r}"
            ) from exc
        return spec.method(self, args_from_namespace(spec.args_cls, namespace))

    def run_protocol_blocking(self, filename: str) -> CommandResult:
        """Run a protocol file synchronously, blocking until it completes.

        For standalone/local-scripting use (a caller driving this class
        directly, with no asyncio event loop to run :meth:`start_run`'s
        background-task machinery on). The daemon uses :meth:`start_run`
        instead, so a control-plane ``run.start`` call returns immediately.

        Args:
            filename: Bare filename under ``protocols/``.

        Returns:
            Result describing the completed run.

        Raises:
            FileNotFoundError: If the protocol file does not exist.
            Exception: Whatever a dispatched line's service method raises.
        """  # ruff: ignore[extraneous-docstring-exception]
        try:
            LocalConfigRoots.resolve("protocols", filename)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"Protocol not found: {e}") from e
        self._run_protocol_sync(filename)
        return CommandResult(
            ok=True, message=f"Protocol '{filename}' executed successfully."
        )

    def validate_protocol(self, filename: str) -> CommandResult:
        """Dry-run a protocol file, reporting problems without executing anything.

        Issue #36. Replays ``filename`` through the exact same per-line
        dispatch tables (:data:`_LINE_DISPATCH`/:data:`_STR_ARG_DISPATCH`)
        :meth:`_run_protocol_sync` uses, inside
        :meth:`domain_state_snapshot`'s ``restore="always"`` mode (issue
        #35) so every change -- tip presence, traversal cursors, tip/liquid
        state -- is discarded regardless of outcome. :data:`_dry_run` is set
        for the duration of the replay, short-circuiting
        :func:`require_homed`/:func:`persist_tip_liquid_state`/
        :func:`persist_tip_presence` so validation works on an unhomed
        machine and never durably persists anything. No G-code is ever
        written or uploaded: wrapping the loop in
        ``gcode_manager.batch_mode()`` already suppresses immediate
        ``output_gcode`` I/O (as it does for a real run), and this method
        never calls ``write_gcode_file``/``upload_and_execute_gcode`` at all.

        Unlike a real run, a line that fails doesn't abort the rest of the
        file -- see :meth:`_dispatch_protocol_line_for_validation` -- so one
        bad line can't hide every other problem in the file. No new
        per-line volume/location checks are added: a missing location or an
        over-capacity liquid already raises ``NotALocationError``/
        ``VolumeCapacityError`` deep in ``AutoPipette``/``LocationManager``
        when the real command methods run, so both fall out of this replay
        for free.

        Args:
            filename: Bare filename under ``protocols/``.

        Returns:
            Result whose ``data["findings"]`` is a list of
            ``{"line_number", "command", "severity", "message"}`` dicts,
            one per problem found, ``severity`` one of "error" (a raised
            exception), "warning" (a soft ``CommandResult(ok=False)``, or a
            WARNING the domain layer logged, e.g. a shrunk air gap), or
            "info" (a ``break`` line, or a skipped ``save_locations``).
            ``data["tips"]`` maps each tipbox the protocol draws from to
            ``{"needed", "left"}``: tips taken, and tips it had at the start.
            ``data["description"]`` is the file's leading ``#`` comment block,
            one line per comment line with the ``#`` stripped ("" if none).
            ``ok`` is True only if no finding is an "error".

        Raises:
            FileNotFoundError: If the protocol file does not exist.
            ValueError: If the file can't be decoded as UTF-8.
        """  # ruff: ignore[extraneous-docstring-exception]
        lines = self._read_protocol_lines(filename)

        findings: list[dict[str, Any]] = []
        tips: dict[str, dict[str, int]] = {}
        gcode_manager = self.gcode_manager
        token = _dry_run.set(True)
        # Captured once for the whole file, not per line: attaching/
        # detaching a handler on every line means every one of them touches
        # logging's process-wide lock for no behavioral benefit.
        # setLevel(INFO) is load-bearing, not just belt-and-suspenders --
        # a logger with no explicit level of its own inherits the *root*
        # logger's configured level (e.g. `tapd --log-level ERROR`), and
        # Python's logging gates on that *before* any handler ever sees the
        # record -- attaching a handler alone wouldn't be enough to still
        # capture WARNINGs (or the INFO-level `finding` notes, e.g. an
        # automatic drawer move) under a quieter root configuration.
        autopipette_logger = logging.getLogger(AutoPipette.__module__)
        warning_capture = _LineWarningCapture()
        original_level = autopipette_logger.level
        autopipette_logger.setLevel(logging.INFO)
        autopipette_logger.addHandler(warning_capture)
        try:
            with (
                self.domain_state_snapshot(restore="always"),
                gcode_manager.batch_mode(),
                self._pausing_when_out_of_tips(),
                self._all_safeties_on(),
            ):
                self._sync_plunger()
                self._seed_drawer_model()
                self._reset_dip_trackers()
                self._autopipette.z_now = None  # unknown at protocol start
                interlock = self._interlock_model()
                boxes = self._autopipette.location_manager.tipbox_manager.boxes
                left = {name: box.remaining for name, box in boxes.items()}
                taken = self._autopipette.tips_taken
                taken.clear()
                for line_number, raw_line in enumerate(lines, start=1):
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    self._dispatch_protocol_line_for_validation(
                        line, line_number, findings, warning_capture, interlock
                    )
                # Pickups, not left - remaining: a box that runs out is
                # modelled as reloaded, so remaining would undercount.
                tips = {
                    name: {"needed": count, "left": left.get(name, 0)}
                    for name, count in taken.items()
                }
        finally:
            autopipette_logger.removeHandler(warning_capture)
            autopipette_logger.setLevel(original_level)
            _dry_run.reset(token)
            gcode_manager.clear_buffer()

        error_count = sum(1 for f in findings if f["severity"] == "error")
        if not findings:
            message = "No issues found."
        else:
            warning_count = sum(1 for f in findings if f["severity"] == "warning")
            info_count = sum(1 for f in findings if f["severity"] == "info")
            message = (
                f"{len(findings)} finding(s): {error_count} error(s), "
                f"{warning_count} warning(s), {info_count} info."
            )
        return CommandResult(
            ok=error_count == 0,
            message=message,
            data={
                "findings": findings,
                "tips": tips,
                "description": _leading_comment(lines),
            },
        )

    def _interlock_model(self) -> InterlockModel | None:
        """Seed :class:`InterlockModel` for a dry run (issue #149).

        Plate positions come from the compile-time drawer model, already
        seeded from live state; Z and the plunger from live state.

        Returns:
            The model, or None on a machine with no plates and no P axis,
            whose findings are then exactly as before.
        """
        axes = self.axis_config
        state = self.moonraker_state
        if state is None or not (axes.plates or axes.pipette):
            return None
        return InterlockModel(
            axes,
            z=state.axis_position("Z") if "z" in state.homed_axes else None,
            plates=self._autopipette.location_manager.drawer_positions,
            plunger_homed=state.is_plunger_homed(),
        )

    def _dispatch_protocol_line_for_validation(
        self,
        line: str,
        line_number: int,
        findings: list[dict[str, Any]],
        warning_capture: _LineWarningCapture,
        interlock: InterlockModel | None = None,
    ) -> None:
        """Dispatch one line during :meth:`validate_protocol`'s dry run.

        The catch-and-continue counterpart to :meth:`_dispatch_protocol_line`:
        a line that would normally abort the whole batch instead becomes one
        recorded finding, appended to ``findings`` in place, and replay
        continues with the next line. ``break``/``save_locations`` are
        intercepted here, before ever reaching the real dispatch tables --
        ``save_locations`` would otherwise write a real file -- and recorded
        as informational findings rather than executed.
        A WARNING the domain layer logs while dispatching the line (e.g.
        ``AutoPipette.fit_air_volumes`` shrinking an air gap) is captured and
        recorded as a "warning" finding too (and an INFO record carrying
        ``extra={"finding": "info"}``, e.g. an automatic drawer move, as an
        "info" one), the same translation this
        method already does for a raised exception ("error") or a soft
        ``CommandResult(ok=False)`` ("warning") -- no new per-check logic,
        just one more source translated into the same finding shape. Drained
        regardless of whether the line also raised, so a warning logged
        immediately before a failure in the same call isn't lost.

        Args:
            line: One non-blank, non-comment protocol-file line.
            line_number: The line's 1-indexed position in the source file,
                for the finding's ``line_number`` field.
            findings: The running list of findings for this validation pass;
                appended to in place.
            warning_capture: The whole-file handler :meth:`validate_protocol`
                attached; drained here so a captured message is attributed
                to the line that caused it.
            interlock: Klipper's interlock model (issue #149), fed the
                G-code a successful line emitted; None on a machine without
                plates or a P axis.
        """
        try:
            tokens = self._tokenize_protocol_line(line)
        except ValueError as exc:
            findings.append(_finding(line_number, "", "error", str(exc)))
            return
        if tokens is None:
            return
        command_name, _rest = tokens

        if command_name == "break":
            findings.append(
                _finding(
                    line_number,
                    command_name,
                    "info",
                    f"Breakpoint at line {line_number}.",
                )
            )
            return
        if command_name == "save_locations":
            findings.append(
                _finding(
                    line_number,
                    command_name,
                    "info",
                    "save_locations skipped during validation (no file written).",
                )
            )
            return

        error_message: str | None = None
        result: CommandResult | None = None
        emitted = len(self.gcode_manager.get_buffer())
        try:
            result = self._dispatch_protocol_line(line)
        except Exception as exc:
            error_message = str(exc)
            # Drop whatever the failed line left half-built, so it isn't
            # checked as the next line's G-code.
            self._autopipette.get_gcode()

        for severity, message in warning_capture.drain():
            findings.append(_finding(line_number, command_name, severity, message))

        if error_message is not None:
            findings.append(_finding(line_number, command_name, "error", error_message))
            return
        assert result is not None
        if interlock is not None:
            gcode = self.gcode_manager.get_buffer()[emitted:]
            for severity, message in interlock.check(gcode):
                findings.append(_finding(line_number, command_name, severity, message))
        if not result.ok:
            findings.append(
                _finding(line_number, command_name, "warning", result.message)
            )

    def emergency_stop(self) -> CommandResult:
        """Send an emergency stop to the pipette.

        Returns:
            Result confirming the stop was sent.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._send_moonraker_control(self.mrr.printer_emergency_stop())
        return CommandResult(
            ok=True,
            message="Emergency stop sent. Re-home the pipette before continuing.",
        )

    @refuse_while_running
    def firmware_restart(self) -> CommandResult:
        """Restart Klipper's firmware, recovering it from a shutdown.

        Sends Moonraker's ``printer.firmware_restart`` (issue #272). Refused
        while a protocol run is active, which it would kill; a shutdown
        already ends a run that reached Klipper. The ``util.firmware_restart``
        RPC calls this outside the dispatch lock, like ``run.stop``.

        Returns:
            Result confirming the restart was sent, or the run-lock refusal.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._send_moonraker_control(self.mrr.printer_firmware_restart())
        return CommandResult(
            ok=True,
            message="Firmware restart sent. Home the pipette once Klipper is ready.",
        )

    def send_pause(self) -> CommandResult:
        """Pause the current print job on Moonraker.

        Returns:
            Result confirming the pause request was sent.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._send_moonraker_control(self.mrr.printer_print_pause())
        return CommandResult(ok=True, message="Protocol paused.")

    def send_resume(self) -> CommandResult:
        """Resume the current print job on Moonraker.

        Returns:
            Result confirming the resume request was sent.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._send_moonraker_control(self.mrr.printer_print_resume())
        return CommandResult(ok=True, message="Protocol resumed.")

    def send_cancel(self) -> CommandResult:
        """Cancel the current print job on Moonraker.

        Returns:
            Result confirming the cancel request was sent.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._send_moonraker_control(self.mrr.printer_print_cancel())
        return CommandResult(ok=True, message="Protocol canceled.")

    def _send_moonraker_control(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send a print-control JSON-RPC request to Moonraker.

        Args:
            request: JSON-RPC request dict, e.g. from
                ``MoonrakerRequests.printer_print_pause()``.

        Returns:
            The raw JSON-RPC response.

        Raises:
            RuntimeError: If there is no connected WebSocket client.
        """
        if self.client is None or not self.client.is_connected():
            raise RuntimeError(_NOT_CONNECTED_MSG)
        return self.client.send_jsonrpc(request)

    async def cancel_run(self) -> RunStatus:
        """Cancel the active run.

        Deliberately bypasses ``self._lock``: that lock can be held for a
        long time by an in-progress run, but :meth:`send_cancel` only sends a
        Moonraker control RPC — it never touches the G-code buffer or
        ``AutoPipette`` domain state — so it's safe to run concurrently, and
        it must be able to interrupt a run that's stuck.

        Returns:
            The current run status (not necessarily yet reflecting the
            cancellation — real state updates happen later via Moonraker's
            print_stats transition, or, for a run still being prepared,
            when its replay stops before the upload).
        """
        if not await asyncio.to_thread(self._cancel_before_hand_off):
            await asyncio.to_thread(self.send_cancel)
        await asyncio.to_thread(self._outputs_off)
        return self._current

    def _cancel_before_hand_off(self) -> bool:
        """Cancel a run whose G-code hasn't reached Moonraker yet.

        Waits for an upload already under way, so the cancel then goes to
        the print it started rather than racing it (issue #184).

        Returns:
            True if a run being prepared was cancelled here, False if
            there's no such run and the cancel should go to Moonraker.
        """
        with self._handoff_lock:
            if self._current.status != "running" or self._handed_off:
                return False
            self._cancel_requested = True
            return True

    async def pause_run(self) -> RunStatus:
        """Pause the active run.

        See :meth:`cancel_run` for why this bypasses ``self._lock``.

        Returns:
            The current run status.
        """
        await asyncio.to_thread(self.send_pause)
        return self._current

    async def resume_run(self) -> RunStatus:
        """Resume the active run.

        See :meth:`cancel_run` for why this bypasses ``self._lock``.

        Klipper's interlock checks ``RESUME`` too (its ``RESTORE_GCODE_STATE
        MOVE=1``): if returning the tip would hit a drawer, Klipper refuses
        and the job stays paused. That refusal is reported on the run status
        instead of raised, and the next successful resume clears it (issue
        #150).

        Returns:
            The current run status.

        Raises:
            JsonRpcError: If Moonraker refuses the resume for any reason
                other than the interlock (today's handling).
        """
        try:
            await asyncio.to_thread(self.send_resume)
        except JsonRpcError as exc:
            refusal = parse_interlock_refusal(str(exc.error.get("message", "")))
            if refusal is None:
                raise
            self._current = replace(
                self._current,
                message=f"Paused: resume refused. {refusal.text}. "
                "Move the plate to a tip-safe position, then resume.",
                refusal=refusal,
            )
            self._broadcast_status()
        else:
            if self._current.refusal is not None:
                self._current = replace(
                    self._current,
                    message=f"Running {self._current.filename}",
                    refusal=None,
                )
                self._broadcast_status()
        return self._current

    async def stop_run(self) -> RunStatus:
        """Send an emergency stop, interrupting the active run if any.

        See :meth:`cancel_run` for why this bypasses ``self._lock``.

        Returns:
            The current run status.
        """
        await asyncio.to_thread(self.emergency_stop)
        return self._current

    def get_status(self) -> RunStatus:
        """Return the current (or most recent) run status."""
        return self._current

    def status_dict(self) -> dict[str, Any]:
        """Describe the run status for ``run.status``/``notify_run_status``.

        Returns:
            `RunStatus.to_dict`, plus ``homing_invalidated`` and
            ``last_job`` (``{filename, state, message}`` for the last
            immediate job Klipper finished, or None while one is pending),
            ``klippy_state`` (``ready``, ``shutdown``, ``disconnected``...;
            ``unknown`` until Moonraker reports it, so always without a
            Moonraker connection, issue #303), ``klippy_message`` and
            ``safeties_off``, the sorted names of the safeties turned off,
            and ``safeties_unavailable``, those that can't be toggled
            (Klipper's, until it reports their variables; issues #309, #388).
        """
        state = self.moonraker_state
        return {
            **self._current.to_dict(),
            "homing_invalidated": self._homing_invalidated,
            "last_job": self._last_job,
            "klippy_state": state.klippy_state if state is not None else "unknown",
            "klippy_message": state.klippy_message if state is not None else "",
            "safeties_off": sorted(self.safeties_off),
            "safeties_unavailable": sorted(self._klipper_safeties(None)),
        }

    @property
    def _homing_invalidated(self) -> bool:
        """Whether a live config change made Klipper's homed state untrustworthy.

        Set by a pipette/gantry/system change (issue #33) and cleared by a
        full ``init``/``home all``. A change is pushed to clients, since
        Klipper keeps reporting the axes homed.
        """
        return self._homing_invalidated_flag

    @_homing_invalidated.setter
    def _homing_invalidated(self, value: bool) -> None:
        if value != self._homing_invalidated_flag:
            self._homing_invalidated_flag = value
            self._broadcast_status()

    def list_protocols(self) -> list[dict[str, str]]:
        """List available protocol files.

        Returns:
            List of ``{"name": stem, "filename": relative path}`` dicts,
            sorted by path, from every subfolder of the shared repo's
            ``protocols/`` and the per-machine local config root's. A path
            present in both resolves to the local one (see
            `LocalConfigRoots.list_tree`).
        """
        files = LocalConfigRoots.list_tree("protocols", "*.pipette")
        return [{"name": path.stem, "filename": name} for name, path in files.items()]

    async def ping(self) -> dict[str, bool]:
        """Health check for control-plane clients.

        Returns:
            Dict indicating whether the daemon's Moonraker connection is up.
        """
        connected = self.client is not None and self.client.is_connected()
        return {"connected_to_moonraker": connected}

    def _handle_print_state_change(self, new_state: str) -> None:
        """Map a Moonraker ``print_stats.state`` transition onto run status.

        Args:
            new_state: New Klipper ``print_stats.state`` value (e.g.
                "printing", "complete", "error", "cancelled", "standby").

        Note:
            Invoked from the WebSocket client's background thread; marshals
            back onto the service's own event loop before touching any
            asyncio-guarded state.
        """
        if self._loop is None or self.moonraker_state is None:
            return
        # Read now, on this thread: Klipper sets the message with the state.
        # A pause's reason is the M117 shown just before it.
        message = (
            self.moonraker_state.display_message
            if new_state == "paused"
            else self.moonraker_state.print_message
        )
        asyncio.run_coroutine_threadsafe(
            self._apply_print_state_change(new_state, message), self._loop
        )

    def _handle_progress_change(self, progress: float) -> None:
        """Marshal a ``virtual_sdcard.progress`` change onto the service loop.

        Args:
            progress: The new progress, 0 to 1.
        """
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(self._apply_progress(progress), self._loop)

    async def _apply_progress(self, progress: float) -> None:
        """Put the print's progress on a running run's status, and broadcast it.

        Args:
            progress: The new progress, 0 to 1.
        """
        async with self._lock:
            if self._current.status != "running":
                return
            self._current = replace(self._current, progress=progress)
            self._broadcast_status()

    async def _apply_print_state_change(
        self, new_state: str, message: str = ""
    ) -> None:
        """Update run status from a print-state transition, and broadcast it.

        Args:
            new_state: New Klipper ``print_stats.state`` value.
            message: Klipper's ``print_stats.message``, or for ``paused``
                the display message. An interlock refusal in an error is
                reported specifically (issue #150); any other text keeps the
                generic "Print job error".
        """
        async with self._lock:
            if self._current.status != "running":
                return
            if new_state == "paused":
                self._current = replace(
                    self._current,
                    paused=True,
                    message=f"Paused: {message or 'press Resume to continue'}",
                )
            elif new_state == "printing" and self._current.paused:
                self._current = replace(
                    self._current,
                    paused=False,
                    started=True,
                    message=f"Running {self._current.filename}",
                )
            elif new_state == "printing":
                self._current = replace(self._current, started=True)
            elif new_state == "complete":
                self._current = RunStatus(
                    status="done",
                    message="Protocol completed successfully",
                    run_id=self._current.run_id,
                    filename=self._current.filename,
                    progress=1.0,
                )
            elif new_state in ("error", "cancelled"):
                refusal = (
                    parse_interlock_refusal(message) if new_state == "error" else None
                )
                self._current = RunStatus(
                    status="error",
                    message=f"Print job {new_state}"
                    + (f": {refusal.text}" if refusal else ""),
                    run_id=self._current.run_id,
                    filename=self._current.filename,
                    refusal=refusal,
                )
            elif new_state == "standby" and self._current.started:
                # Klipper restarted unseen: no print is loaded any more.
                # Before the start it is just Klipper loading the new file.
                self._end_run("error", "Print job ended: Klipper lost it")
                return
            else:
                return
            self._broadcast_status()

    async def _poll_job(self, job: _PendingJob) -> None:
        """Ask Klipper how an immediate job is doing until it ends (#356).

        Polls ``print_stats`` (:func:`job_poll_delays`), outside the dispatch
        lock, until it reads an end state for the job's file or the job is no
        longer pending. ``printer.print.start`` has returned, so
        ``print_stats`` describes this job. A failed query (no connection)
        is retried, so a job that ended while Moonraker was unreachable
        settles on reconnect.

        Args:
            job: The job just started.
        """
        config = self._autopipette.system_config
        query = self.mrr.printer_objects_query({
            "print_stats": ["state", "filename", "message"]
        })
        for delay in job_poll_delays(config.job_poll_first_ms, config.job_poll_max_ms):
            await asyncio.sleep(delay)
            client = self.client
            if self._pending_job is not job or client is None:
                return
            try:
                response = await asyncio.to_thread(client.send_jsonrpc, query)
            except Exception:
                logger.debug("print_stats poll failed; retrying", exc_info=True)
                continue
            status = as_dict(as_dict(response.get("result")).get("status"))
            stats = as_dict(status.get("print_stats"))
            state = _JOB_ENDS.get(str(stats.get("state")))
            if state is None or stats.get("filename") != job.filename:
                continue
            tracker = self.moonraker_state
            message = stats.get("message")
            if not isinstance(message, str) or not message:
                message = tracker.gcode_error if tracker is not None else ""
            await self._settle_job(job, state, message)
            return

    async def _settle_job(self, job: _PendingJob, state: str, message: str) -> None:
        """Record how the pending immediate job ended, if it still is pending.

        Args:
            job: The job that ended.
            state: ``completed`` runs its ``on_complete``; anything else
                (``error``, ``cancelled``, ``klippy_shutdown``, ...) is a
                failure.
            message: Klipper's error text, or empty.
        """
        async with self._lock:
            if self._pending_job is not job:
                return
            self._pending_job = None
            self._last_job = {
                "filename": job.filename,
                "state": state,
                "message": message,
            }
            if state == "completed" and job.on_complete is not None:
                job.on_complete()
            self._broadcast_status()

    def _handle_safety_change(self) -> None:
        """Marshal a change of a Klipper ``_SAFETY`` switch onto the loop."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._apply_safety_change)

    def _apply_safety_change(self) -> None:
        """Pass Klipper's switches into the domain layer and push them."""
        self._apply_safeties(self.safeties_off)
        self._broadcast_status()

    def _handle_klippy_state_change(self, new_state: str) -> None:
        """Marshal a Klippy state change onto the loop (issue #258).

        Args:
            new_state: Klippy's new state.
        """
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._apply_klippy_state_change, new_state)

    def _apply_klippy_state_change(self, new_state: str) -> None:
        """Push Klippy's new state, ending a run it can no longer continue.

        A print doesn't survive Klipper going down, and its ``print_stats``
        may never say so; a run left ``running`` would lock config and
        refuse Home for good (issue #263). A run still being compiled is
        left to its own upload, which fails. The push doesn't wait for the
        dispatch lock, which a compiling run holds.

        Args:
            new_state: Klippy's new state.
        """
        if new_state != "ready" and self._handed_off:
            self._end_run("error", f"Print job ended: Klipper {new_state}")
        job, tracker = self._pending_job, self.moonraker_state
        if new_state != "ready" and job is not None and tracker is not None:
            # The job died with Klippy (issue #356).
            task = asyncio.ensure_future(
                self._settle_job(
                    job,
                    f"klippy_{new_state}",
                    tracker.gcode_error or tracker.klippy_message,
                )
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        self._broadcast_status()

    def _broadcast_status(self) -> None:
        """Push the current run status to control-plane clients, if wired up."""
        if self._broadcast_callback is None:
            return
        self._broadcast_callback("notify_run_status", self.status_dict())


def _curve(volumes_ul: list[float], travel_mm: list[float]) -> dict[str, Any]:
    """Describe a calibration curve the way `see_calibration` reports one.

    Args:
        volumes_ul: Calibration volumes in μL.
        travel_mm: Paired plunger travel in mm.

    Returns:
        ``volumes_ul``, ``travel_mm``, and the fitted line's ``slope`` and
        ``intercept`` (``travel_mm == slope * volume_ul + intercept``).
    """
    slope, intercept = VolumeConverter(volumes_ul, travel_mm).get_fit_coefficients()
    return {
        "volumes_ul": volumes_ul,
        "travel_mm": travel_mm,
        "slope": slope,
        "intercept": intercept,
    }


class _LineWarningCapture(logging.Handler):
    """Collects WARNING+ log messages emitted while dispatching one line.

    Also collects INFO records logged with ``extra={"finding": "info"}``
    (e.g. ``AutoPipette.ensure_drawer_at_stop``'s automatic drawer move),
    as "info" findings; other INFO records are ignored.

    Attached to ``AutoPipette.__module__``'s logger (scoped narrowly to the
    domain layer, not the root logger, so it doesn't also double-count this
    module's own "Unknown command" warning, which
    ``_dispatch_protocol_line_for_validation`` already turns into a finding
    via its ``CommandResult(ok=False)`` instead) for the whole
    :meth:`AutoPipetteService.validate_protocol` call, then drained once per
    line via :meth:`drain` so messages are still attributed to the exact
    line that caused them.
    """

    def __init__(self) -> None:
        """Initialize with an empty capture buffer."""
        super().__init__(level=logging.INFO)
        self._messages: list[tuple[Literal["warning", "info"], str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Record one log message's rendered text.

        Args:
            record: The captured log record.
        """
        if record.levelno >= logging.WARNING:
            self._messages.append(("warning", record.getMessage()))
        elif getattr(record, "finding", None) == "info":
            self._messages.append(("info", record.getMessage()))

    def drain(self) -> list[tuple[Literal["warning", "info"], str]]:
        """Return and clear the messages captured since the last drain.

        Returns:
            ``(severity, message)`` pairs captured since construction or the
            last call to this method, in order.
        """
        messages, self._messages = self._messages, []
        return messages


def _finding(
    line_number: int,
    command: str,
    severity: Literal["error", "warning", "info"],
    message: str,
) -> dict[str, Any]:
    """Build one ``validate_protocol`` finding dict.

    Args:
        line_number: The finding's 1-indexed source line.
        command: The line's command name, or "" if the line couldn't even
            be tokenized.
        severity: One of "error"/"warning"/"info".
        message: Human-readable detail.

    Returns:
        ``{"line_number", "command", "severity", "message"}``.
    """
    return {
        "line_number": line_number,
        "command": command,
        "severity": severity,
        "message": message,
    }


@dataclass(frozen=True)
class _LineCommand:
    """One entry in the protocol-file line dispatch table.

    Attributes:
        parser: Parser for this command's arguments, or None for a
            zero-argument command (e.g. ``next_tip``).
        args_cls: The ``*Args`` dataclass ``parser`` produces, or None to
            match ``parser``.
        method: The corresponding *unbound* ``AutoPipetteService`` method
            (``AutoPipetteService.move``, not a bound instance method) --
            called as ``method(service_instance, args)`` (or
            ``method(service_instance)`` when ``args_cls`` is None).
    """

    parser: Cmd2ArgumentParser | None
    args_cls: type | None
    method: Callable[..., CommandResult]


#: Maps a protocol-file command's bare name (e.g. "move", not "movement.move")
#: to how to parse and dispatch it -- built once at import time, directly
#: from the same parsers/dataclasses/methods Phase 1 already wired into
#: ``ControlServer``/``RemoteTapShell``, so there's one source of truth for
#: "command name -> parser -> service method", not three. Deliberately
#: defined at module scope, after the class body, since it references
#: ``AutoPipetteService``'s own methods as plain (unbound) functions.
#:
#: Single-bare-string-argument commands (no argparse parser/``*Args``
#: dataclass) go in :data:`_STR_ARG_DISPATCH` instead. ``break`` is handled
#: specially in ``_dispatch_protocol_line`` rather than listed in either
#: table, since it isn't an ``AutoPipetteService`` method at all. Diagnostic
#: commands (``ws_status``, ``ping_moonraker``, ``send_raw``, etc.) and
#: reporting commands (``list_locations``, ``list_liquids``, etc.) are
#: deliberately not protocol-file-dispatchable at all -- there's no
#: sensible use for them mid-protocol-replay, matching their behavior
#: before migration Phase 4.
_LINE_DISPATCH: dict[str, _LineCommand] = {
    "init": _LineCommand(None, None, AutoPipetteService.init),
    "home": _LineCommand(TAPCmdParsers.parser_home, HomeArgs, AutoPipetteService.home),
    "move": _LineCommand(TAPCmdParsers.parser_move, MoveArgs, AutoPipetteService.move),
    "move_loc": _LineCommand(
        TAPCmdParsers.parser_move_loc, MoveLocArgs, AutoPipetteService.move_loc
    ),
    "move_rel": _LineCommand(
        TAPCmdParsers.parser_move_rel, MoveRelArgs, AutoPipetteService.move_rel
    ),
    "plate_move": _LineCommand(
        TAPCmdParsers.parser_plate_move, PlateMoveArgs, AutoPipetteService.plate_move
    ),
    "plates_out": _LineCommand(None, None, AutoPipetteService.plates_out),
    "plate_shake": _LineCommand(
        TAPCmdParsers.parser_plate_shake,
        PlateShakeArgs,
        AutoPipetteService.plate_shake,
    ),
    "plunger_jog": _LineCommand(
        TAPCmdParsers.parser_plunger_jog,
        PlungerJogArgs,
        AutoPipetteService.plunger_jog,
    ),
    "aspirate": _LineCommand(
        TAPCmdParsers.parser_aspirate, AspirateArgs, AutoPipetteService.aspirate
    ),
    "dispense": _LineCommand(
        TAPCmdParsers.parser_dispense, DispenseArgs, AutoPipetteService.dispense
    ),
    "pipette": _LineCommand(
        TAPCmdParsers.parser_pipette, PipetteArgs, AutoPipetteService.transfer
    ),
    "next_tip": _LineCommand(None, None, AutoPipetteService.next_tip),
    "eject_tip": _LineCommand(None, None, AutoPipetteService.eject_tip),
    "dispose_tip": _LineCommand(None, None, AutoPipetteService.dispose_tip),
    "change_tip": _LineCommand(
        TAPCmdParsers.parser_change_tip, ChangeTipArgs, AutoPipetteService.change_tip
    ),
    "set": _LineCommand(TAPCmdParsers.parser_set, SetArgs, AutoPipetteService.set),
    "coor": _LineCommand(TAPCmdParsers.parser_coor, CoorArgs, AutoPipetteService.coor),
    "plate": _LineCommand(
        TAPCmdParsers.parser_plate, PlateArgs, AutoPipetteService.plate
    ),
    "reset_dip": _LineCommand(
        TAPCmdParsers.parser_reset_dip, ResetPlateArgs, AutoPipetteService.reset_dip
    ),
    "reset_plate": _LineCommand(
        TAPCmdParsers.parser_reset_plate, ResetPlateArgs, AutoPipetteService.reset_plate
    ),
    "reset_plates": _LineCommand(None, None, AutoPipetteService.reset_plates),
    "del_loc": _LineCommand(
        TAPCmdParsers.parser_del_loc, DelLocArgs, AutoPipetteService.del_loc
    ),
    "clear_locs": _LineCommand(None, None, AutoPipetteService.clear_locs),
    "load_locations": _LineCommand(
        TAPCmdParsers.parser_load_locations,
        LoadLocationsArgs,
        AutoPipetteService.load_locations,
    ),
    "unload_locations": _LineCommand(
        TAPCmdParsers.parser_unload_locations,
        UnloadLocationsArgs,
        AutoPipetteService.unload_locations,
    ),
    "reset_tips": _LineCommand(
        TAPCmdParsers.parser_reset_tips, ResetTipsArgs, AutoPipetteService.reset_tips
    ),
    "reset_tips_all": _LineCommand(None, None, AutoPipetteService.reset_tips_all),
    "disable_tipbox": _LineCommand(
        TAPCmdParsers.parser_disable_tipbox,
        ResetTipsArgs,
        AutoPipetteService.disable_tipbox,
    ),
    "enable_tipbox": _LineCommand(
        TAPCmdParsers.parser_enable_tipbox,
        ResetTipsArgs,
        AutoPipetteService.enable_tipbox,
    ),
    "set_tips": _LineCommand(
        TAPCmdParsers.parser_set_tips, SetTipsArgs, AutoPipetteService.set_tips
    ),
    "tips": _LineCommand(TAPCmdParsers.parser_tips, TipsArgs, AutoPipetteService.tips),
    "wait": _LineCommand(TAPCmdParsers.parser_wait, WaitArgs, AutoPipetteService.wait),
    "trigger": _LineCommand(
        TAPCmdParsers.parser_trigger, TriggerArgs, AutoPipetteService.trigger
    ),
    "gcode_print": _LineCommand(
        TAPCmdParsers.parser_gcode_print, GcodePrintArgs, AutoPipetteService.gcode_print
    ),
    "vol_to_mm": _LineCommand(
        TAPCmdParsers.parser_vol_to_mm,
        VolToMmArgs,
        AutoPipetteService.vol_to_mm,
    ),
}

#: Protocol-file commands that take one bare positional string argument
#: (no argparse parser/``*Args`` dataclass) -- see :data:`_LINE_DISPATCH`'s
#: docstring for why this is a separate table.
_STR_ARG_DISPATCH: dict[str, Callable[[AutoPipetteService, str], CommandResult]] = {
    "switch_liquid": AutoPipetteService.switch_liquid,
    "load_liquid": AutoPipetteService.load_liquid,
    "load_pipette": AutoPipetteService.swap_pipette_in_protocol,
    "save_locations": AutoPipetteService.save_locations,
}
