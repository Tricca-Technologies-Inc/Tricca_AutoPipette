"""A minimal duck-typed stand-in for ``daemon.moonraker_state.MoonrakerStateTracker``.

Exposes ``is_homed()`` -- called by ``daemon/service.py``'s ``require_homed``
decorator -- plus ``save_tip_liquid_state()`` and ``save_tip_presence()`` --
called by its ``persist_tip_liquid_state`` and ``persist_tip_presence``
decorators -- so tests can control homed state and assert on persisted state
directly, without subscribing to a real Moonraker connection.

Also implements the handful of lifecycle methods ``AutoPipetteService.connect``
calls unconditionally (``start``, ``on_print_state_change``,
``load_tip_liquid_state``) as no-ops/empty defaults, since a real
``ControlServer.start()`` -- used by the control-plane-level tests under
``tests/cli/`` -- calls ``service.start()`` -> ``connect()`` for real, unlike
the plain ``AutoPipetteService`` unit tests that dispatch methods directly and
never touch this lifecycle at all.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tricca_autopipette.daemon.moonraker_state import AxisConfig


class FakeMoonrakerState:
    """Fake homed-state source, settable directly by a test."""

    def __init__(self, *, homed: bool = False) -> None:
        """Initialize with a starting homed state.

        Args:
            homed: Initial value ``is_homed()`` should report.
        """
        self._homed = homed
        self.saved_states: list[tuple[str, bool, str | None]] = []
        self.saved_tip_presence: list[dict[str, Any]] = []
        #: What ``load_tip_presence`` should return; set by a test to simulate
        #: state persisted by a previous daemon run.
        self.stored_tip_presence: dict[str, Any] = {}
        #: What ``load_tip_liquid_state`` should return; empty by default,
        #: matching a first run with nothing persisted yet.
        self.stored_tip_liquid_state: dict[str, Any] = {}
        self._print_state_callback: Callable[[str], None] | None = None
        self._progress_callback: Callable[[float], None] | None = None
        self._klippy_state_callback: Callable[[str], None] | None = None
        #: Klippy's ``webhooks`` state and message (issue #258).
        self.klippy_state = "ready"
        self.klippy_message = ""
        #: How many times ``refresh`` re-sent the status snapshot.
        self.refresh_count = 0
        #: Klipper's ``print_stats.message``, read with each state change.
        self.print_message = ""
        #: The last ``!! `` gcode response since the job started.
        self.gcode_error = ""
        #: Klipper's ``display_status.message`` (the last ``M117``).
        self.display_message = ""
        #: What Klipper's plate/plunger axis config reads as; "not
        #: configured" by default, like a machine without the axis expansion.
        self.axis_config = AxisConfig()
        #: Plates ``is_plate_homed`` reports homed (issue #140).
        self.homed_plates: set[str] = set()
        #: What ``is_plunger_homed`` reports.
        self.plunger_homed = False
        #: Live raw positions ``axis_position`` reports, by axis letter.
        self.positions: dict[str, float] = {}
        #: Live output states ``output_value`` reports, by name (issue #348).
        self.output_values: dict[str, float] = {}
        #: Klipper's ``_SAFETY`` switches (``descent_check``, issue #309;
        #: ``plate_z_check``, #388); a missing one reads None, like a Klipper
        #: whose plate-macros.cfg predates it.
        self.safety_variables: dict[str, bool] = {}
        self._safety_callback: Callable[[], None] | None = None

    def safety_variable(self, variable: str) -> bool | None:
        """Report a Klipper switch.

        Args:
            variable: The ``_SAFETY`` variable.

        Returns:
            ``safety_variables[variable]``, None if unset.
        """
        return self.safety_variables.get(variable)

    def on_safety_change(self, callback: Callable[[], None]) -> None:
        """Record the safety callback ``connect()`` registers."""
        self._safety_callback = callback

    def set_safety_variable(self, variable: str, value: bool | None) -> None:
        """Change a Klipper switch and fire the callback, as a push would."""
        if value is None:
            self.safety_variables.pop(variable, None)
        else:
            self.safety_variables[variable] = value
        if self._safety_callback is not None:
            self._safety_callback()

    def output_value(self, name: str) -> float | None:
        """Report ``output_values[name]``, None if the test set none.

        Args:
            name: Output name.

        Returns:
            The value the test set, or None.
        """
        return self.output_values.get(name)

    def is_homed(self) -> bool:
        """Return the fake's configured homed state."""
        return self._homed

    @property
    def homed_axes(self) -> frozenset[str]:
        """X/Y/Z all homed when ``is_homed()``, none otherwise."""
        return frozenset("xyz") if self._homed else frozenset()

    def is_plate_homed(self, plate: str) -> bool:
        """Report whether ``plate`` is in ``homed_plates``.

        Args:
            plate: Plate name.

        Returns:
            Whether the test marked it homed.
        """
        return plate in self.homed_plates

    def is_plunger_homed(self) -> bool:
        """Return ``plunger_homed``."""
        return self.plunger_homed

    def axis_position(self, letter: str) -> float | None:
        """Report ``positions[letter]``, None if the test set none.

        Args:
            letter: G-code axis letter.

        Returns:
            The position the test set, or None.
        """
        return self.positions.get(letter)

    def start(self) -> None:
        """No-op: there is no real subscription to start."""

    def on_print_state_change(self, callback: Callable[[str], None]) -> None:
        """Record the callback ``connect()`` registers, for tests that need it.

        Args:
            callback: The function `AutoPipetteService` would have wired to
                real ``print_stats`` transitions.
        """
        self._print_state_callback = callback

    def on_progress_change(self, callback: Callable[[float], None]) -> None:
        """Record the progress callback ``connect()`` registers.

        Args:
            callback: The function `AutoPipetteService` would have wired to
                real ``virtual_sdcard.progress`` changes.
        """
        self._progress_callback = callback

    def refresh(self) -> None:
        """Count a snapshot re-send instead of subscribing."""
        self.refresh_count += 1

    def on_klippy_state_change(self, callback: Callable[[str], None]) -> None:
        """Record the Klippy-state callback ``connect()`` registers."""
        self._klippy_state_callback = callback

    def set_klippy_state(self, state: str, message: str = "") -> None:
        """Change Klippy's state and fire the callback, as a push would."""
        self.klippy_state, self.klippy_message = state, message
        if self._klippy_state_callback is not None:
            self._klippy_state_callback(state)

    def clear_gcode_error(self) -> None:
        """Forget the last ``!! `` response, as a new job starts."""
        self.gcode_error = ""

    def load_tip_liquid_state(self) -> dict[str, Any]:
        """Return whatever a test assigned to ``stored_tip_liquid_state``."""
        return self.stored_tip_liquid_state

    def set_homed(self, homed: bool) -> None:
        """Change the fake's homed state.

        Args:
            homed: New value ``is_homed()`` should report.
        """
        self._homed = homed

    def save_tip_liquid_state(
        self, tip_state: str, has_liquid: bool, current_liquid: str | None
    ) -> None:
        """Record a persisted-state call for later assertion.

        Args:
            tip_state: ``TipState`` value (as a string) that was persisted.
            has_liquid: Whether liquid was in the tip at persist time.
            current_liquid: Name of the active liquid profile, or None.
        """
        self.saved_states.append((tip_state, has_liquid, current_liquid))

    def save_tip_presence(self, snapshot: dict[str, Any]) -> None:
        """Record a persisted tip-presence call for later assertion.

        Args:
            snapshot: Per-tipbox records as produced by
                ``TipBoxManager.snapshot``.
        """
        self.saved_tip_presence.append(snapshot)

    def load_tip_presence(self) -> dict[str, Any]:
        """Return the tip presence a previous run would have persisted.

        Returns:
            Whatever a test assigned to ``stored_tip_presence``; empty by
            default, matching a first run.
        """
        return self.stored_tip_presence
