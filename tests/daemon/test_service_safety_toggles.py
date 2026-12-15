"""Runtime safety toggles (#309): z_max, the drawer-stop check, Klipper's I2."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.commands.tap_cmd_parsers import (
    MoveArgs,
    MoveLocArgs,
    PlateMoveArgs,
)
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.core.pipette_exceptions import DrawerNotAtStopError
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis
from tricca_autopipette.daemon.service import (
    AutoPipetteService,
    RunStatus,
    SafetyOffError,
)

DECK: dict[str, Any] = {
    "drawers": {
        "plate2": {"stops": {"work_a": 0, "load": 350}, "pipetting": ["work_a"]},
    },
    "plates": [
        {
            "name": "sample_plate",
            "type": "array",
            "x": 240,
            "y": 10,
            "z": 5,
            "dip_top": 5,
            "num_row": 1,
            "num_col": 4,
            "spacing_col": 9,
            "drawer": "plate2",
            "stop": "work_a",
        }
    ],
}


@pytest.fixture
def svc(service: AutoPipetteService) -> AutoPipetteService:
    assert isinstance(service.moonraker_state, FakeMoonrakerState)
    service.moonraker_state.set_homed(True)
    autopipette = service._autopipette
    autopipette.gantry = autopipette.gantry.model_copy(update={"z_max": 120.0})
    lm = autopipette.location_manager
    lm.apply_locations_data(DECK, replace=True)
    lm.drawer_positions["plate2"] = 350
    return service


def deep_move(svc: AutoPipetteService) -> None:
    svc.move(MoveArgs(x=None, y=None, z=121.0))


def move_to_sample(svc: AutoPipetteService) -> None:
    svc.move_loc(MoveLocArgs(name_loc="sample_plate", row=None, col=None))


class TestZMax:
    def test_on_refuses_and_off_passes(self, svc: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="Z=121"):
            deep_move(svc)

        assert svc.set_safety("z_max", enabled=False).ok
        deep_move(svc)

        assert svc.set_safety("z_max", enabled=True).ok
        with pytest.raises(ValueError, match="Z=121"):
            deep_move(svc)

    def test_off_leaves_the_other_limits_on(self, svc: AutoPipetteService) -> None:
        svc.set_safety("z_max", enabled=False)

        with pytest.raises(ValueError, match="Z=-1"):
            svc.move(MoveArgs(x=None, y=None, z=-1.0))


class TestDrawerCheck:
    def test_on_refuses_and_off_passes(self, svc: AutoPipetteService) -> None:
        with pytest.raises(DrawerNotAtStopError):
            move_to_sample(svc)

        assert svc.set_safety("drawer_check", enabled=False).ok
        move_to_sample(svc)

    def test_off_ignores_an_unknown_drawer_position(
        self, svc: AutoPipetteService
    ) -> None:
        svc._autopipette.location_manager.drawer_positions.clear()
        svc.set_safety("drawer_check", enabled=False)

        move_to_sample(svc)


class TestToggling:
    def test_unknown_name_is_refused(self, svc: AutoPipetteService) -> None:
        result = svc.set_safety("descent", enabled=False)

        assert not result.ok
        assert "descent_check" in result.message
        assert "drawer_check" in result.message
        assert "z_max" in result.message

    def test_status_reports_and_pushes_what_is_off(
        self, svc: AutoPipetteService
    ) -> None:
        pushes: list[list[str]] = []
        svc.set_broadcast_callback(lambda _m, p: pushes.append(p["safeties_off"]))
        assert svc.status_dict()["safeties_off"] == []

        svc.set_safety("z_max", enabled=False)
        svc.set_safety("drawer_check", enabled=False)
        svc.set_safety("z_max", enabled=True)

        assert pushes == [["z_max"], ["drawer_check", "z_max"], ["drawer_check"]]

    def test_each_change_is_logged(
        self, svc: AutoPipetteService, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO):
            svc.set_safety("z_max", enabled=False)
            svc.set_safety("z_max", enabled=True)

        levels = [(r.levelno, "z_max" in r.getMessage()) for r in caplog.records]
        assert (logging.WARNING, True) in levels
        assert (logging.INFO, True) in levels

    def test_gcode_header_says_which_safety_is_off(
        self, svc: AutoPipetteService
    ) -> None:
        def header() -> str:
            return "".join(svc._autopipette.get_header())

        assert "SAFETY OFF" not in header()
        svc.set_safety("drawer_check", enabled=False)

        assert "; SAFETY OFF: Drawer-stop check (drawer_check)" in header()

    def test_refused_while_a_run_is_active(self, svc: AutoPipetteService) -> None:
        svc._current = RunStatus(status="running")

        result = svc.set_safety("z_max", enabled=False)

        assert not result.ok
        assert result.data == {"reason": "run_active"}


class TestRuns:
    def test_start_run_refused_while_one_is_off(self, svc: AutoPipetteService) -> None:
        svc.set_safety("drawer_check", enabled=False)

        async def _go() -> None:
            with pytest.raises(SafetyOffError, match="drawer_check"):
                await svc.start_run("anything.pipette")

        asyncio.run(_go())
        assert svc.get_status().status != "running"

    def test_validate_checks_with_every_safety_on(
        self,
        svc: AutoPipetteService,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
        (tmp_path / "deep.pipette").write_text("move - - 121\nmove_loc sample_plate\n")
        svc.set_safety("z_max", enabled=False)
        svc.set_safety("drawer_check", enabled=False)

        result = svc.validate_protocol("deep.pipette")

        assert result.data is not None
        errors = [f["line_number"] for f in result.data["findings"]]
        assert errors == [1, 2]
        # And still off afterwards.
        deep_move(svc)
        move_to_sample(svc)


PLATES = AxisConfig(plates=(PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),))

#: Klipper's ``_SAFETY`` switches: (safety, Klipper variable, header label).
KLIPPER_SAFETIES = [
    ("descent_check", "descent_check", "Descent interlock I2"),  # issue #309
    ("plate_raise", "plate_z_check", "Tip raise before plate moves"),  # #388
]


def set_variable(var: str, value: bool) -> str:
    return f"SET_GCODE_VARIABLE MACRO=_SAFETY VARIABLE={var} VALUE={value}\n"


def klipper(svc: AutoPipetteService) -> FakeMoonrakerState:
    state = svc.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    return state


@pytest.fixture
def i2(svc: AutoPipetteService) -> Iterator[AutoPipetteService]:
    """Connected to a Klipper with plates and the ``_SAFETY`` variables, on.

    Yields:
        The connected service.
    """
    svc.client = FakeWebSocketClient()  # type: ignore[assignment]
    state = klipper(svc)
    state.axis_config = PLATES  # type: ignore[misc]
    svc.connect()
    # After connecting, so the startup script's job isn't polled.
    svc._loop = asyncio.new_event_loop()
    state.safety_variables = {"descent_check": True, "plate_z_check": True}
    yield svc
    svc._loop.close()


def scripts(svc: AutoPipetteService) -> list[str]:
    client = svc.client
    assert isinstance(client, FakeWebSocketClient)
    return [
        r["params"]["script"]
        for r in client.sent_requests
        if r["method"] == "printer.gcode.script"
    ]


def klipper_reports(svc: AutoPipetteService, var: str, value: bool | None) -> None:
    """Klipper pushes a new ``_SAFETY`` value; let the loop apply it."""
    klipper(svc).set_safety_variable(var, value)
    assert svc._loop is not None
    svc._loop.run_until_complete(asyncio.sleep(0.01))


@pytest.mark.parametrize(("name", "var", "label"), KLIPPER_SAFETIES)
class TestKlipperSafeties:
    def test_off_and_on_set_klippers_variable(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        assert i2.set_safety(name, enabled=False).ok
        assert i2.set_safety(name, enabled=True).ok

        assert scripts(i2) == [set_variable(var, False), set_variable(var, True)]

    def test_state_is_what_klipper_reports(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        i2.set_safety(name, enabled=False)
        # Not off until Klipper says so.
        assert i2.status_dict()["safeties_off"] == []

        klipper_reports(i2, var, False)
        assert i2.status_dict()["safeties_off"] == [name]

        # A FIRMWARE_RESTART puts it back on with no tapd request.
        klipper_reports(i2, var, True)
        assert i2.status_dict()["safeties_off"] == []

    def test_each_klipper_change_is_pushed(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        pushes: list[list[str]] = []
        i2.set_broadcast_callback(lambda _m, p: pushes.append(p["safeties_off"]))

        klipper_reports(i2, var, False)
        klipper_reports(i2, var, True)

        assert pushes == [[name], []]

    def test_unavailable_without_klippers_variable(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        del klipper(i2).safety_variables[var]

        result = i2.set_safety(name, enabled=False)

        assert not result.ok
        assert "plate-macros.cfg" in result.message
        assert scripts(i2) == []
        status = i2.status_dict()
        assert status["safeties_off"] == []
        assert status["safeties_unavailable"] == [name]

    def test_unavailable_without_plates(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        klipper(i2).axis_config = AxisConfig()  # type: ignore[misc]

        result = i2.set_safety(name, enabled=False)

        assert not result.ok
        assert scripts(i2) == []

    def test_available_when_klipper_has_it(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        assert i2.status_dict()["safeties_unavailable"] == []

    def test_a_klipper_refusal_is_reported(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        client = i2.client
        assert isinstance(client, FakeWebSocketClient)
        client.queue_response({"error": {"code": 400, "message": "Unknown macro"}})

        result = i2.set_safety(name, enabled=False)

        assert not result.ok
        assert "Unknown macro" in result.message

    def test_refused_while_a_run_is_active(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        i2._current = RunStatus(status="running")

        result = i2.set_safety(name, enabled=False)

        assert result.data == {"reason": "run_active"}
        assert scripts(i2) == []

    def test_start_run_refused_while_klipper_reports_it_off(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        klipper_reports(i2, var, False)

        async def _go() -> None:
            with pytest.raises(SafetyOffError, match=name):
                await i2.start_run("anything.pipette")

        assert i2._loop is not None
        i2._loop.run_until_complete(_go())

    def test_gcode_header_says_it_is_off(
        self, i2: AutoPipetteService, name: str, var: str, label: str
    ) -> None:
        klipper_reports(i2, var, False)

        header = "".join(i2._autopipette.get_header())

        assert f"; SAFETY OFF: {label} ({name})" in header


class TestPlateRaise:
    """Issue #388: with Klipper's plate_z_check off, plates move as the tip is."""

    @pytest.fixture
    def low(
        self, i2: AutoPipetteService, monkeypatch: pytest.MonkeyPatch
    ) -> list[GCode]:
        """Plate1 homed and the tip low (Z 5); collects what commands upload.

        Returns:
            The G-code commands send, appended as it is sent.
        """
        state = klipper(i2)
        state.homed_plates = {"plate1"}
        state.positions = {"Z": 5.0, "U": 0.0}
        sent: list[GCode] = []

        def capture(gcode: list[GCode], *args: object, **kwargs: object) -> None:
            del args, kwargs
            sent.extend(g for g in gcode if g.strip() and not g.startswith(";"))

        monkeypatch.setattr(i2, "output_gcode", capture)
        return sent

    def test_on_raises_the_tip_first(
        self, i2: AutoPipetteService, low: list[GCode]
    ) -> None:
        i2.plates_out()

        assert low[-1] == "PLATES_OUT\n"
        assert any(g.startswith("G1 Z") for g in low)

    @pytest.mark.parametrize("command", ["plate_move", "plate_move_rel", "plates_out"])
    def test_off_moves_the_plate_with_no_raise(
        self, i2: AutoPipetteService, low: list[GCode], command: str
    ) -> None:
        klipper_reports(i2, "plate_z_check", False)

        if command == "plates_out":
            i2.plates_out()
        else:
            rel = command == "plate_move_rel"
            i2.plate_move(PlateMoveArgs("plate1", "10", None, rel=rel))

        assert len(low) == 1
        assert low[0].startswith(("PLATE_MOVE", "PLATES_OUT"))
