"""AutoPipette controller and configuration management.

This module provides the main AutoPipette class for controlling automated
pipetting operations with JSON-based configuration.

The AutoPipette class manages:
- G-code command generation and buffering
- Location and plate management
- Pipetting operations (aspirate, dispense, tip handling)
- Volume calculations and transfer chunking
- Multi-liquid protocol support

JSON configuration loading and validation is the job of ``JsonConfigManager``,
injected into the constructor rather than performed by ``AutoPipette`` itself.

Example:
    >>> from tricca_autopipette.core.json_config_manager import JsonConfigManager
    >>> from tricca_autopipette.core.location_manager import LocationManager
    >>> pipette = AutoPipette(JsonConfigManager(), LocationManager())  # doctest: +SKIP
    >>> pipette.init_pipette()  # doctest: +SKIP
    >>>
    >>> # Switch liquids during protocol
    >>> pipette.switch_liquid("water")  # doctest: +SKIP
    >>> pipette.pipette(vol_ul=100, source="plate_a", dest="plate_b")  # doctest: +SKIP
    >>>
    >>> pipette.switch_liquid("methanol")  # doctest: +SKIP
    >>> pipette.pipette(vol_ul=50, source="plate_c", dest="plate_d")  # doctest: +SKIP
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Sequence
from typing import NamedTuple

from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.core.gcode_buffer import GCodeBuffer
from tricca_autopipette.core.gcode_commands import GCode, GCodeCommands
from tricca_autopipette.core.json_config_manager import JsonConfigManager
from tricca_autopipette.core.location_manager import LocationManager
from tricca_autopipette.core.pipette_constants import (
    CoordinateSystem,
    PhysicalConstants,
)
from tricca_autopipette.core.pipette_exceptions import (
    NotALocationError,
    NotHomedError,
    NoTipOriginError,
    NoWasteContainerError,
    TipAlreadyOnError,
    VolumeCapacityError,
)
from tricca_autopipette.core.pipette_models import (
    AbsolutePlunger,
    FluidDisplacement,
    GantryKinematics,
    PipetteModel,
    PipetteState,
    PipetteSyringeKinematics,
    SystemConfig,
    TipEnd,
    TipState,
)
from tricca_autopipette.core.plates import Plate, TipBox, WasteContainer
from tricca_autopipette.core.splits import Split
from tricca_autopipette.core.traversal import well_id_to_rc
from tricca_autopipette.core.volume_converter import VolumeConverter


class DispenseTarget(NamedTuple):
    """One stop of `AutoPipette.dispense_to`.

    Attributes:
        dest: Destination plate name.
        row: Well row, or None for the plate's next well.
        col: Well column, or None for the plate's next well.
        volume: Volume to dispense in μL, or None for all that is left.
    """

    dest: str
    row: int | None
    col: int | None
    volume: float | None


#: Float noise tolerated at a stage-2 plunger limit before refusing (mm).
_PLUNGER_EPS_MM = 1e-6


def even_chunks(total: float, max_chunk: float) -> list[float]:
    """Split a volume into the fewest near-equal chunks that each fit.

    Chunks are whole microlitres where that keeps every chunk within
    `max_chunk`, the larger ones last; any fraction goes on the first.
    Otherwise every chunk is exactly ``total / n``.

    Args:
        total: Volume to split, in μL.
        max_chunk: Largest volume one chunk may hold, in μL.

    Returns:
        The chunk volumes in μL, summing to `total`; empty for nothing.

    Example:
        >>> even_chunks(1000.0, 490.0)
        [333.0, 333.0, 334.0]
    """
    tol = PhysicalConstants.VOLUME_TOLERANCE_UL
    if total <= tol:
        return []
    n = math.ceil(total / max_chunk - tol)
    base = math.floor(total / n)
    extra = total - base * n
    whole = int(extra)
    chunks = [float(base)] * (n - whole) + [float(base + 1)] * whole
    chunks[0] += extra - whole
    if max(chunks) > max_chunk + tol:
        return [total / n] * n
    return chunks


class AutoPipette:
    """Main controller class for automated pipette operations.

    Manages all aspects of pipette control including JSON configuration
    loading, G-code generation, location management, and pipetting operations.
    Supports multi-liquid protocols with dynamic liquid switching.

    Attributes:
        logger: Logger instance for debugging and error tracking.
        config_manager: JSON configuration manager.
        system_config: Complete system configuration.
        gantry: Gantry kinematics configuration.
        pipette: Pipette model configuration.
        syringe: Active syringe kinematics (merged with liquid overrides).
        active_liquid: Name of currently active liquid profile.
        volume_converter: Converts between volumes and plunger-travel
            millimetres.
        location_manager: Manages named locations and plates.
        state: Current pipette state (tip, liquid, homed).
        last_syringe_travel_mm: Unsigned plunger travel of the most recent
            `operate_syringe` call, in mm -- what a calibration dispense
            actually commanded.
        plunger: The stage-2 plunger (issue #147), or None for stage 1 and
            machines without a P axis, whose syringe moves stay relative
            ``MANUAL_STEPPER`` moves. Set by ``AutoPipetteService`` from
            Klipper's axis config.
        gantry_accel: The toolhead acceleration tapd last set (mm/s²), which
            a stage-2 plunger move restores after its own.
        gcode_buffers: G-code command buffer.

    Example:
        >>> from tricca_autopipette.core.json_config_manager import JsonConfigManager
        >>> from tricca_autopipette.core.location_manager import LocationManager
        >>> pipette = AutoPipette(
        ...     JsonConfigManager(), LocationManager()
        ... )  # doctest: +SKIP
        >>> pipette.init_pipette()  # doctest: +SKIP
        >>>
        >>> # Multi-liquid protocol
        >>> pipette.switch_liquid("water")  # doctest: +SKIP
        >>> pipette.pipette(
        ...     vol_ul=100, source="plate_a", dest="plate_b"
        ... )  # doctest: +SKIP
        >>>
        >>> pipette.switch_liquid("glycerol")  # doctest: +SKIP
        >>> pipette.pipette(
        ...     vol_ul=50, source="plate_c", dest="plate_d"
        ... )  # doctest: +SKIP
    """

    def __init__(
        self,
        json_config_manager: JsonConfigManager,
        location_manager: LocationManager,
    ) -> None:
        """Initialize pipette controller with JSON configuration.

        Loads configuration from JSON file, initializes buffers, and sets up
        volume conversion. Does not home or initialize hardware - call
        init_pipette() for that.

        Args:
            json_config_manager: Config manager instance that loads JSON configuration.
            location_manager: Location manager instance that loads locations and plates.

        Example:
            >>> from tricca_autopipette.core.json_config_manager import (
            ...     JsonConfigManager,
            ... )
            >>> from tricca_autopipette.core.location_manager import LocationManager
            >>> pipette = AutoPipette(
            ...     JsonConfigManager(), LocationManager()
            ... )  # doctest: +SKIP
        """
        # Logging
        self.logger = logging.getLogger(__name__)
        # Mirrors the last G90/G91 emitted: only absolute targets are
        # checked against the gantry's travel limits.
        self._coor_sys = CoordinateSystem.ABSOLUTE

        self.config_manager = json_config_manager
        self.system_config: SystemConfig = self.config_manager.get_system_config()

        # Extract configuration components
        self.gantry: GantryKinematics = self.system_config.gantry
        self.pipette_model: PipetteModel = self.system_config.pipette

        # Active liquid tracking
        self.active_liquid: str = "water"  # Default liquid

        # Get merged syringe parameters (pipette + liquid overrides)
        self._update_syringe_params()

        # Location management
        self.location_manager = location_manager

        # Components
        self.volume_converter: VolumeConverter = VolumeConverter()

        # State tracking
        self.state = PipetteState()
        self.last_syringe_travel_mm = 0.0
        self.plunger: AbsolutePlunger | None = None
        self.gantry_accel: float = self.gantry.accel_max
        # Set for a protocol run: an empty tipbox pauses the machine for a
        # reload rather than failing the run (see `next_tip`).
        self.pause_when_out_of_tips = False
        # The z_max travel bound (issue #309): tapd turns it off at runtime
        # for maintenance; the other limits stay on.
        self.z_max_check = True
        # Klipper's I2 descent interlock, as Klipper reports it (issue #309);
        # Klipper enforces it, this only names it in the G-code header.
        self.descent_check = True
        # Klipper's plate_z_check, as Klipper reports it (issue #388): off,
        # Klipper allows plate moves with the tip low, and no raise precedes
        # an automatic drawer move.
        self.plate_raise = True
        # The XY travel height rule (issue #297); tapd applies it, this only
        # names it in the G-code header.
        self.xy_travel_height = True
        # Raw Z the emitted G-code leaves the tip at, or None if unknown.
        # Only read inside a batch, where live Z is out of date (issue #297).
        self.z_now: float | None = None
        # Tips picked up per box; validate_protocol clears it and reads it.
        self.tips_taken: Counter[str] = Counter()

        # G-code management
        self.gcode_buffers = GCodeBuffer()
        self.gcode_commands = GCodeCommands()

        # Initialize from loaded config
        self._initialize_from_config()

    def _update_syringe_params(self) -> None:
        """Update syringe parameters with active liquid overrides.

        Merges pipette default parameters with liquid-specific overrides
        to get effective syringe kinematics.
        """
        merged = self.config_manager.get_merged_syringe_params(self.active_liquid)

        # Create a syringe kinematics object with merged parameters
        self.syringe = PipetteSyringeKinematics(
            stepper_name=merged["stepper_name"],
            motor_orientation=merged["motor_orientation"],
            max_volume_ul=merged["max_volume_ul"],
            min_volume_ul=merged["min_volume_ul"],
            capacity_margin_ul=merged["capacity_margin_ul"],
            max_travel_mm=merged["max_travel_mm"],
            lead_mm=merged["lead_mm"],
            calibration_volumes=merged["calibration_volumes"],
            calibration_mm=merged["calibration_mm"],
            speed_aspirate=merged["speed_aspirate"],
            speed_dispense=merged["speed_dispense"],
            speed_air_gap=merged["speed_air_gap"],
            speed_home=merged["speed_home"],
            home_backoff_mm=merged["home_backoff_mm"],
            speed_home_slow=merged["speed_home_slow"],
            accel_home=merged["accel_home"],
            accel_move=merged["accel_move"],
            wait_aspirate_ms=merged["wait_aspirate_ms"],
            wait_dispense_ms=merged["wait_dispense_ms"],
            prewet_cycles=merged["prewet_cycles"],
            prewet_vol_ul=merged["prewet_vol_ul"],
            pre_air_gap_ul=merged["pre_air_gap_ul"],
            post_air_gap_ul=merged["post_air_gap_ul"],
            air_gap_rise_mm=merged["air_gap_rise_mm"],
        )
        self._technique_provenance = self._compute_technique_provenance()

    def _compute_technique_provenance(self) -> dict[str, str]:
        """Tag each merged technique default with where it came from.

        Mirrors ``JsonConfigManager.get_merged_syringe_params``'s own
        liquid-overrides-pipette merge (``is not None`` wins), but records
        *which* tier supplied the value instead of the value itself, for
        ``resolve_technique``/``note_action`` to report alongside the
        resolved numbers.

        Returns:
            Mapping of ``pre_air_gap_ul``/``post_air_gap_ul``/
            ``prewet_cycles``/``prewet_vol_ul`` to either
            ``"liquid:<name>"`` or ``"pipette default"``.
        """
        liquid = self.system_config.liquids[self.active_liquid]
        fields = ("pre_air_gap_ul", "post_air_gap_ul", "prewet_cycles", "prewet_vol_ul")
        return {
            field: (
                f"liquid:{self.active_liquid}"
                if getattr(liquid, field) is not None
                else "pipette default"
            )
            for field in fields
        }

    def note_action(self, message: str) -> None:
        """Record one logical action via both the run log and the G-code.

        Logs ``message`` at INFO and, using the exact same string, adds a
        matching G-code comment immediately ahead of the action's commands
        -- the run log and the G-code file can therefore never end up
        describing an action differently. Also used directly by
        ``AutoPipetteService`` (``daemon/service.py``) for the handful of
        actions -- plain moves, individual-motor homing -- that don't
        already flow through one of this class's own action methods.

        Args:
            message: Human-readable description of the action, e.g.
                ``"Aspirating 50.0μL from 'plate_a'"``.
        """
        self.logger.info(message)
        self.gcode_buffers.add_comment(message)

    def switch_liquid(self, liquid_name: str) -> None:
        """Switch to a different liquid profile.

        Updates the active liquid and reloads syringe parameters with
        liquid-specific overrides. Essential for multi-liquid protocols.

        Args:
            liquid_name: Name of liquid profile to activate.

        Raises:
            ValueError: If liquid not found in system config.

        Example:
            >>> # Multi-liquid protocol
            >>> pipette.switch_liquid("water")  # doctest: +SKIP
            >>> pipette.pipette(100, "water_source", "plate_a")  # doctest: +SKIP
            >>>
            >>> pipette.switch_liquid("methanol")  # doctest: +SKIP
            >>> pipette.pipette(100, "methanol_source", "plate_b")  # doctest: +SKIP
            >>>
            >>> pipette.switch_liquid("water")  # doctest: +SKIP
            >>> pipette.pipette(50, "water_source", "plate_c")  # doctest: +SKIP
        """
        if liquid_name not in self.system_config.liquids:
            available = list(self.system_config.liquids.keys())
            raise ValueError(
                f"Liquid '{liquid_name}' not found. Available liquids: {available}"
            )

        self.active_liquid = liquid_name
        self._update_syringe_params()
        self._init_volume_converter()  # Reload with new calibration

        self.note_action(f"Switched to liquid: {liquid_name}")

    def apply_config(self) -> None:
        """Re-derive everything cached from the config manager's current config.

        Called after `JsonConfigManager.reload` (or a runtime load) so a config
        change takes effect live (issue #33): gantry, pipette model, merged
        syringe parameters, volume converter and G-code header. If the active
        liquid is no longer loaded, falls back to ``water`` (else the first
        loaded liquid) with a WARNING.
        """
        self.system_config = self.config_manager.get_system_config()
        self.gantry = self.system_config.gantry
        self.pipette_model = self.system_config.pipette
        liquids = self.system_config.liquids
        if self.active_liquid not in liquids:
            fallback = "water" if "water" in liquids else sorted(liquids)[0]
            self.logger.warning(
                "Active liquid %r is no longer loaded; switched to %r",
                self.active_liquid,
                fallback,
            )
            self.active_liquid = fallback
        self._update_syringe_params()
        self._initialize_from_config()

    def _initialize_from_config(self) -> None:
        """Initialize pipette from loaded configuration.

        Extracts parameters, parses locations, initializes volume converter,
        and builds G-code header.
        """
        # Initialize volume converter with active liquid calibration
        self._init_volume_converter()

        # Build G-code header
        self._build_header()

    def _build_header(self) -> None:
        """Generate G-code header with configuration summary.

        Creates a commented header containing all configuration settings
        for documentation and debugging purposes.

        Note:
            Clears any existing header before rebuilding.
        """
        # Build header from system config
        header_lines = [
            "; AutoPipette Configuration\n",
            f"; System: {self.system_config.system_name}\n",
            f"; Version: {self.system_config.version}\n",
            ";\n",
            f"; Pipette: {self.pipette_model.name}\n",
            f"; Manufacturer: {self.pipette_model.manufacturer}\n",
            f"; Design: {self.pipette_model.design_type}\n",
            f"; Max Volume: {self.syringe.max_volume_ul} μL\n",
            ";\n",
            f"; Active Liquid: {self.active_liquid}\n",
            ";\n",
            "; Gantry Settings:\n",
            f";   Speed XY: {self.gantry.speed_xy} mm/min\n",
            f";   Speed Z: {self.gantry.speed_z} mm/min\n",
            f";   Accel XY: {self.gantry.accel_xy} mm/s²\n",
            f";   Accel Z: {self.gantry.accel_z} mm/s²\n",
            ";\n",
        ]

        # Clear and add header
        self.gcode_buffers.clear_header()
        for line in header_lines:
            self.gcode_buffers.add_header(line)

    def _init_volume_converter(self) -> None:
        """Initialize volume-to-mm converter from active liquid calibration.

        Uses liquid-specific calibration if available, otherwise falls back
        to pipette default calibration.

        Raises:
            RuntimeError: If calibration_volumes or calibration_mm are not provided.

        Note:
            Volume converter is required for all pipetting operations.
        """
        volumes = self.syringe.calibration_volumes
        travel_mm = self.syringe.calibration_mm

        if volumes is None or travel_mm is None:
            raise RuntimeError(
                "No calibration data available for volume converter. "
                f"Check pipette '{self.pipette_model.name}'"
                f" and liquid '{self.active_liquid}' configs."
            )

        self.volume_converter = VolumeConverter(volumes, travel_mm)

        self.logger.debug(
            f"Initialized volume converter for liquid '{self.active_liquid}': "
            f"{len(volumes)} calibration points"
        )

    def init_pipette(self, plunger_axis: str | None = None) -> None:
        """Initialize all pipette systems and perform homing sequence.

        Performs complete initialization including:
        1. Set coordinate system to absolute mode
        2. Configure speed parameters
        3. Home XYZ axes
        4. Home pipette motors (stepper and servo)

        This should be called once after creating an AutoPipette instance
        and before performing any operations.

        Args:
            plunger_axis: Klipper's plunger axis letter, if it has one
                (issue #146). Its ``[homing_override]`` then homes the plates
                and plunger inside bare ``G28``, so the separate
                ``MANUAL_STEPPER`` plunger homing is left out. None keeps
                today's sequence.

        Note:
            Sets the homed flag to True upon successful completion.

        Example:
            >>> pipette = AutoPipette()  # doctest: +SKIP
            >>> pipette.init_pipette()  # doctest: +SKIP
            >>> # Now ready for pipetting operations
        """
        self.set_coor_sys(CoordinateSystem.ABSOLUTE)
        self.init_speed()
        self.home_axis()
        if plunger_axis is None:
            self.home_pipette_motors()
        else:
            self.home_servo()
            self._plunger_homed()
        self.state.homed = True
        self.note_action(
            "Pipette initialized: absolute coordinates, speed configured, "
            "XYZ and pipette motors homed"
        )

    def init_speed(self) -> None:
        """Configure speed and acceleration parameters.

        Sets gantry speed and acceleration from configuration.

        Example:
            >>> pipette.init_speed()  # doctest: +SKIP
        """
        self.set_speed_factor(100)  # Default speed factor
        # speed_max is mm/min like every gantry speed; SET_VELOCITY_LIMIT
        # takes mm/s.
        self.set_max_velocity(round(self.gantry.speed_max / 60, 3))
        self.set_max_accel(self.gantry.accel_max)

    def set_coor_sys(self, mode: str | CoordinateSystem) -> None:
        """Set the coordinate system mode for motion commands.

        Args:
            mode: Either "absolute" or "relative" (case-insensitive).

        Raises:
            ValueError: If an invalid mode is provided.

        Note:
            - Absolute (G90): Coordinates are absolute positions
            - Relative (G91): Coordinates are offsets from current position

        Example:
            >>> pipette.set_coor_sys("absolute")  # doctest: +SKIP
            >>> pipette.move_to(Coordinate(x=10, y=10, z=5))  # doctest: +SKIP
        """
        # Convert enum to string if needed
        mode_str = mode.value if isinstance(mode, CoordinateSystem) else mode.lower()

        if mode_str == CoordinateSystem.ABSOLUTE.value:
            self.logger.debug("Coordinate system: absolute")
            self._coor_sys = CoordinateSystem.ABSOLUTE
            self.gcode_buffers.add(self.gcode_commands.absolute_mode())
        elif mode_str == CoordinateSystem.RELATIVE.value:
            self.logger.debug("Coordinate system: relative")
            self._coor_sys = CoordinateSystem.RELATIVE
            self.gcode_buffers.add(self.gcode_commands.relative_mode())
        else:
            raise ValueError(
                f"Invalid coordinate system mode: '{mode}'. "
                f"Expected 'absolute' or 'relative'."
            )

    def set_speed_factor(self, factor: float) -> None:
        """Set the speed multiplication factor.

        Args:
            factor: Speed multiplier percentage (1-200).

        Note:
            100 = normal speed, 200 = double speed, 50 = half speed.

        Example:
            >>> pipette.set_speed_factor(150)  # doctest: +SKIP
        """
        self.logger.debug("Speed factor: %s%%", factor)
        self.gcode_buffers.add(self.gcode_commands.speed_factor(factor))

    def set_max_velocity(self, velocity: float) -> None:
        """Set the maximum velocity limit.

        Args:
            velocity: Maximum velocity in mm/s.

        Example:
            >>> pipette.set_max_velocity(5000)  # doctest: +SKIP
        """
        self.logger.debug("Max velocity: %s mm/s", velocity)
        self.gcode_buffers.add(
            self.gcode_commands.set_velocity_limit(velocity=velocity)
        )

    def set_max_accel(self, accel: float) -> None:
        """Set the maximum acceleration limit.

        Args:
            accel: Maximum acceleration in mm/s².

        Example:
            >>> pipette.set_max_accel(3000)  # doctest: +SKIP
        """
        self.logger.debug("Max acceleration: %s mm/s²", accel)
        self.gantry_accel = accel
        self.gcode_buffers.add(self.gcode_commands.set_velocity_limit(accel=accel))

    def home_axis(self) -> None:
        """Home all axes (X, Y, and Z).

        Example:
            >>> pipette.home_axis()  # doctest: +SKIP
        """
        self.note_action("Homing all axes (X, Y, Z)")
        self.gcode_buffers.add(self.gcode_commands.home())
        self.z_now = 0.0  # homed Z is fully raised

    def home_x(self) -> None:
        """Home X axis only."""
        self.note_action("Homing X axis")
        self.gcode_buffers.add(self.gcode_commands.home("X"))

    def home_y(self) -> None:
        """Home Y axis only."""
        self.note_action("Homing Y axis")
        self.gcode_buffers.add(self.gcode_commands.home("Y"))

    def home_z(self) -> None:
        """Home Z axis only."""
        self.note_action("Homing Z axis")
        self.gcode_buffers.add(self.gcode_commands.home("Z"))
        self.z_now = 0.0

    def home_pipette_motors(self, plunger_axis: str | None = None) -> None:
        """Home all pipette-specific motors.

        Args:
            plunger_axis: Klipper's plunger axis letter, if it has one: the
                stepper is then homed with ``G28 <letter>`` (issue #146),
                at the same zero. None keeps today's ``MANUAL_STEPPER``
                homing.
        """
        self.note_action("Homing pipette motors (servo + stepper)")
        self.home_servo()
        if plunger_axis is None:
            self.home_pipette_stepper()
        else:
            self.gcode_buffers.add(self.gcode_commands.home(plunger_axis))
            self._plunger_homed()

    def _plunger_homed(self) -> None:
        # `G28 P` (or bare G28) sets the stage-2 frame's zero.
        if self.plunger is not None:
            self.plunger.position_mm = 0.0

    def move_plunger_to(
        self,
        target_mm: float,
        speed: float,
        accel: float,
        z_move: tuple[float, float] | None = None,
    ) -> None:
        """Move the stage-2 plunger to an absolute position (issue #147).

        Emits ``SET_VELOCITY_LIMIT ACCEL=<accel>``, ``G1 P<target>
        F<speed * 60>`` and ``SET_VELOCITY_LIMIT ACCEL=<gantry_accel>``, and
        advances the position model. A target within float noise of a limit
        is clamped to it; anything further out is refused before anything is
        emitted. The target is rounded to 1e-6 mm. Klipper's soft limits
        stay the authority.

        With ``z_move`` the plunger rides a Z move as one ``G1 Z<to>
        P<target>`` (issue #148). Klipper's ``F`` and accel then apply to Z,
        and the plunger moves ``|dP|/|dZ|`` times as fast and as hard, so
        both are scaled to keep the plunger within ``speed``/``accel``, and
        Z within its own ``speed_z``/``gantry_accel``.

        Args:
            target_mm: Absolute target, in mm from the homed zero.
            speed: Plunger speed, in mm/s.
            accel: Plunger acceleration, in mm/s².
            z_move: ``(from, to)`` Z of a move to coordinate with, or None.

        Raises:
            NotHomedError: If the position model is unknown (plunger not
                homed).
            ValueError: If the target leaves Klipper's limits, or is
                positive: aspiration is negative (D26), so a positive target
                would drive the plunger the wrong way past its zero.
        """
        plunger = self.plunger
        assert plunger is not None
        if plunger.position_mm is None:
            raise NotHomedError("plunger move", "Plunger not homed")
        low, high = plunger.position_min, min(plunger.position_max, 0.0)
        if low - _PLUNGER_EPS_MM <= target_mm <= high + _PLUNGER_EPS_MM:
            # Rounded to well under a microstep, so the curve fit's float
            # noise neither reaches the G-code nor builds up in the model.
            target_mm = round(min(max(target_mm, low), high), 6) + 0.0  # no -0.0
        else:
            raise ValueError(
                f"Plunger target {plunger.letter}{target_mm:g} mm is outside "
                f"{low:g}...{high:g} mm; refusing to move the syringe."
            )
        gc = self.gcode_commands
        if target_mm == plunger.position_mm:
            if z_move is not None:
                self._add_z_move(z_move[1], self.gantry.speed_z)
            return
        z = None
        feedrate = speed * 60
        if z_move is not None:
            z_from, z = z_move
            ratio = abs(z - z_from) / abs(target_mm - plunger.position_mm)
            feedrate = round(min(self.gantry.speed_z, feedrate * ratio), 3)
            accel = round(min(self.gantry_accel, accel * ratio), 3)
        self.gcode_buffers.add(gc.set_velocity_limit(accel=accel))
        if z is None:
            self.gcode_buffers.add(
                gc.linear_move(axes={plunger.letter: target_mm}, feedrate=feedrate)
            )
        else:
            self._add_z_move(z, feedrate, {plunger.letter: target_mm})
        self.gcode_buffers.add(gc.set_velocity_limit(accel=self.gantry_accel))
        plunger.position_mm = target_mm

    def home_plates(self, plates: dict[str, str]) -> None:
        """Home plates with ``G28 <letter>...`` (issue #146).

        Klipper's ``[homing_override]`` homes each one, and refuses unless Z
        is homed and the tip raised.

        Args:
            plates: Plate name to axis letter, for the plates to home.
        """
        self.note_action(f"Homing plates: {', '.join(plates)}")
        self.gcode_buffers.add(self.gcode_commands.home(*plates.values()))

    def plate_move(self, plate: str, pos: float, speed: float | None = None) -> None:
        """Move a plate drawer with Klipper's ``PLATE_MOVE`` macro (issue #143).

        The macro carries Klipper's interlock: it refuses unless Z is homed
        and raised and the plate is homed, and checks the range itself.

        Args:
            plate: Plate name (``plate1``...).
            pos: Target position (mm, 0 = in).
            speed: Speed (mm/s), or None for the plate's limit.
        """
        self.note_action(f"Moving {plate} to {pos:g} mm")
        self.gcode_buffers.add(self.gcode_commands.plate_move(plate, pos, speed=speed))

    def plate_shake(self, plate: str, freq: float, radius: float) -> None:
        """Shake a plate drawer for one cycle with ``PLATE_SHAKE`` (issue #379).

        Klipper's macro carries the same interlock as ``PLATE_MOVE`` and
        checks the limits and range itself.

        Args:
            plate: Plate name (``plate1``...).
            freq: Frequency (Hz).
            radius: Amplitude either side of the current position (mm).
        """
        self.gcode_buffers.add(self.gcode_commands.plate_shake(plate, freq, radius))

    def raise_tip(
        self, z: float, before: str = "a plate move", *, jog: bool = False
    ) -> None:
        """Raise the tip to raw ``z`` before a plate or XY move (D49, #297).

        Absolute mode first, so a ``G91`` left by a print Klipper aborted
        part-way can't turn this into a relative move.

        Args:
            z: Target raw Z (mm; Z0 is fully raised): ``z_safe`` or
                ``travel_z``.
            before: What the raise is for, for the log and G-code comment.
            jog: Raise at the gantry's ``jog_speed_z`` (issue #368).
        """
        self.note_action(f"Raising the tip to Z{z:g} before {before}")
        self.set_coor_sys(CoordinateSystem.ABSOLUTE)
        gantry = self.gantry
        self._add_z_move(z, gantry.jog_speed_z if jog else gantry.speed_z)

    def _add_z_move(
        self, z: float, feedrate: float, axes: dict[str, float] | None = None
    ) -> None:
        """Emit ``G1 Z`` (plus any extra ``axes``) and follow ``z_now``.

        Args:
            z: Z target, or offset in relative mode.
            feedrate: Feedrate in mm/min.
            axes: Extra axis letters to move in the same ``G1``.
        """
        self.gcode_buffers.add(
            self.gcode_commands.linear_move(z=z, axes=axes, feedrate=feedrate)
        )
        if self._coor_sys is CoordinateSystem.ABSOLUTE:
            self.z_now = z
        elif self.z_now is not None:
            self.z_now += z

    def plates_out(self) -> None:
        """Move every plate drawer out with Klipper's ``PLATES_OUT`` (issue #143)."""
        self.note_action("Moving every plate out")
        self.gcode_buffers.add(self.gcode_commands.plates_out())

    def home_servo(self) -> None:
        """Retract the tip ejection servo to home position."""
        self.note_action("Homing servo (retract to home position)")
        self.set_servo_angle(self.pipette_model.servo.angle_retract)
        self.gcode_wait(self.pipette_model.servo.wait_ms)

    def home_pipette_stepper(
        self,
        stepper: str | None = None,
        speed: float | None = None,
        accel: float | None = None,
    ) -> None:
        """Home the pipette plunger stepper motor.

        Args:
            stepper: Name of stepper, or None to use configured stepper.
            speed: Homing speed in mm/s, or None for default.
            accel: Homing acceleration in mm/s², or None for default.
        """
        if stepper is None:
            stepper = self.syringe.stepper_name
        if speed is None:
            speed = self.syringe.speed_home or self.syringe.speed_dispense
        if accel is None:
            accel = self.syringe.accel_home

        if self.plunger is not None:
            # Stage 2: the frame is already absolute, so "re-zero" is a move
            # back to the homed zero; Klipper refuses MANUAL_STEPPER here.
            self.move_plunger_to(0.0, speed, accel)
            return

        # Deliberate 2x overshoot: a `home` move stops at the endstop trigger
        distance = 2 * self.syringe.max_travel_mm
        distance *= FluidDisplacement.dispense
        distance *= self.syringe.motor_orientation
        opposite_distance = distance * -1

        self.logger.debug(
            "MANUAL_STEPPER %s homing: distance=%s speed=%s accel=%s",
            stepper,
            distance,
            speed,
            accel,
        )
        gc = self.gcode_commands
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                set_position=0,
                move=distance,
                speed=speed,
                accel=accel,
                stop_on_endstop="home",
            )
        )
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                move=opposite_distance,
                speed=speed,
                accel=accel,
                stop_on_endstop="inverted_home",
            )
        )
        self.gcode_buffers.add(gc.manual_stepper(stepper, set_position=0))

        # Pull back, re-approach slowly and zero where the switch releases on
        # the slow pass, like every other homing move (X/Y/Z, plates).
        toward = FluidDisplacement.dispense * self.syringe.motor_orientation
        backoff = self.syringe.home_backoff_mm * toward
        slow = self.syringe.speed_home_slow
        self.gcode_buffers.add(
            gc.manual_stepper(stepper, move=-backoff, speed=speed, accel=accel)
        )
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                move=backoff,
                speed=slow,
                accel=accel,
                stop_on_endstop="home",
            )
        )
        self.gcode_buffers.add(gc.manual_stepper(stepper, set_position=0))
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                move=-2 * backoff,
                speed=slow,
                accel=accel,
                stop_on_endstop="inverted_home",
            )
        )
        self.gcode_buffers.add(gc.manual_stepper(stepper, set_position=0))

    def _dip_depth(self, depth: float) -> float:
        """Shift a plate or waste dip depth by the active pipette's Z offset.

        Not clamped: a plate dip shifted above Z0 is refused by
        ``move_to_z``'s travel check rather than leaving the tip short of the
        liquid. Waste dips go through `_waste_dip_depth`, which caps at Z0.

        Args:
            depth: Dip depth from the location, in mm.

        Returns:
            The depth this pipette's nozzle dips to, in mm.
        """
        return depth + self.pipette_model.deck_offset.z

    def _waste_dip_depth(self, waste: WasteContainer) -> float:
        """Return the active pipette's waste dip depth, capped at Z0.

        Unlike a plate dip, a waste dip shifted above Z0 (a long nozzle over
        a shallow ``dip_top``) stays at Z0 rather than being refused: a tip
        dropped or emptied from the top still lands in the waste (owner
        decision, 2026-11-26; Tyson's P1000 needs it).

        Args:
            waste: The waste container being dipped into.

        Returns:
            The waste dip depth, in mm, never above Z0.
        """
        return max(0.0, self._dip_depth(waste.get_dip_distance(vol=None)))

    def _offset(self, coor: Coordinate) -> Coordinate:
        """Shift a deck target by the active pipette's `deck_offset`.

        Args:
            coor: Target in the head's reference frame.

        Returns:
            The same target for the active pipette's nozzle.
        """
        off = self.pipette_model.deck_offset
        return coor.generate_offset(dx=off.x, dy=off.y)

    def resolve_location(self, name: str) -> str:
        """The location the active pipette uses for ``name``.

        With ``PipetteModel.location_suffix`` set, ``name`` + the suffix when
        that location exists (``plate2`` -> ``plate2_p1000``), else ``name``.
        The twin carries its own coordinates and drawer stop.

        Args:
            name: Location name as a protocol wrote it.

        Returns:
            The name to look up.
        """
        suffix = self.pipette_model.location_suffix
        if not suffix or name.endswith(suffix):
            return name
        twin = name + suffix
        return twin if self.location_manager.has_location(twin) else name

    def ensure_drawer_at_stop(self, name: str) -> None:
        """Move ``name``'s drawer to its linked stop if it isn't there.

        Raises the tip to ``z_safe`` first (unless `plate_raise` is off,
        issue #388), then emits ``PLATE_MOVE`` and updates the compile-time
        drawer model. A location with no link, or a drawer already at its
        stop, emits nothing.

        Args:
            name: Location name.

        Raises:
            DrawerNotAtStopError: If the drawer is undefined, misconfigured,
                has no such stop, or is at an unknown position (e.g. not
                homed), since no move can be planned from there.
        """  # ruff: ignore[extraneous-docstring-exception]
        needed = self.location_manager.drawer_move_needed(name)
        if needed is None:
            return
        drawer, stop, required, _actual = needed
        # `finding` makes validate_protocol report this as an "info" finding.
        self.logger.info(
            f"Moving drawer {drawer} to stop '{stop}' ({required:g} mm) for '{name}'.",
            extra={"finding": "info"},
        )
        if self.plate_raise:
            axes = self.location_manager.axis_config
            self.raise_tip((axes.z_safe if axes is not None else None) or 0.0)
        self.plate_move(drawer, required)
        self.location_manager.set_drawer_position(drawer, required)

    def get_deck_coordinate(
        self, name: str, row: int | None = None, col: int | None = None
    ) -> Coordinate:
        """Resolve a location for the active pipette's nozzle.

        Tipboxes aren't shifted: each pipette locates its own box in its own
        frame.

        Args:
            name: Location name.
            row: Well row, for a plate.
            col: Well column, for a plate.

        Returns:
            The location's coordinate, shifted by the pipette's `deck_offset`.
        """
        coor = self.location_manager.get_coordinate(name, row, col)
        if isinstance(self.location_manager.locations.get(name), TipBox):
            return coor
        return self._offset(coor)

    def _check_limits(self, **targets: float | None) -> None:
        """Refuse an absolute target outside the gantry's travel limits.

        Relative offsets aren't checked: they carry no position on their own.

        Args:
            **targets: Axis (``x``/``y``/``z``) -> the target about to be
                emitted; None means the axis doesn't move.

        Raises:
            ValueError: If an absolute target is outside the limits.
        """
        if self._coor_sys is not CoordinateSystem.ABSOLUTE:
            return
        for axis, value in targets.items():
            if value is None:
                continue
            lo, hi = self.gantry.limits(axis)
            if axis == "z" and not self.z_max_check:
                hi = None
            if value < lo or (hi is not None and value > hi):
                bound = f"[{lo}, {'inf' if hi is None else hi}]"
                raise ValueError(
                    f"{axis.upper()}={value} is outside the gantry's limits {bound}"
                )

    def move_to(self, coordinate: Coordinate, *, jog: bool = False) -> None:
        """Move the pipette to the specified coordinate.

        Args:
            coordinate: Target position in 3D space.
            jog: Use the gantry's jog speeds instead of its protocol speeds.

        Raises:
            ValueError: If an absolute target is outside the gantry's limits.
        """  # ruff: ignore[extraneous-docstring-exception]
        self.move_axes(x=coordinate.x, y=coordinate.y, z=coordinate.z, jog=jog)

    def move_axes(
        self,
        *,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        jog: bool = False,
    ) -> None:
        """Move the given axes: XY in one ``G1``, then Z in another.

        An axis left None stays where it is and is left out of the G-code.

        Args:
            x: X target in mm, or None.
            y: Y target in mm, or None.
            z: Z target in mm, or None.
            jog: Use the gantry's jog speeds instead of its protocol speeds.

        Raises:
            ValueError: If an absolute target is outside the gantry's limits.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._check_limits(x=x, y=y, z=z)
        gantry = self.gantry
        speed_xy = gantry.jog_speed_xy if jog else gantry.speed_xy
        speed_z = gantry.jog_speed_z if jog else gantry.speed_z
        self.logger.debug(
            "G-code move: X=%s Y=%s Z=%s (speed_xy=%s speed_z=%s)",
            x,
            y,
            z,
            speed_xy,
            speed_z,
        )
        if x is not None or y is not None:
            self.gcode_buffers.add(
                self.gcode_commands.linear_move(x=x, y=y, feedrate=speed_xy)
            )
        if z is not None:
            self._add_z_move(z, speed_z)

    def move_to_z(self, coordinate: Coordinate) -> None:
        """Move only in Z direction.

        Args:
            coordinate: Target position; only its Z is used.

        Raises:
            ValueError: If an absolute Z target is outside the gantry's limits.
        """  # ruff: ignore[extraneous-docstring-exception]
        self._check_limits(z=coordinate.z)
        speed = self.gantry.speed_z
        self.logger.debug("G-code move: Z=%s (speed=%s)", coordinate.z, speed)
        self._add_z_move(coordinate.z, speed)

    def set_servo_angle(self, angle: float) -> None:
        """Set the tip ejection servo to a specific angle.

        Args:
            angle: Target angle in degrees.
        """
        servo = self.pipette_model.servo.name
        self.logger.debug("SET_SERVO %s: angle=%s", servo, angle)
        self.gcode_buffers.add(self.gcode_commands.set_servo(servo, angle))

    def set_output(self, name: str, value: float, *, fan: bool = False) -> None:
        """Drive a Klipper output pin or generic fan (``trigger``, issue #348).

        Emits ``M400`` first: ``SET_PIN``/``SET_FAN_SPEED`` aren't motion
        commands, so without draining the motion queue the output could
        change while an already-queued move is still physically running.

        Args:
            name: The ``[output_pin <name>]`` or ``[fan_generic <name>]``.
            value: 0 or 1 for a pin; 0 to 1 for a fan.
            fan: True for a ``fan_generic`` (``SET_FAN_SPEED``).
        """
        self.logger.debug("Output %s: %s", name, value)
        self.gcode_buffers.add(self.gcode_commands.wait_for_moves())
        self.gcode_buffers.add(
            self.gcode_commands.set_fan_speed(name, value)
            if fan
            else self.gcode_commands.set_pin(name, value)
        )

    def move_pipette_stepper(
        self,
        distance: float,
        stepper: str | None = None,
        speed: float | None = None,
        accel: float | None = None,
        z_move: tuple[float, float] | None = None,
    ) -> None:
        """Move the plunger stepper motor a specific distance.

        At stage 2 (``plunger`` set, issue #147) this is an absolute
        ``G1 P`` to the modelled position plus ``distance``.

        Args:
            distance: Distance to move in millimetres.
            stepper: Name of stepper, or None for configured stepper.
            speed: Movement speed in mm/s, or None for default.
            accel: Movement acceleration in mm/s², or None for default.
            z_move: Stage 2 only: ``(from, to)`` Z of a move the plunger
                rides (``move_plunger_to``), or None.

        Raises:
            NotHomedError: At stage 2 (``plunger`` set), if the plunger's
                position is unknown. ``move_plunger_to`` adds its own refusals.
        """
        if stepper is None:
            stepper = self.syringe.stepper_name
        if speed is None:
            speed = self.syringe.speed_dispense
        if accel is None:
            accel = self.syringe.accel_move

        if self.plunger is not None:
            if self.plunger.position_mm is None:
                raise NotHomedError("plunger move", "Plunger not homed")
            self.move_plunger_to(
                self.plunger.position_mm + distance, speed, accel, z_move
            )
            return
        assert z_move is None, "coordinated moves need the stage-2 plunger"

        self.logger.debug(
            "MANUAL_STEPPER %s move: distance=%s speed=%s accel=%s",
            stepper,
            distance,
            speed,
            accel,
        )
        gc = self.gcode_commands
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                set_position=0,
                move=distance,
                speed=speed,
                accel=accel,
                stop_on_endstop="try_home",
            )
        )
        self.gcode_buffers.add(gc.manual_stepper(stepper, set_position=0))

    def gcode_wait(self, milliseconds: float) -> None:
        """Insert a dwell/pause command in the G-code.

        Args:
            milliseconds: Duration to wait in milliseconds.
        """
        self.logger.debug("Dwell: %s ms", milliseconds)
        self.gcode_buffers.add(self.gcode_commands.dwell(milliseconds))

    def pause(self, reason: str) -> None:
        """Stop the machine here until the operator resumes.

        A protocol compiles to one G-code file before anything moves, so a
        pause has to be in the G-code: Klipper's ``PAUSE``, once the queued
        moves finish, with the reason on the display.

        Args:
            reason: What the operator should do, shown with ``M117``.
        """
        self.note_action(f"Pausing: {reason}")
        self.gcode_buffers.add(self.gcode_commands.wait_for_moves())
        self.gcode_buffers.add(self.gcode_commands.display_message(reason))
        self.gcode_buffers.add(self.gcode_commands.pause())

    def gcode_print(self, msg: str) -> None:
        """Send a message to be displayed on the controller screen.

        Args:
            msg: Message string to display.
        """
        self.note_action(f"Displaying message: {msg}")
        self.gcode_buffers.add(self.gcode_commands.display_message(msg))

    def get_gcode(self) -> list[GCode]:
        """Retrieve buffered G-code commands and clear the buffer.

        Returns:
            List of G-code command strings.
        """
        return self.gcode_buffers.get_commands()

    def get_header(self) -> list[str]:
        """Retrieve the configuration header.

        Returns:
            List of commented G-code lines describing the configuration,
            plus a ``; SAFETY OFF: <what it is> (<name>)`` line per safety
            turned off (issue #309).
        """
        off = [
            f"; SAFETY OFF: {label}\n"
            for label, on in (
                ("Descent interlock I2 (descent_check)", self.descent_check),
                (
                    "Drawer-stop check (drawer_check)",
                    self.location_manager.drawer_check,
                ),
                ("Tip raise before plate moves (plate_raise)", self.plate_raise),
                ("Z travel limit (z_max)", self.z_max_check),
                ("XY travel height (xy_travel_height)", self.xy_travel_height),
            )
            if not on
        ]
        return self.gcode_buffers.get_header() + off

    def next_tip(self, tipbox_name: str | None = None) -> None:
        """Pick up the next available tip from the configured tipboxes.

        Boxes are drawn from in the order they appear in the locations config,
        each in its own traversal order, and a consumed position is never
        offered again -- unless `tipbox_name` requests a specific box.

        Args:
            tipbox_name: If given, draw only from this box; else from the
                active pipette's `tipbox` (one box, or boxes drained in
                order), if set; else in registration order.

        Raises:
            NoTipboxError: If no tipbox has been configured.
            NotALocationError: If `tipbox_name` is given but no box is
                configured under that name.
            DrawerNotAtStopError: If the supplying box is linked to a drawer
                stop and the drawer isn't there; no slot is consumed.
            OutOfTipsError: If every tried tipbox is exhausted. Reload the
                boxes and run ``reset_tips`` rather than reusing a tip.
            TipAlreadyOnError: If a tip is already attached.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.state.tip_state == TipState.ATTACHED:
            raise TipAlreadyOnError()
        # Checked on the box that will supply the tip, before a slot is taken.
        # An explicit box wins, then the active pipette's own box.
        boxes = tipbox_name or self.pipette_model.tipbox
        manager = self.location_manager.tipbox_manager
        peeked = manager.peek_tip(boxes)
        if peeked is None and self.pause_when_out_of_tips:
            # During a run: stop the machine for a reload instead of failing
            # the protocol, and model the reloaded boxes as full.
            names = manager.selection(boxes)
            self.logger.warning(
                "Out of tips in %s; the run pauses here for a reload",
                ", ".join(names),
            )
            self.pause(
                f"Out of tips: load a full box in {', '.join(names)}, then Resume"
            )
            for name in names:
                manager.reset_tips(name)
            peeked = manager.peek_tip(boxes)
        if peeked is not None:
            self.ensure_drawer_at_stop(peeked[0])

        # The supplying box comes back with the coordinate: boxes may sit at
        # different heights, so the dip distance must come from *that* box.
        name, box, loc_tip, index = manager.next_tip(name=boxes)
        self.note_action(
            f"Picking up tip from '{name}' at (X:{loc_tip.x:.2f}, Y:{loc_tip.y:.2f})"
        )
        self.move_to(loc_tip)
        depth = box.get_dip_distance(vol=None)
        model = self.pipette_model
        # A shallow box can't be approached from further up than Z's travel.
        self.dip_z_down(loc_tip, max(self.gantry.z_min, depth - model.tip_press_mm))
        self._check_limits(z=depth)
        self._add_z_move(depth, model.tip_press_feedrate)
        self.gcode_wait(model.tip_press_wait_ms)
        self.dip_z_return(loc_tip)
        self.state.tip_state = TipState.ATTACHED
        self.state.tip_origin = (name, index)
        self.tips_taken[name] += 1  # only a pickup that got this far

    def eject_tip(self) -> None:
        """Eject the current pipette tip."""
        self.note_action("Ejecting tip")
        angle_retract = self.pipette_model.servo.angle_retract
        angle_eject = self.pipette_model.servo.angle_eject
        wait_eject = self.pipette_model.servo.wait_ms

        self.set_servo_angle(angle_retract)
        self.set_servo_angle(angle_eject)
        self.gcode_wait(wait_eject)
        self.set_servo_angle(angle_retract)
        self.gcode_wait(wait_eject)

        self.state.tip_state = TipState.DETACHED
        self.state.tip_origin = None

    def dispose_tip(self) -> None:
        """Eject the current tip into the waste container.

        With no waste container configured, the tip goes back to the tipbox
        slot it came from instead (see `return_tip`), with a WARNING --
        never ejected wherever the head happens to be, which after a
        transfer is over a sample well.

        Raises:
            NoWasteContainerError: If no waste container is configured and
                the tip's origin is unknown, so there is nowhere safe to put
                it.
        """
        if self.location_manager.waste_container is None:
            if self.state.tip_origin is None:
                raise NoWasteContainerError()
            name, index = self.state.tip_origin
            self.logger.warning(
                "No waste container configured; returning the tip to its "
                "origin slot in '%s' (position %d) instead",
                name,
                index,
            )
            self.return_tip()
            return

        self._ensure_drawer_of(self.location_manager.waste_container)
        self.note_action("Disposing tip to waste container")
        waste = self.location_manager.waste_container
        curr_coor = self._offset(waste.next())
        self.move_to(curr_coor)
        self.dip_z_down(curr_coor, self._waste_dip_depth(waste))
        self.eject_tip()
        self.dip_z_return(curr_coor)
        if self.gantry.park_after_dispose is not None:
            self.move_to(self.gantry.park_after_dispose)
        if self.gantry.home_z_after_dispose:
            self.home_z()

    def _ensure_transfer_tip(self, tipbox_name: str | None) -> None:
        """Make sure a fresh tip is on before a transfer.

        An unknown tip state (no saved state after a restart, say) can't be
        trusted either way: carrying on as if a tip were on would aspirate
        through a bare nozzle. The possible tip goes to waste first, then a
        fresh one is picked up. Neither step is physically verified.

        Args:
            tipbox_name: Tipbox to draw from, or None for the next available.

        Raises:
            ValueError: If the tip state is unknown and it may hold liquid.
        """
        if self.state.tip_state == TipState.UNKNOWN:
            if self.state.has_liquid:
                raise ValueError(
                    "Tip state is unknown and liquid may be present; reconcile "
                    "the pipette state before transferring."
                )
            self.logger.warning(
                "Tip state is unknown; ejecting into waste before picking up a "
                "tip. Neither is physically verified."
            )
            self.dispose_tip()
        if self.state.tip_state == TipState.DETACHED:
            self.next_tip(tipbox_name=tipbox_name)

    def return_tip(self) -> None:
        """Put the current tip back in the tipbox slot it was picked up from.

        The slot becomes `TipSlotState.USED`: never handed out again by
        `next_tip`, since nothing can verify a used tip is clean.

        Raises:
            NoTipOriginError: If the tip's origin was never recorded.
            NotALocationError: If its tipbox has since been unloaded.
        """  # ruff: ignore[extraneous-docstring-exception]
        if self.state.tip_origin is None:
            raise NoTipOriginError()
        name, index = self.state.tip_origin
        self.ensure_drawer_at_stop(name)
        box = self.location_manager.tipbox_manager.return_tip(name, index)
        coor = box.wells[index].coor

        self.note_action(
            f"Returning tip to '{name}' at (X:{coor.x:.2f}, Y:{coor.y:.2f})"
        )
        self.move_to(coor)
        # ponytail: returns at the pickup dip depth; add a separate return
        # depth to the tipbox config if tips seat too hard on real hardware.
        self.dip_z_down(coor, box.get_dip_distance(vol=None))
        self.eject_tip()
        self.dip_z_return(coor)

    def finish_tip(self, tip_end: TipEnd) -> None:
        """Send the current tip where `tip_end` says once a transfer is done.

        Args:
            tip_end: ``"keep"`` leaves it on, ``"waste"`` disposes of it
                (falling back to its origin slot with no waste container --
                see `dispose_tip`), ``"return"`` puts it back in its origin
                slot.

        Raises:
            NoWasteContainerError: See `dispose_tip`.
            NoTipOriginError: See `return_tip`.
        """  # ruff: ignore[extraneous-docstring-exception]
        if tip_end == "waste":
            self.dispose_tip()
        elif tip_end == "return":
            self.return_tip()

    def resolve_tip_end(self, tip_end: TipEnd | None, keep_tip: bool) -> TipEnd:
        """Reconcile ``--tip_end`` with the deprecated ``--keep_tip`` alias.

        Args:
            tip_end: The explicit disposition, or None if not given.
            keep_tip: The legacy flag. Kept permanently because committed
                protocol files use it; each use logs a deprecation WARNING
                (which ``validate_protocol`` reports as a finding).

        Returns:
            The disposition to apply: `tip_end` if given, else ``"keep"``
            for `keep_tip`, else ``"waste"``.

        Raises:
            ValueError: If both are given and disagree.
        """
        if not keep_tip:
            return tip_end or "waste"
        self.logger.warning("--keep_tip is deprecated; use --tip_end keep instead")
        if tip_end not in {None, "keep"}:
            raise ValueError(f"--keep_tip conflicts with --tip_end {tip_end}")
        return "keep"

    def dip_z_down(self, curr_coor: Coordinate, distance: float) -> None:
        """Lower the pipette tip down by a specified distance.

        Args:
            curr_coor: Current XY position.
            distance: Distance to move down in Z axis.
        """
        self.logger.debug("Dipping down to Z=%s", distance)
        coor_dip = Coordinate(x=curr_coor.x, y=curr_coor.y, z=distance)
        self.move_to_z(coor_dip)
        self.gcode_wait(self.gantry.wait_dip_ms)

    def dip_z_return(self, curr_coor: Coordinate) -> None:
        """Return the pipette to the original Z height.

        Args:
            curr_coor: Original coordinate to return to.
        """
        self.logger.debug("Returning to Z=%s", curr_coor.z)
        self.move_to_z(curr_coor)
        self.gcode_wait(self.gantry.wait_dip_ms)

    def operate_syringe(
        self,
        direction: FluidDisplacement,
        vol_ul: float,
        stepper: str | None = None,
        speed: float | None = None,
        accel: float | None = None,
        z_move: tuple[float, float] | None = None,
    ) -> None:
        """Move syringe to aspirate or dispense a volume.

        The signed travel (direction x ``motor_orientation``, so aspiration
        is negative) is a relative ``MANUAL_STEPPER`` move at stage 1, and
        at stage 2 the absolute target ``G1 P<position + travel>``
        (``move_pipette_stepper``, issue #147), refused before emission if
        it would leave Klipper's limits.

        Args:
            direction: Direction to move the syringe plunger.
            vol_ul: Volume to aspirate or dispense in microliters.
            stepper: Name of stepper, or None for configured stepper.
            speed: Plunger movement speed in mm/s, or None for default.
            accel: Plunger movement acceleration, or None for default.
            z_move: Stage 2 only: ``(from, to)`` Z of a move the plunger
                rides, as one ``G1 Z P`` (issue #148), or None.

        Raises:
            ValueError: If the calibration maps ``vol_ul`` to negative plunger
                travel, which would emit a MOVE in the opposite direction.
        """
        travel_mm = self.volume_converter.vol_to_mm(vol_ul)
        if travel_mm < 0:
            raise ValueError(
                f"{vol_ul} μL maps to negative plunger travel ({travel_mm} mm) "
                "on the active calibration curve; refusing to move the "
                "syringe the wrong way."
            )
        if stepper is None:
            stepper = self.syringe.stepper_name
        if speed is None:
            if direction == FluidDisplacement.aspiration:
                speed = self.syringe.speed_aspirate
            else:
                speed = self.syringe.speed_dispense
        if accel is None:
            accel = self.syringe.accel_move

        # What calibration pairs a weighed volume with (issue #26).
        self.last_syringe_travel_mm = travel_mm
        travel_mm *= direction
        travel_mm *= self.syringe.motor_orientation
        self.logger.debug(
            "Syringe %s: %s μL (%s mm plunger travel)",
            "aspiration" if direction == FluidDisplacement.aspiration else "dispense",
            vol_ul,
            travel_mm,
        )
        self.move_pipette_stepper(travel_mm, stepper, speed, accel, z_move)

    def clear_syringe(
        self,
        stepper: str | None = None,
        speed: float | None = None,
        accel: float | None = None,
    ) -> None:
        """Move the pipette syringe to the endstop.

        Args:
            stepper: Name of stepper, or None for configured stepper.
            speed: Speed in mm/s, or None for the homing speed (the
                dispense speed when that is unset; at stage 2, always the
                dispense speed).
            accel: Homing acceleration, or None for default.
        """
        if stepper is None:
            stepper = self.syringe.stepper_name
        if accel is None:
            accel = self.syringe.accel_home

        if self.plunger is not None:
            # Stage 2: the soft limit replaces the endstop overshoot.
            self.move_plunger_to(
                0.0, speed if speed is not None else self.syringe.speed_dispense, accel
            )
            return
        if speed is None:
            # An endstop move, like homing (issue #178).
            speed = self.syringe.speed_home or self.syringe.speed_dispense

        distance = 2 * self.syringe.max_travel_mm
        distance *= FluidDisplacement.dispense
        distance *= self.syringe.motor_orientation

        self.logger.debug(
            "MANUAL_STEPPER %s clear: distance=%s speed=%s accel=%s",
            stepper,
            distance,
            speed,
            accel,
        )
        gc = self.gcode_commands
        self.gcode_buffers.add(
            gc.manual_stepper(
                stepper,
                set_position=0,
                move=distance,
                speed=speed,
                accel=accel,
                stop_on_endstop="home",
            )
        )
        self.gcode_buffers.add(gc.manual_stepper(stepper, set_position=0))

    def wiggle(self, curr_coor: Coordinate, dip_distance: float) -> None:
        """Shake the pipette tip to dislodge residual liquid droplets.

        Args:
            curr_coor: Current coordinate position.
            dip_distance: Z-axis position where shaking occurs.
        """
        self.logger.debug(
            "Wiggling at Z=%s to dislodge residual droplets", dip_distance
        )
        base_coor = Coordinate(x=curr_coor.x, y=curr_coor.y, z=dip_distance)
        shake_offset = PhysicalConstants.WIGGLE_OFFSET_MM

        movement_pattern = [
            (shake_offset, 0),
            (-shake_offset, 0),
            (-shake_offset, 0),
            (shake_offset, 0),
            (0, shake_offset),
            (0, -shake_offset),
            (0, -shake_offset),
            (0, shake_offset),
        ]

        for dx, dy in movement_pattern:
            target = base_coor.generate_offset(dx, dy, 0)
            self.move_to(target)

    def resolve_technique(
        self,
        pre_air_gap_ul: float | None = None,
        post_air_gap_ul: float | None = None,
        prewet_cycles: int | None = None,
        prewet_vol_ul: float | None = None,
    ) -> tuple[float, float, int, float | None]:
        """Fill unset technique parameters in from the active liquid profile.

        Resolution order is **explicit argument > active liquid profile >
        pipette default**, with the last two already merged onto
        ``self.syringe`` by ``_update_syringe_params``. ``None`` means
        "unset"; an explicit ``0`` is a real value and overrides a non-zero
        profile default, which is why these are ``| None`` rather than
        zero-defaulted floats.

        Args:
            pre_air_gap_ul: Air before the liquid in μL, or None.
            post_air_gap_ul: Air after the liquid in μL, or None.
            prewet_cycles: Number of prewet cycles, or None.
            prewet_vol_ul: Volume per prewet cycle in μL, or None.

        Returns:
            The resolved ``(pre_air_gap_ul, post_air_gap_ul, prewet_cycles,
            prewet_vol_ul)``. A prewet volume nobody set stays None, meaning
            the aspirate volume.

        Example:
            >>> pipette.switch_liquid("methanol")  # doctest: +SKIP
            >>> pipette.resolve_technique()[0]  # doctest: +SKIP
            5.0
            >>> pipette.resolve_technique(pre_air_gap_ul=0.0)[0]  # doctest: +SKIP
            0.0
        """
        return (
            self.syringe.pre_air_gap_ul if pre_air_gap_ul is None else pre_air_gap_ul,
            self.syringe.post_air_gap_ul
            if post_air_gap_ul is None
            else post_air_gap_ul,
            self.syringe.prewet_cycles if prewet_cycles is None else prewet_cycles,
            self.syringe.prewet_vol_ul if prewet_vol_ul is None else prewet_vol_ul,
        )

    def _technique_sources(
        self,
        pre_air_gap_ul: float | None,
        post_air_gap_ul: float | None,
        prewet_cycles: int | None,
        prewet_vol_ul: float | None,
    ) -> tuple[str, str, str, str]:
        """Tag each technique argument with where its resolved value came from.

        Mirrors ``resolve_technique``'s own explicit-argument > liquid-profile
        > pipette-default precedence, but reports *which* tier won instead of
        the value. Must be called with the same pre-resolution arguments
        (before ``resolve_technique`` overwrites them with resolved values),
        since a caller that reassigns its locals in place loses the
        "was this explicit" information otherwise.

        Args:
            pre_air_gap_ul: Requested pre-aspirate air gap, or None.
            post_air_gap_ul: Requested post-aspirate air gap, or None.
            prewet_cycles: Requested prewet cycle count, or None.
            prewet_vol_ul: Requested prewet volume, or None.

        Returns:
            Source tags for ``(pre_air_gap_ul, post_air_gap_ul,
            prewet_cycles, prewet_vol_ul)`` -- each either
            ``"explicit flag"`` or the matching entry from
            ``self._technique_provenance``.
        """
        provenance = self._technique_provenance
        return (
            "explicit flag"
            if pre_air_gap_ul is not None
            else provenance["pre_air_gap_ul"],
            "explicit flag"
            if post_air_gap_ul is not None
            else provenance["post_air_gap_ul"],
            "explicit flag"
            if prewet_cycles is not None
            else provenance["prewet_cycles"],
            "explicit flag"
            if prewet_vol_ul is not None
            else provenance["prewet_vol_ul"],
        )

    def usable_capacity_ul(self) -> float:
        """Return the volume the syringe may hold, less its safety margin.

        Returns:
            ``max_volume_ul - capacity_margin_ul`` in microliters, floored at
            zero.
        """
        return max(0.0, self.syringe.max_volume_ul - self.syringe.capacity_margin_ul)

    def fit_air_volumes(
        self, volume: float, pre_air_gap_ul: float, post_air_gap_ul: float
    ) -> tuple[float, float]:
        """Shrink air gaps so liquid plus air fits inside the syringe.

        The post-aspirate gap is fitted first: it is the anti-drip cushion
        that sits at the tip orifice, so it is the one worth preserving when
        headroom is tight. Whatever headroom survives goes to the
        pre-aspirate gap.

        Reducing a gap is logged at WARNING naming requested versus applied,
        rather than being applied silently -- a quietly shortened air cushion
        changes transfer technique without the operator knowing.

        Args:
            volume: The liquid volume to be aspirated, in microliters.
            pre_air_gap_ul: Requested air volume before the liquid, in μL.
            post_air_gap_ul: Requested air volume after the liquid, in μL.

        Returns:
            The ``(pre_air_gap_ul, post_air_gap_ul)`` volumes that
            actually fit, in microliters.

        Raises:
            VolumeCapacityError: If the liquid alone exceeds usable capacity.
                Shrinking air cannot rescue this case, and silently
                aspirating less liquid would deliver the wrong amount.

        Example:
            >>> # 100 μL syringe, 2 μL margin, 90 μL of liquid requested
            >>> pipette.fit_air_volumes(90.0, 30.0, 2.0)  # doctest: +SKIP
            (6.0, 2.0)
        """
        usable = self.usable_capacity_ul()
        headroom = usable - volume

        if headroom < -PhysicalConstants.VOLUME_TOLERANCE_UL:
            raise VolumeCapacityError(volume, usable)

        headroom = max(0.0, headroom)

        fitted_post = min(post_air_gap_ul, headroom)
        fitted_pre = min(pre_air_gap_ul, headroom - fitted_post)

        if post_air_gap_ul - fitted_post > PhysicalConstants.VOLUME_TOLERANCE_UL:
            self.logger.warning(
                f"post_air_gap reduced from {post_air_gap_ul} μL to "
                f"{fitted_post} μL: {volume} μL of liquid leaves only "
                f"{headroom} μL of headroom in a {usable} μL usable syringe."
            )
        if pre_air_gap_ul - fitted_pre > PhysicalConstants.VOLUME_TOLERANCE_UL:
            self.logger.warning(
                f"pre_air_gap reduced from {pre_air_gap_ul} μL to "
                f"{fitted_pre} μL: {volume} μL of liquid leaves only "
                f"{headroom} μL of headroom in a {usable} μL usable syringe."
            )

        return fitted_pre, fitted_post

    def aspirate_volume(
        self,
        volume: float,
        source: str,
        src_row: int | None = None,
        src_col: int | None = None,
        pre_air_gap_ul: float | None = None,
        post_air_gap_ul: float | None = None,
        prewet_cycles: int | None = None,
        prewet_vol_ul: float | None = None,
        air_gap_rise_mm: float | None = None,
    ) -> None:
        """Aspirate liquid from a source location into the pipette tip.

        With the stage-2 plunger and a positive ``air_gap_rise_mm`` (issue
        #148), the pre-aspirate air gap is drawn while Z descends from that
        far above the well's clearance height (its location Z) to it, and
        the post-aspirate gap while Z rises back up, each as one ``G1 Z P``.
        Both segments stay at or above the clearance height, so air is never
        drawn with the tip in the liquid. Otherwise the gaps are drawn
        stationary at the clearance height, as before.

        Args:
            volume: Volume to aspirate in microliters.
            source: Name of source location or plate.
            src_row: Row index for plate wells, or None for next well.
            src_col: Column index for plate wells, or None for next well.
            pre_air_gap_ul: Air before the liquid in μL, or None to take
                the active liquid profile's value.
            post_air_gap_ul: Air after the liquid in μL, or None to take
                the active liquid profile's value.
            prewet_cycles: Number of prewet cycles, or None for the profile's value.
            prewet_vol_ul: Volume per prewet cycle in μL, or None for the
                profile's value.
            air_gap_rise_mm: Z travel in mm over which the air gaps are
                drawn at stage 2, or None for the profile's value.

        Raises:
            ValueError: If source is not a plate with dipping strategy, or
                ``air_gap_rise_mm`` is negative.
            VolumeCapacityError: If ``volume`` alone exceeds usable syringe
                capacity.
            NotALocationError: If ``source`` is not a defined location.
        """  # ruff: ignore[extraneous-docstring-exception]
        rise = (
            self.syringe.air_gap_rise_mm if air_gap_rise_mm is None else air_gap_rise_mm
        )
        if rise < 0:
            raise ValueError(f"air_gap_rise must be >= 0 mm, got {rise:g}")
        source = self.resolve_location(source)
        self.ensure_drawer_at_stop(source)
        coor_source = self.get_deck_coordinate(source, src_row, src_col)
        loc_source = self.location_manager.locations[source]

        if isinstance(loc_source, Coordinate):
            raise ValueError(
                f"Source '{source}' is a coordinate, not a plate. "
                f"Aspiration requires a plate with dipping strategy."
            )

        sources = self._technique_sources(
            pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul
        )
        pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul = (
            self.resolve_technique(
                pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul
            )
        )
        pre_air_gap_ul, post_air_gap_ul = self.fit_air_volumes(
            volume, pre_air_gap_ul, post_air_gap_ul
        )
        if prewet_vol_ul is None:
            prewet_vol_ul = volume
            sources = (*sources[:3], "aspirate volume")
        # A prewet cycle draws on top of the pre-aspirate gap already in the
        # tip, so it gets the headroom left over from that -- not the whole
        # syringe.
        prewet_vol_ul = min(prewet_vol_ul, self.usable_capacity_ul() - pre_air_gap_ul)

        well = (
            source
            if src_row is None or src_col is None
            else f"{source}[{src_row},{src_col}]"
        )
        self.note_action(
            f"Aspirating {volume:g}μL from '{well}' "
            f"(pre_air_gap={pre_air_gap_ul:g}μL[{sources[0]}], "
            f"post_air_gap={post_air_gap_ul:g}μL[{sources[1]}], "
            f"prewet={prewet_cycles}x{prewet_vol_ul:g}μL[{sources[2]}/{sources[3]}])"
        )

        # Larger Z lowers the tip and Z0 is fully raised, so `above_z` is
        # never below the clearance height.
        clear_z = coor_source.z
        above_z = max(0.0, clear_z - rise)
        coordinated = self.plunger is not None and above_z < clear_z
        if coordinated and pre_air_gap_ul:
            self.move_to(Coordinate(x=coor_source.x, y=coor_source.y, z=above_z))
            self.home_pipette_stepper()
            self.operate_syringe(
                FluidDisplacement.aspiration,
                pre_air_gap_ul,
                speed=self._air_speed(),
                z_move=(above_z, clear_z),
            )
        else:
            self.move_to(coor_source)
            self.home_pipette_stepper()
            if pre_air_gap_ul:
                self.operate_syringe(
                    FluidDisplacement.aspiration,
                    pre_air_gap_ul,
                    speed=self._air_speed(),
                )

        depth = self._dip_depth(loc_source.get_dip_distance(volume))
        self.dip_z_down(coor_source, depth)

        if prewet_cycles and prewet_vol_ul > PhysicalConstants.VOLUME_TOLERANCE_UL:
            for _ in range(prewet_cycles):
                self.operate_syringe(FluidDisplacement.aspiration, prewet_vol_ul)
                self.gcode_wait(self.syringe.wait_aspirate_ms)
                self.operate_syringe(FluidDisplacement.dispense, prewet_vol_ul)
                self.gcode_wait(self.syringe.wait_aspirate_ms)
            # The pre-gap drawn so far was a cushion for the prewet: push it
            # out above the liquid, clearing what the prewet left in the tip,
            # then draw a fresh pre-gap there and dip again.
            if pre_air_gap_ul:
                raise_mm = self.pipette_model.syringe.prewet_raise_mm
                self.move_to_z(
                    Coordinate(
                        x=coor_source.x,
                        y=coor_source.y,
                        z=max(0.0, depth - raise_mm),
                    )
                )
                self.operate_syringe(FluidDisplacement.dispense, pre_air_gap_ul)
                self.operate_syringe(
                    FluidDisplacement.aspiration,
                    pre_air_gap_ul,
                    speed=self._air_speed(),
                )
                self.dip_z_down(coor_source, depth)

        # Aspirate liquid
        self.operate_syringe(FluidDisplacement.aspiration, volume)
        self.state.has_liquid = True
        self.gcode_wait(self.syringe.wait_aspirate_ms)

        self.dip_z_return(coor_source)

        if post_air_gap_ul:
            self.operate_syringe(
                FluidDisplacement.aspiration,
                post_air_gap_ul,
                speed=self._air_speed(),
                z_move=(clear_z, above_z) if coordinated else None,
            )
        self.state.liquid_ul = volume
        self.state.pre_air_gap_ul = pre_air_gap_ul
        self.state.post_air_gap_ul = post_air_gap_ul

    def dispense_volume(
        self,
        dest: str,
        dest_row: int | None = None,
        dest_col: int | None = None,
        volume: float | None = None,
        wiggle: bool = False,
    ) -> None:
        """Dispense into one destination -- `dispense_to` with one target.

        Args:
            dest: Name of destination location or plate.
            dest_row: Row index for plate wells, or None for next well.
            dest_col: Column index for plate wells, or None for next well.
            volume: Volume to dispense, or None for all.
            wiggle: If True, shake tip to dislodge residual droplets.
        """
        self.dispense_to([DispenseTarget(dest, dest_row, dest_col, volume)], wiggle)

    def dispense_to(
        self, targets: Sequence[DispenseTarget], wiggle: bool = False
    ) -> None:
        """Dispense the tip's liquid across one or more destinations in turn.

        At each target the tip hovers `PipetteModel.dispense_hover_mm` above
        the dispense depth and pushes out the post-gap there, above the
        liquid, then dips the rest of the way and dispenses. Back at travel
        height, clear of the liquid it just dispensed, it draws a fresh
        post-gap so nothing drips on the way to the next target. The target
        that empties the tip instead finishes with a full clear, which pushes
        out the pre-gap behind the liquid and the last of the liquid with it,
        and draws nothing.

        A target asking for more than the tip holds logs a WARNING and gets
        what is left. Liquid left after the last target logs a WARNING and
        goes to waste: a tip holding liquid is never put down.

        Args:
            targets: Destinations and volumes, in dispense order.
            wiggle: If True, shake the tip after each dispense.

        Raises:
            ValueError: If a destination is a coordinate, not a plate.
            NotALocationError: If a destination is not a defined location.
            NoWasteContainerError: If liquid would be left over and there is
                no waste container. Raised before anything moves.
        """
        tol = PhysicalConstants.VOLUME_TOLERANCE_UL
        # Liquid in the tip but no record of how much: the daemon restarted
        # since the aspirate (the amount isn't persisted). Volumes can't be
        # checked, and nothing is assumed left over.
        unknown = self.state.has_liquid and self.state.liquid_ul <= tol
        if unknown:
            self.logger.warning(
                "The amount of liquid in the tip is unknown (it was aspirated "
                "before tapd started); dispense volumes are not checked."
            )
        remaining = math.inf if unknown else self.state.liquid_ul
        plan: list[tuple[DispenseTarget, float]] = []
        emptied = False
        targets = [t._replace(dest=self.resolve_location(t.dest)) for t in targets]
        for target in targets:
            loc = self.location_manager.locations.get(target.dest)
            if loc is None:
                raise NotALocationError(target.dest)
            if isinstance(loc, Coordinate):
                raise ValueError(
                    f"Destination '{target.dest}' is a coordinate, not a plate. "
                    f"Dispensing requires a plate with dipping strategy."
                )
            if emptied:
                self.logger.warning(
                    f"Nothing is left in the tip for '{target.dest}'; skipping it."
                )
                continue
            if target.volume is None:
                volume = 0.0 if unknown else remaining
                remaining = 0.0
                emptied = True
            else:
                volume = target.volume
                if volume - remaining > tol:
                    self.logger.warning(
                        f"Dispense of {volume:g} μL to '{target.dest}' asks for "
                        f"more than the {remaining:g} μL left in the tip; "
                        f"dispensing {remaining:g} μL."
                    )
                    volume = remaining
                remaining -= volume
                emptied = remaining <= tol
            if volume > tol or emptied:
                plan.append((target, volume))

        leftover = not unknown and remaining > tol
        if leftover and self.location_manager.waste_container is None:
            raise NoWasteContainerError()

        for index, (target, volume) in enumerate(plan):
            self._dispense_one(
                target, volume, wiggle, empties=emptied and index == len(plan) - 1
            )

        if leftover:
            self.logger.warning(
                f"{remaining:g} μL left in the tip after the last dispense; "
                f"emptying it to waste."
            )
            self.empty_tip_to_waste()

    def _dispense_one(
        self, target: DispenseTarget, volume: float, wiggle: bool, empties: bool
    ) -> None:
        """Dispense at one `dispense_to` target -- see there for the sequence.

        Args:
            target: Where to dispense.
            volume: Liquid to dispense in μL, already checked against the tip.
            wiggle: If True, shake the tip after dispensing.
            empties: Whether this dispense leaves the tip empty, so it ends
                with a full clear and draws no new post-gap.
        """
        self.ensure_drawer_at_stop(target.dest)
        coor = self.get_deck_coordinate(target.dest, target.row, target.col)
        loc = self.location_manager.locations[target.dest]
        assert not isinstance(loc, Coordinate)  # checked by dispense_to
        well = (
            target.dest
            if target.row is None or target.col is None
            else f"{target.dest}[{target.row},{target.col}]"
        )
        self.note_action(f"Dispensing {volume:g}μL to '{well}'")

        post = self.state.post_air_gap_ul
        model = self.pipette_model
        depth = self._dip_depth(loc.get_dip_distance(volume or None))
        # Larger Z is lower, and Z never goes above the travel height.
        self.move_to(coor)
        if post:
            self.dip_z_down(coor, max(coor.z, depth - model.dispense_hover_mm))
            self.operate_syringe(FluidDisplacement.dispense, post)
        self.dip_z_down(coor, depth)
        if volume:
            self.operate_syringe(FluidDisplacement.dispense, volume)
        if empties:
            self.clear_syringe()
        self.gcode_wait(self.syringe.wait_dispense_ms)
        if wiggle:
            self.wiggle(coor, depth)

        self.dip_z_return(coor)
        # Redrawn at travel height: lower down, the tip may still be in the
        # liquid it just dispensed and would draw some of it back.
        if not empties and post:
            self.operate_syringe(
                FluidDisplacement.aspiration, post, speed=self._air_speed()
            )

        if empties:
            self.home_pipette_stepper()
            self._clear_tip_contents()
        else:
            self.state.liquid_ul = max(0.0, self.state.liquid_ul - volume)

    def _air_speed(self) -> float:
        """Speed for drawing an air gap, in mm/s (issue #322).

        Returns:
            The syringe's ``speed_air_gap``, or ``speed_aspirate`` when unset.
        """
        air = self.syringe.speed_air_gap
        return self.syringe.speed_aspirate if air is None else air

    def _clear_tip_contents(self) -> None:
        """Record that the tip holds nothing."""
        self.state.has_liquid = False
        self.state.liquid_ul = 0.0
        self.state.pre_air_gap_ul = 0.0
        self.state.post_air_gap_ul = 0.0

    def pipette(
        self,
        vol_ul: float,
        source: str,
        dest: str,
        disp_vol_ul: float | None = None,
        src_row: int | None = None,
        src_col: int | None = None,
        dest_row: int | None = None,
        dest_col: int | None = None,
        tipbox_name: str | None = None,
        pre_air_gap_ul: float | None = None,
        post_air_gap_ul: float | None = None,
        prewet_cycles: int | None = None,
        prewet_vol_ul: float | None = None,
        air_gap_rise_mm: float | None = None,
        wiggle: bool = False,
        tip_end: TipEnd = "waste",
    ) -> None:
        """Transfer liquid between locations.

        High-level method that handles complete liquid transfer including:
        - Automatic volume chunking for volumes exceeding max capacity
        - Optional tip retention
        - Optional prewetting for accuracy
        - Optional wiggling for complete dispensing

        Args:
            vol_ul: Volume to transfer in microliters (must be positive).
            source: Name of source location/plate.
            dest: Name of destination location/plate.
            disp_vol_ul: Volume to dispense (if different from aspirate).
            src_row: Source plate row index (0-based).
            src_col: Source plate column index (0-based).
            dest_row: Destination plate row index (0-based).
            dest_col: Destination plate column index (0-based).
            tipbox_name: Name of specific tipbox to use.
            pre_air_gap_ul: Air before the liquid in μL, or None to take
                the active liquid profile's value.
            post_air_gap_ul: Air after the liquid in μL, or None to take
                the active liquid profile's value.
            prewet_cycles: Number of prewet cycles, or None for the profile's value.
            prewet_vol_ul: Volume per prewet cycle in μL, or None for the
                profile's value.
            air_gap_rise_mm: Z travel over which the air gaps are drawn at
                stage 2 (see ``aspirate_volume``), or None for the profile's.
            wiggle: If True, shake tip during dispensing.
            tip_end: Where the tip goes afterwards -- see `finish_tip`.

        Raises:
            ValueError: If requested volume is negative.
            VolumeCapacityError: If the air gaps leave no room for liquid.
            NotALocationError: If ``source``/``dest`` is not a defined
                location.
            NoTipboxError: If a tip pickup is needed but no tipbox is
                configured.
            OutOfTipsError: If a tip pickup is needed and every configured
                tipbox is exhausted.
            NoWasteContainerError: If `disp_vol_ul` leaves liquid for the
                waste and there is none, or `tip_end` is ``"waste"`` with no
                waste container and no known tip origin to fall back to.
            NoTipOriginError: If `tip_end` is ``"return"`` and the tip's
                origin is unknown.

        Example:
            >>> # Simple transfer
            >>> pipette.pipette(
            ...     vol_ul=100, source="plate_a", dest="plate_b"
            ... )  # doctest: +SKIP

            >>> # Multi-liquid protocol
            >>> pipette.switch_liquid("water")  # doctest: +SKIP
            >>> pipette.pipette(
            ...     vol_ul=100, source="water_res", dest="plate"
            ... )  # doctest: +SKIP
            >>>
            >>> pipette.switch_liquid("methanol")  # doctest: +SKIP
            >>> pipette.pipette(
            ...     vol_ul=50, source="methanol_res", dest="plate"
            ... )  # doctest: +SKIP

            >>> # Large volume (automatically chunked)
            >>> pipette.pipette(vol_ul=500, source="a", dest="b")  # doctest: +SKIP
        """  # ruff: ignore[extraneous-docstring-exception]
        if vol_ul < 0:
            raise ValueError(f"Invalid volume: {vol_ul}μL. Volume must be positive.")
        # Refuse before the tip pickup, not partway through the transfer, what
        # no drawer move could fix. The moves themselves happen on arrival.
        source = self.resolve_location(source)
        dest = self.resolve_location(dest)
        for name in (source, dest):
            self.location_manager.drawer_move_needed(name)

        # Resolve here as well as in aspirate_volume: chunking below needs the
        # real air overhead, and passing the resolved values down keeps every
        # chunk on the same technique even if the liquid were switched.
        pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul = (
            self.resolve_technique(
                pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul
            )
        )

        # Calculate transfer chunks based on max pipette capacity. The air
        # gaps ride along inside the same syringe, so they come out of the
        # per-chunk budget -- chunking on max_volume_ul alone would overflow
        # by exactly the air overhead on every full chunk. With a minimum
        # pre-gap set, only that minimum is budgeted: fit_air_volumes shrinks
        # the pre-gap toward it rather than adding a chunk.
        min_pre_ul = self.pipette_model.syringe.min_pre_air_gap_ul
        if min_pre_ul is not None:
            pre_air_gap_ul_budget = min(pre_air_gap_ul, min_pre_ul)
        else:
            pre_air_gap_ul_budget = pre_air_gap_ul
        max_vol = self.usable_capacity_ul() - pre_air_gap_ul_budget - post_air_gap_ul
        if max_vol <= PhysicalConstants.VOLUME_TOLERANCE_UL:
            raise VolumeCapacityError(vol_ul, self.usable_capacity_ul())

        transfer_volumes = even_chunks(vol_ul, max_vol)

        # A metered dispense smaller than the first chunk leaves liquid for
        # the waste: refuse now, before the tip pickup, if there is none.
        if (
            disp_vol_ul
            and transfer_volumes
            and transfer_volumes[0] - disp_vol_ul
            > PhysicalConstants.VOLUME_TOLERANCE_UL
            and self.location_manager.waste_container is None
        ):
            raise NoWasteContainerError()

        self._ensure_transfer_tip(tipbox_name)

        self.note_action(
            f"Transferring {vol_ul:g}μL from '{source}' to '{dest}' "
            f"({len(transfer_volumes)} chunk(s))"
        )

        # Execute transfer sequence
        for pip_vol in transfer_volumes:
            self.aspirate_volume(
                pip_vol,
                source,
                src_row=src_row,
                src_col=src_col,
                pre_air_gap_ul=pre_air_gap_ul,
                post_air_gap_ul=post_air_gap_ul,
                prewet_cycles=prewet_cycles,
                prewet_vol_ul=prewet_vol_ul,
                air_gap_rise_mm=air_gap_rise_mm,
            )

            # A metered dispense ends the transfer after the first chunk;
            # anything it leaves in the tip goes to waste (see dispense_to).
            self.dispense_volume(
                dest,
                dest_row=dest_row,
                dest_col=dest_col,
                volume=disp_vol_ul or None,
                wiggle=wiggle,
            )
            if disp_vol_ul:
                break

        self.finish_tip(tip_end)

    def resolve_splits(
        self, vol_ul: float, splits: Sequence[Split]
    ) -> list[DispenseTarget]:
        """Validate a parsed splits spec against the deck.

        Runs every check that can be made without moving, so a bad spec is
        rejected before a single G-code line is emitted rather than stranding
        a half-dispensed tip partway through a plate. This mirrors
        ``LocationManager.load_from_json``'s parse-everything-then-apply rule.
        Splits that together ask for more than `vol_ul` are not refused here:
        `dispense_to` warns and the last ones get what is left.

        Args:
            vol_ul: The volume that will be aspirated once, in microliters.
            splits: The parsed splits, in dispense order.

        Returns:
            One `DispenseTarget` per split. The row and column are None where
            the split named no well, meaning the plate's own traversal order
            picks it.

        Raises:
            ValueError: If `splits` is empty, a destination is not a plate,
                or a well ID is outside its plate.
            NoWasteContainerError: If liquid will be left over and no waste
                container is configured. Checked here rather than after the
                last split, so the failure surfaces before any liquid moves.
            VolumeCapacityError: If `vol_ul` exceeds usable syringe capacity.
            NotALocationError: If a split's destination is not a defined
                location.
        """  # ruff: ignore[extraneous-docstring-exception]
        if not splits:
            raise ValueError("No splits given.")

        resolved: list[DispenseTarget] = []
        for split in splits:
            dest = self.resolve_location(split.dest)
            if not self.location_manager.has_location(dest):
                raise NotALocationError(split.dest)

            self.location_manager.drawer_move_needed(dest)
            loc = self.location_manager.locations[dest]
            if isinstance(loc, Coordinate):
                raise ValueError(
                    f"Split destination '{split.dest}' is a coordinate, not a "
                    f"plate. Dispensing requires a plate with dipping strategy."
                )

            row = col = None
            if split.well_id is not None:
                # Raises ValueError naming the plate's dimensions if out of range.
                row, col = well_id_to_rc(split.well_id, loc.num_row, loc.num_col)
            resolved.append(DispenseTarget(dest, row, col, split.vol_ul))

        # Confirm the aspirate itself is physically possible before moving.
        self.fit_air_volumes(vol_ul, 0.0, 0.0)

        total = sum(split.vol_ul for split in splits)
        if (
            vol_ul - total > PhysicalConstants.VOLUME_TOLERANCE_UL
            and self.location_manager.waste_container is None
        ):
            raise NoWasteContainerError()

        return resolved

    def pipette_splits(
        self,
        vol_ul: float,
        source: str,
        splits: Sequence[Split],
        src_row: int | None = None,
        src_col: int | None = None,
        tipbox_name: str | None = None,
        pre_air_gap_ul: float | None = None,
        post_air_gap_ul: float | None = None,
        prewet_cycles: int | None = None,
        prewet_vol_ul: float | None = None,
        air_gap_rise_mm: float | None = None,
        wiggle: bool = False,
        tip_end: TipEnd = "waste",
    ) -> None:
        """Aspirate once, then dispense to several destinations in turn.

        Saves a tip pickup and a trip to the source per destination compared
        with one ``pipette`` call per well, which matters most when the
        source is a shared reagent reservoir.

        Unlike ``pipette``, this never chunks: the whole `vol_ul` must fit in
        the syringe at once, since the point is a single aspirate.

        Args:
            vol_ul: Volume to aspirate once, in microliters.
            source: Name of source location/plate.
            splits: Destinations and their volumes, in dispense order.
            src_row: Source plate row index (0-based).
            src_col: Source plate column index (0-based).
            tipbox_name: Name of specific tipbox to use.
            pre_air_gap_ul: Air before the liquid in μL, or None for the
                active liquid profile's value.
            post_air_gap_ul: Air after the liquid in μL, or None for the
                active liquid profile's value.
            prewet_cycles: Number of prewet cycles, or None for the profile's value.
            prewet_vol_ul: Volume per prewet cycle in μL, or None for the
                profile's value.
            air_gap_rise_mm: Z travel over which the air gaps are drawn at
                stage 2 (see ``aspirate_volume``), or None for the profile's.
            wiggle: If True, shake tip during each dispense.
            tip_end: Where the tip goes afterwards -- see `finish_tip`.
                Liquid left after the last split goes to waste first (see
                `dispense_to`).

        Raises:
            ValueError: If `vol_ul` is not positive, or the spec fails
                validation -- see ``resolve_splits``.
            NoWasteContainerError: If liquid will be left over and no waste
                container is configured, or see `dispose_tip`.
            NoTipOriginError: If `tip_end` is ``"return"`` and the tip's
                origin is unknown.
            VolumeCapacityError: If `vol_ul` exceeds usable syringe capacity.
            NotALocationError: If a split's destination is not a defined
                location (see ``resolve_splits``).
            NoTipboxError: If a tip pickup is needed but no tipbox is
                configured.
            OutOfTipsError: If a tip pickup is needed and every configured
                tipbox is exhausted.

        Example:
            >>> # 12 μL to plate_a's A1 and 8 μL to plate_b's C3, one aspirate
            >>> pipette.pipette_splits(  # doctest: +SKIP
            ...     vol_ul=20,
            ...     source="reservoir",
            ...     splits=parse_splits_spec("plate_a:12@A1;plate_b:8@C3"),
            ... )
        """  # ruff: ignore[extraneous-docstring-exception]
        if vol_ul <= 0:
            raise ValueError(f"Invalid volume: {vol_ul}μL. Volume must be positive.")

        targets = self.resolve_splits(vol_ul, splits)
        source = self.resolve_location(source)
        self.location_manager.drawer_move_needed(source)

        pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul = (
            self.resolve_technique(
                pre_air_gap_ul, post_air_gap_ul, prewet_cycles, prewet_vol_ul
            )
        )

        self._ensure_transfer_tip(tipbox_name)

        destinations = ", ".join(f"{s.dest}:{s.vol_ul:g}μL" for s in splits)
        self.note_action(
            f"Aspirating {vol_ul:g}μL from '{source}' for {len(splits)} split(s) "
            f"({destinations})"
        )
        self.aspirate_volume(
            vol_ul,
            source,
            src_row=src_row,
            src_col=src_col,
            pre_air_gap_ul=pre_air_gap_ul,
            post_air_gap_ul=post_air_gap_ul,
            prewet_cycles=prewet_cycles,
            prewet_vol_ul=prewet_vol_ul,
            air_gap_rise_mm=air_gap_rise_mm,
        )
        self.dispense_to(targets, wiggle)
        self.finish_tip(tip_end)

    def _ensure_drawer_of(self, location: Plate) -> None:
        """`ensure_drawer_at_stop` for a location held by object.

        Args:
            location: A registered location, e.g. the waste container.
        """
        for name, candidate in self.location_manager.locations.items():
            if candidate is location:
                self.ensure_drawer_at_stop(name)

    def empty_tip_to_waste(self) -> None:
        """Expel whatever is left in the tip into the waste container.

        Leaves the tip attached -- disposal is a separate decision, made by
        the caller.

        Raises:
            NoWasteContainerError: If no waste container is configured.
        """
        waste = self.location_manager.waste_container
        if waste is None:
            raise NoWasteContainerError()
        self._ensure_drawer_of(waste)

        self.note_action("Emptying leftover tip contents to waste container")
        curr_coor = self._offset(waste.next())
        self.move_to(curr_coor)
        self.dip_z_down(curr_coor, self._waste_dip_depth(waste))
        self.clear_syringe()
        self.gcode_wait(self.syringe.wait_dispense_ms)
        self.dip_z_return(curr_coor)
        self.home_pipette_stepper()
        self._clear_tip_contents()
