"""Runtime safety toggles: the z_max bound and the drawer-stop check (#309)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import MoveArgs, MoveLocArgs
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.core.pipette_exceptions import DrawerNotAtStopError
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
