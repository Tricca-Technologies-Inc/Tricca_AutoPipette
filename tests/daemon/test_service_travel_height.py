"""XY travel height (issue #297): ``move``/``move_loc`` raise to ``travel_z``.

Klipper is faked at the Moonraker boundary (``FakeMoonrakerState``'s live
positions); G-code is read back as ``output_gcode`` receives it outside a
batch, and through ``GCodeManager``'s batch mode inside one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.daemon.service import (
    AutoPipetteService,
    SafetyOffError,
    TipBelowTravelHeightError,
)

DECK: dict[str, Any] = {
    "coordinates": [{"name": "spot", "x": 100, "y": 50, "z": 30}],
}

#: default_gantry.json's speed_z.
RAISE_TO_0 = ["G90\n", "G1 Z0.0 F12000.0\n"]


@pytest.fixture
def fake(service: AutoPipetteService) -> FakeMoonrakerState:
    state = service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    state.set_homed(True)
    return state


@pytest.fixture
def svc(service: AutoPipetteService, fake: FakeMoonrakerState) -> AutoPipetteService:
    service._autopipette.location_manager.apply_locations_data(DECK, source="d.json")
    return service


def set_travel_z(svc: AutoPipetteService, z: float) -> None:
    ap = svc._autopipette
    ap.gantry = ap.gantry.model_copy(update={"travel_z": z})


def sent(
    svc: AutoPipetteService, monkeypatch: pytest.MonkeyPatch, call: Callable[[], object]
) -> list[GCode]:
    out: list[GCode] = []

    def capture(gcode: list[GCode], *args: object, **kwargs: object) -> None:
        del args, kwargs
        out.extend(gcode)

    monkeypatch.setattr(svc, "output_gcode", capture)
    call()
    return [g for g in out if g.strip() and not g.startswith(";")]


def batch(svc: AutoPipetteService, *calls: Callable[[], object]) -> list[str]:
    svc.gcode_manager.start_batch()
    try:
        for call in calls:
            call()
    finally:
        gcode = svc.gcode_manager.end_batch()
    return [g for g in gcode if g.strip() and not g.startswith(";")]


def move_xy(svc: AutoPipetteService) -> Callable[[], object]:
    return lambda: svc.move(MoveArgs(x=10.0, y=20.0, z=None))


def jog(
    svc: AutoPipetteService, x: float = 0.0, z: float = 0.0
) -> Callable[[], object]:
    return lambda: svc.move_rel(MoveRelArgs(x=x, y=0.0, z=z, jog=True))


class TestMove:
    def test_raises_from_below_travel_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState, monkeypatch: Any
    ) -> None:
        fake.positions = {"Z": 50.0}

        gcode = sent(svc, monkeypatch, move_xy(svc))

        assert gcode[:2] == RAISE_TO_0
        assert gcode[2].startswith("G1 X10.0 Y20.0")

    def test_raises_at_unknown_z(
        self, svc: AutoPipetteService, monkeypatch: Any
    ) -> None:
        assert sent(svc, monkeypatch, move_xy(svc))[:2] == RAISE_TO_0

    def test_raises_only_to_travel_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState, monkeypatch: Any
    ) -> None:
        set_travel_z(svc, 10.0)
        fake.positions = {"Z": 50.0}

        assert sent(svc, monkeypatch, move_xy(svc))[:2] == [
            "G90\n",
            "G1 Z10.0 F12000.0\n",
        ]

    @pytest.mark.parametrize("z", [0.0, 10.0])
    def test_never_lowers(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: Any,
        z: float,
    ) -> None:
        set_travel_z(svc, 10.0)
        fake.positions = {"Z": z}

        assert sent(svc, monkeypatch, move_xy(svc))[0].startswith("G1 X10.0")

    def test_z_only_move_is_not_raised(
        self, svc: AutoPipetteService, monkeypatch: Any
    ) -> None:
        gcode = sent(svc, monkeypatch, lambda: svc.move(MoveArgs(None, None, 80.0)))

        assert gcode == ["G1 Z80.0 F12000.0\n"]


class TestMoveLoc:
    def test_raises_from_below_travel_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState, monkeypatch: Any
    ) -> None:
        fake.positions = {"Z": 50.0}

        gcode = sent(
            svc,
            monkeypatch,
            lambda: svc.move_loc(MoveLocArgs(name_loc="spot", row=None, col=None)),
        )

        assert gcode[:2] == RAISE_TO_0
        assert gcode[2].startswith("G1 X100")


class TestJog:
    """Issue #368: the kiosk's Go and location Go move at the jog speeds."""

    def test_move_jogs_the_raise_xy_and_z(
        self, svc: AutoPipetteService, monkeypatch: Any
    ) -> None:
        gcode = sent(
            svc, monkeypatch, lambda: svc.move(MoveArgs(10.0, 20.0, 30.0, jog=True))
        )

        assert gcode == [
            "G90\n",
            "G1 Z0.0 F1000.0\n",
            "G1 X10.0 Y20.0 F3000.0\n",
            "G1 Z30.0 F1000.0\n",
        ]

    def test_move_loc_jogs_the_raise_xy_and_z(
        self, svc: AutoPipetteService, monkeypatch: Any
    ) -> None:
        gcode = sent(
            svc,
            monkeypatch,
            lambda: svc.move_loc(
                MoveLocArgs(name_loc="spot", row=None, col=None, jog=True)
            ),
        )

        assert gcode == [
            "G90\n",
            "G1 Z0.0 F1000.0\n",
            "G1 X100.0 Y50.0 F3000.0\n",
            "G1 Z30.0 F1000.0\n",
        ]

    def test_without_jog_the_protocol_speeds_stay(
        self, svc: AutoPipetteService, monkeypatch: Any
    ) -> None:
        gantry = svc._autopipette.gantry
        gcode = sent(svc, monkeypatch, lambda: svc.move(MoveArgs(10.0, 20.0, 30.0)))

        assert gcode == [
            *RAISE_TO_0,
            f"G1 X10.0 Y20.0 F{gantry.speed_xy:.1f}\n",
            "G1 Z30.0 F12000.0\n",
        ]

    def test_tap_takes_a_jog_option(self) -> None:
        move = TAPCmdParsers.parser_move.parse_args(["1", "-", "-", "--jog"])
        loc = TAPCmdParsers.parser_move_loc.parse_args(["spot", "--jog"])

        assert args_from_namespace(MoveArgs, move).jog is True
        assert args_from_namespace(MoveLocArgs, loc).jog is True
        assert (
            args_from_namespace(
                MoveArgs, TAPCmdParsers.parser_move.parse_args(["1", "-", "-"])
            ).jog
            is False
        )


class TestInABatch:
    def test_first_move_raises_once_from_the_last_emitted_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        # Live Z is where the tip was before the protocol, so it isn't used.
        fake.positions = {"Z": 0.0}

        gcode = batch(svc, move_xy(svc), move_xy(svc))

        assert gcode[:2] == RAISE_TO_0
        assert gcode.count(RAISE_TO_0[1]) == 1

    def test_raises_again_after_a_descent(self, svc: AutoPipetteService) -> None:
        gcode = batch(
            svc,
            move_xy(svc),
            lambda: svc.move(MoveArgs(None, None, 80.0)),
            move_xy(svc),
        )

        assert gcode.count(RAISE_TO_0[1]) == 2

    def test_relative_z_moves_are_followed(self, svc: AutoPipetteService) -> None:
        gcode = batch(
            svc,
            move_xy(svc),
            jog(svc, z=5.0),
            jog(svc, z=-5.0),
            jog(svc, x=1.0),
        )

        assert gcode.count(RAISE_TO_0[1]) == 1

    @pytest.mark.parametrize("motors", ["z", "all"])
    def test_a_home_leaves_the_tip_at_z0(
        self, svc: AutoPipetteService, motors: str
    ) -> None:
        gcode = batch(svc, lambda: svc.home(HomeArgs(motors)), jog(svc, x=1.0))

        assert RAISE_TO_0[1] not in gcode


class TestMoveRel:
    def test_xy_jog_refused_below_travel_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"Z": 50.0}

        with pytest.raises(TipBelowTravelHeightError, match="Raise the tip first"):
            jog(svc, x=1.0)()

    def test_xy_jog_refused_at_unknown_z(self, svc: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="Raise the tip first"):
            jog(svc, x=1.0)()

    def test_xy_jog_allowed_at_travel_z(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"Z": 0.0}

        assert jog(svc, x=1.0)().ok  # type: ignore[union-attr]

    def test_z_jog_allowed_at_unknown_z(self, svc: AutoPipetteService) -> None:
        assert jog(svc, z=-1.0)().ok  # type: ignore[union-attr]


class TestToggle:
    def test_off_means_no_raise_and_no_refusal(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState, monkeypatch: Any
    ) -> None:
        fake.positions = {"Z": 50.0}

        assert svc.set_safety("xy_travel_height", enabled=False).ok

        assert sent(svc, monkeypatch, move_xy(svc))[0].startswith("G1 X10.0")
        jog(svc, x=1.0)()
        assert "xy_travel_height" in svc.status_dict()["safeties_off"]
        assert any("xy_travel_height" in h for h in svc._autopipette.get_header())

        assert svc.set_safety("xy_travel_height", enabled=True).ok
        with pytest.raises(ValueError, match="Raise the tip first"):
            jog(svc, x=1.0)()

    def test_start_run_refused_while_off(self, svc: AutoPipetteService) -> None:
        svc.set_safety("xy_travel_height", enabled=False)

        async def _go() -> None:
            with pytest.raises(SafetyOffError, match="xy_travel_height"):
                await svc.start_run("anything.pipette")

        asyncio.run(_go())


class TestValidate:
    def test_refused_xy_jog_is_an_error_finding_even_when_off(
        self,
        svc: AutoPipetteService,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
        (tmp_path / "jog.pipette").write_text("move_rel --x 5\n")
        svc.set_safety("xy_travel_height", enabled=False)

        result = svc.validate_protocol("jog.pipette")

        assert result.data is not None
        findings = result.data["findings"]
        assert [(f["line_number"], f["severity"]) for f in findings] == [(1, "error")]
        assert "Raise the tip first" in findings[0]["message"]


class TestSettings:
    def test_travel_z_is_a_setting(self, svc: AutoPipetteService) -> None:
        data = svc.settings().data
        assert data is not None
        fields = {f["key"]: f for f in data["gantry"]["fields"]}

        assert fields["travel_z"]["value"] == 0
