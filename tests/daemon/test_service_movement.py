"""Unit tests for ``AutoPipetteService``'s movement commands (Phase 1 of the

ports-and-adapters migration -- see CLAUDE.md). Exercises the same typed
methods that both ``commands/movement_commands.py``'s cmd2 adapter and
``ControlServer``'s ``movement.*`` RPC dispatch call into, using the real
``AutoPipette`` domain layer with an unconnected (``connect_websocket=False``)
shell and a ``FakeMoonrakerState`` standing in for live homed-axes state.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import (
    HomeArgs,
    MoveArgs,
    MoveLocArgs,
    MoveRelArgs,
    TAPCmdParsers,
    args_from_namespace,
)
from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_exceptions import NotALocationError, NotHomedError
from tricca_autopipette.daemon.service import AutoPipetteService


class TestInit:
    def test_marks_homed_and_returns_ok(self, service: AutoPipetteService) -> None:
        result = service.init()

        assert result.ok is True
        assert service._autopipette.state.homed is True


class TestHome:
    def test_all_delegates_to_init_pipette(self, service: AutoPipetteService) -> None:
        result = service.home(HomeArgs(motors="all"))

        assert result.ok is True
        assert service._autopipette.state.homed is True

    def test_single_motor(self, service: AutoPipetteService) -> None:
        result = service.home(HomeArgs(motors="z"))

        assert result.ok is True
        assert "z" in result.message

    def test_invalid_motor_raises_value_error(
        self, service: AutoPipetteService
    ) -> None:
        with pytest.raises(ValueError, match="not a valid motor specification"):
            service.home(HomeArgs(motors="doesnotexist"))

    def test_does_not_require_homed(self, service: AutoPipetteService) -> None:
        # "home"/"init" are exempt from the homed interlock -- they're what
        # perform homing in the first place.
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(False)

        result = service.home(HomeArgs(motors="x"))

        assert result.ok is True


class TestMove:
    def test_requires_homed(self, service: AutoPipetteService) -> None:
        with pytest.raises(NotHomedError, match="not homed"):
            service.move(MoveArgs(x=10.0, y=20.0, z=5.0))

    def test_succeeds_when_homed(self, service: AutoPipetteService) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)

        result = service.move(MoveArgs(x=10.0, y=20.0, z=5.0))

        assert result.ok is True
        assert "10.0" in result.message


def _moves(service: AutoPipetteService, call: Callable[[], object]) -> list[str]:
    # The G1 lines a command uploads outside a batch.
    sent: list[GCode] = []
    with patch.object(service, "output_gcode", side_effect=sent.extend):
        call()
    return [g for g in sent if g.startswith("G1")]


class TestMoveSomeAxes:
    # Issue #268: an omitted axis (None, `-` on a command line) stays put.
    @pytest.fixture(autouse=True)
    def _homed(self, service: AutoPipetteService) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)
        # At the XY travel height, so no raise (issue #297).
        service.moonraker_state.positions = {"Z": 0.0}

    def test_only_x_moves_only_x(self, service: AutoPipetteService) -> None:
        gcode = _moves(service, lambda: service.move(MoveArgs(x=222.0, y=None, z=None)))

        assert gcode == ["G1 X222.0 F38000.0\n"]

    def test_only_z_moves_only_z(self, service: AutoPipetteService) -> None:
        gcode = _moves(service, lambda: service.move(MoveArgs(x=None, y=None, z=5.0)))

        assert gcode == ["G1 Z5.0 F12000.0\n"]

    def test_message_names_the_staying_axes(self, service: AutoPipetteService) -> None:
        with patch.object(service, "output_gcode"):
            result = service.move(MoveArgs(x=None, y=20.0, z=None))

        assert result.message == "Moving to X:stay Y:20.0 Z:stay"

    def test_no_axis_is_refused(self, service: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="at least one axis"):
            service.move(MoveArgs(x=None, y=None, z=None))

    def test_a_dash_on_a_protocol_line_stays(self, service: AutoPipetteService) -> None:
        gcode = _moves(service, lambda: service._dispatch_protocol_line("move 222 - -"))

        assert gcode == ["G1 X222.0 F38000.0\n"]

    def test_all_dashes_on_a_protocol_line_raise(
        self, service: AutoPipetteService
    ) -> None:
        with pytest.raises(ValueError, match="at least one axis"):
            service._dispatch_protocol_line("move - - -")

    def test_three_numbers_still_move_all_three(
        self, service: AutoPipetteService
    ) -> None:
        gcode = _moves(
            service, lambda: service._dispatch_protocol_line("move 50 50 30")
        )

        assert gcode == ["G1 X50.0 Y50.0 F38000.0\n", "G1 Z30.0 F12000.0\n"]

    def test_a_staying_axis_is_not_limit_checked(
        self, service: AutoPipetteService
    ) -> None:
        # Only the typed axis has a target to check.
        with patch.object(service, "output_gcode"):
            assert service.move(MoveArgs(x=None, y=None, z=0.0)).ok


class TestMoveLoc:
    def test_requires_homed(self, service: AutoPipetteService) -> None:
        with pytest.raises(NotHomedError, match="not homed"):
            service.move_loc(MoveLocArgs(name_loc="anywhere", row=None, col=None))

    def test_unknown_location_raises_not_a_location_error(
        self, service: AutoPipetteService
    ) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)

        with pytest.raises(NotALocationError):
            service.move_loc(MoveLocArgs(name_loc="nope", row=None, col=None))

    def test_succeeds_for_a_known_location(self, service: AutoPipetteService) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)
        service._autopipette.location_manager.set_coordinate(
            "bench", Coordinate(x=1.0, y=2.0, z=3.0)
        )

        result = service.move_loc(MoveLocArgs(name_loc="bench", row=None, col=None))

        assert result.ok is True
        assert "bench" in result.message


class TestMoveLocWell:
    """Issue #292: a plate well by name (``A1``), as ``--splits`` takes it."""

    def _homed(self, service: AutoPipetteService) -> AutoPipetteService:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)
        return service

    def test_a_well_name_moves_where_row_and_col_do(
        self, service_with_plates: AutoPipetteService
    ) -> None:
        service = self._homed(service_with_plates)

        by_rc = service.move_loc(MoveLocArgs(name_loc="plate_a", row=0, col=2))
        by_well = service.move_loc(
            MoveLocArgs(name_loc="plate_a", row=None, col=None, well="a3")
        )

        assert by_well.ok
        assert by_well.message == by_rc.message

    def test_a_well_outside_the_plate_is_refused(
        self, service_with_plates: AutoPipetteService
    ) -> None:
        service = self._homed(service_with_plates)

        with pytest.raises(ValueError, match="A5"):
            service.move_loc(
                MoveLocArgs(name_loc="plate_a", row=None, col=None, well="A5")
            )

    def test_a_well_with_row_or_col_is_refused(
        self, service_with_plates: AutoPipetteService
    ) -> None:
        service = self._homed(service_with_plates)

        with pytest.raises(ValueError, match="well"):
            service.move_loc(
                MoveLocArgs(name_loc="plate_a", row=0, col=None, well="A1")
            )

    def test_a_well_on_a_coordinate_is_refused(
        self, service: AutoPipetteService
    ) -> None:
        service = self._homed(service)
        service._autopipette.location_manager.set_coordinate(
            "bench", Coordinate(x=1.0, y=2.0, z=3.0)
        )

        with pytest.raises(ValueError, match="bench"):
            service.move_loc(
                MoveLocArgs(name_loc="bench", row=None, col=None, well="A1")
            )

    def test_tap_takes_a_well_option(self) -> None:
        ns = TAPCmdParsers.parser_move_loc.parse_args(["plate_a", "--well", "B3"])

        assert args_from_namespace(MoveLocArgs, ns) == MoveLocArgs(
            name_loc="plate_a", row=None, col=None, well="B3"
        )

    def test_list_locations_reports_a_plates_size(
        self, service_with_plates: AutoPipetteService
    ) -> None:
        data = service_with_plates.list_locations().data
        assert data is not None
        plate = next(r for r in data["locations"] if r["name"] == "plate_a")

        assert (plate["num_row"], plate["num_col"]) == (1, 4)


class TestMoveRel:
    def test_all_zero_offsets_raises_not_homed_when_unhomed(
        self, service: AutoPipetteService
    ) -> None:
        # Phase 3's `require_homed` decorator wraps the whole method, so the
        # homed check always runs before the all-zero-offset no-op check --
        # a behavior change from the pre-Phase-3 ordering (see
        # `daemon/service.py`'s Pipette-commands-group comment), made for
        # consistency with the 6 other gated methods that always checked
        # homed first.
        with pytest.raises(NotHomedError, match="not homed"):
            service.move_rel(MoveRelArgs(x=0.0, y=0.0, z=0.0))

    def test_all_zero_offsets_is_a_noop_when_homed(
        self, service: AutoPipetteService
    ) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)

        result = service.move_rel(MoveRelArgs(x=0.0, y=0.0, z=0.0))

        assert result.ok is False
        assert "zero" in result.message

    def test_requires_homed_for_a_real_offset(
        self, service: AutoPipetteService
    ) -> None:
        with pytest.raises(NotHomedError, match="not homed"):
            service.move_rel(MoveRelArgs(x=5.0, y=0.0, z=0.0))

    def test_succeeds_when_homed(self, service: AutoPipetteService) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)
        service.moonraker_state.positions = {"Z": 0.0}  # XY jogs need it

        result = service.move_rel(MoveRelArgs(x=5.0, y=0.0, z=2.0))

        assert result.ok is True
        assert "X+5.00" in result.message
        assert "Z+2.00" in result.message

    @pytest.mark.parametrize(
        ("jog", "xy", "z"), [(False, 38000, 12000), (True, 3000, 1000)]
    )
    def test_a_jog_uses_the_gantry_jog_speeds(
        self, service: AutoPipetteService, jog: bool, xy: int, z: int
    ) -> None:
        # Scott's 29f93fb: protocol speeds made touchscreen jogging jerky.
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)
        service.moonraker_state.positions = {"Z": 0.0}  # XY jogs need it
        gantry = service._autopipette.gantry
        gantry.speed_xy, gantry.speed_z = 38000.0, 12000.0

        with patch.object(service, "output_gcode") as spy:
            service.move_rel(MoveRelArgs(x=5.0, y=0.0, z=2.0, jog=jog))

        moves = [
            line.strip() for line in spy.call_args.args[0] if line.startswith("G1")
        ]
        assert moves[0].endswith(f"F{xy:.1f}")
        assert moves[1].endswith(f"F{z:.1f}")

    def test_negative_offset_moves_back(self, service: AutoPipetteService) -> None:
        assert isinstance(service.moonraker_state, FakeMoonrakerState)
        service.moonraker_state.set_homed(True)

        result = service.move_rel(MoveRelArgs(x=0.0, y=0.0, z=-2.0))

        assert result.ok is True
        assert "Z-2.00" in result.message
