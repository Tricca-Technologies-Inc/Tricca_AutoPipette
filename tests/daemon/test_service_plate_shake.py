"""``plate_shake``: mix by moving a drawer in a sinusoid (issue #379).

Klipper is faked at the Moonraker boundary (``FakeMoonrakerState``); G-code
is read back through ``GCodeManager``'s batch mode, or captured from
``output_gcode`` for a command run outside a protocol.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import (
    PlateMoveArgs,
    PlateShakeArgs,
    TAPCmdParsers,
    args_from_namespace,
)
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_exceptions import NotHomedError
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis
from tricca_autopipette.daemon.service import AutoPipetteService

GOLDEN = Path(__file__).parents[1] / "fixtures" / "gcode" / "plate_shake_emission.gcode"

#: nick's plates: 0..407 mm travel, 50 mm/s and 500 mm/s² (_PLATE_CFG).
AXES = AxisConfig(
    plates=(PlateAxis("plate1", "U", 0.0, 407.0, (0.0, 407.0)),),
    z_safe=0.0,
    park_tol=0.1,
    limit_velocity=50.0,
    limit_accel=500.0,
    plate_shake=True,
)

RAISE = ["G90\n", "G1 Z0.0 F12000.0\n"]
SHAKE = "PLATE_SHAKE PLATE=plate1 FREQ=1.0 RADIUS=5.0\n"


@pytest.fixture
def fake(service: AutoPipetteService) -> FakeMoonrakerState:
    state = service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    state.axis_config = AXES  # type: ignore[misc]
    state.set_homed(True)
    state.homed_plates = {"plate1"}
    state.positions = {"U": 100.0, "Z": 0.0}
    return state


@pytest.fixture
def svc(service: AutoPipetteService, fake: FakeMoonrakerState) -> AutoPipetteService:
    del fake
    service._autopipette.location_manager.set_axis_config(AXES)
    return service


def shake(
    freq: float = 1.0,
    radius: float = 5.0,
    seconds: float | None = 3,
    minutes: float | None = None,
    plate: str = "plate1",
) -> PlateShakeArgs:
    return PlateShakeArgs(plate, freq, radius, seconds, minutes)


def emitted(service: AutoPipetteService, call: Callable[[], object]) -> list[GCode]:
    service.gcode_manager.start_batch()
    try:
        call()
    finally:
        gcode = service.gcode_manager.end_batch()
    return [g for g in gcode if g.strip() and not g.startswith(";")]


def interactive(
    service: AutoPipetteService,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[], object],
) -> list[GCode]:
    sent: list[GCode] = []

    def capture(gcode: list[GCode], *args: object, **kwargs: object) -> None:
        del args, kwargs
        sent.extend(gcode)

    monkeypatch.setattr(service, "output_gcode", capture)
    call()
    return [g for g in sent if g.strip() and not g.startswith(";")]


class TestEmission:
    def test_moves_to_the_middle_shakes_each_cycle_and_moves_back(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.positions["Z"] = 5.0  # below z_safe: raised first
        gcode = interactive(svc, monkeypatch, lambda: svc.plate_shake(shake()))
        assert gcode == [
            *RAISE,
            "PLATE_MOVE PLATE=plate1 POS=203.5\n",
            SHAKE,
            SHAKE,
            SHAKE,
            "PLATE_MOVE PLATE=plate1 POS=100.0\n",
        ]

    @pytest.mark.parametrize(
        ("freq", "seconds", "minutes", "cycles"),
        [
            (0.5, 3, 0.05, 3),  # seconds and minutes add up: 6 s
            (1.0, None, 0.1, 6),
            (1.0, 2.6, None, 3),  # rounded to whole cycles
            (1.0, 0.1, None, 1),  # at least one
        ],
    )
    def test_cycle_count(
        self,
        svc: AutoPipetteService,
        freq: float,
        seconds: float | None,
        minutes: float | None,
        cycles: int,
    ) -> None:
        svc._seed_drawer_model()  # as a protocol run does
        gcode = emitted(svc, lambda: svc.plate_shake(shake(freq, 2, seconds, minutes)))
        assert sum(g.startswith("PLATE_SHAKE") for g in gcode) == cycles

    def test_axis_letter_works_and_the_model_ends_where_it_started(
        self, svc: AutoPipetteService
    ) -> None:
        emitted(
            svc,
            lambda: (
                svc.plate_move(PlateMoveArgs("plate1", "42", None)),
                svc.plate_shake(shake(plate="u")),
            ),
        )
        assert svc._autopipette.location_manager.drawer_positions == {"plate1": 42.0}


class TestRefusals:
    @pytest.mark.parametrize(
        ("args", "match"),
        [
            (shake(seconds=None), "--seconds or --minutes"),
            (shake(seconds=0, minutes=0), "--seconds or --minutes"),
            (shake(seconds=-1), "--seconds or --minutes"),
            (shake(freq=0), "frequency"),
            (shake(radius=-1), "radius"),
            # 203.5 + 210 is past 407.
            (shake(radius=210), r"outside plate1's travel.*at most 203\.5 mm"),
            # 2π·1·10 = 62.8 mm/s > 50; max 50/(2π·10) = 0.796, shown 0.79
            # (rounded down, so the shown frequency passes).
            (shake(radius=10), r"peak speed 62\.8 mm/s.*50.*0\.79 Hz"),
            # 4π²·9·2 = 711 mm/s² > 500; max √(500/(4π²·2)) = 2.516, shown 2.51.
            (shake(freq=3, radius=2), r"peak acceleration 711 mm/s².*500.*2\.51 Hz"),
            (shake(plate="plate9"), "Unknown plate"),
        ],
    )
    def test_refused_before_any_gcode(
        self, svc: AutoPipetteService, args: PlateShakeArgs, match: str
    ) -> None:
        gcode: list[GCode] = []
        with pytest.raises(ValueError, match=match):
            gcode = emitted(svc, lambda: svc.plate_shake(args))
        assert gcode == []

    def test_not_available_without_klippers_macro(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.axis_config = replace(AXES, plate_shake=False)  # type: ignore[misc]
        with pytest.raises(ValueError, match="not available"):
            svc.plate_shake(shake())

    def test_refused_when_the_plate_is_not_homed(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.homed_plates = set()
        with pytest.raises(NotHomedError, match="plate1 not homed"):
            svc.plate_shake(shake())

    def test_refused_when_the_position_is_unknown(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.positions = {}
        with pytest.raises(ValueError, match="position is unknown"):
            interactive(svc, monkeypatch, lambda: svc.plate_shake(shake()))


def test_tap_parser() -> None:
    ns = TAPCmdParsers.parser_plate_shake.parse_args([
        "plate1",
        "--freq",
        "1",
        "--radius",
        "5",
        "--minutes",
        "1",
        "--seconds",
        "30",
    ])
    assert args_from_namespace(PlateShakeArgs, ns) == shake(1, 5, 30, 1)


class TestProtocolFile:
    def _protocol(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        protocol = tmp_path / "p.pipette"
        protocol.write_text(text)

        def resolve(category: str, name: str) -> Path:
            del category, name
            return protocol

        monkeypatch.setattr(
            "tricca_autopipette.daemon.service.LocalConfigRoots.resolve", resolve
        )

    def test_the_issue_example_validates_clean(
        self, svc: AutoPipetteService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._protocol(
            tmp_path,
            monkeypatch,
            "plate_shake plate1 --freq 1 --radius 5 --seconds 30\n",
        )
        data = svc.validate_protocol("p.pipette").data
        assert data is not None
        assert [f for f in data["findings"] if f["severity"] != "info"] == []

    def test_validate_reports_a_refused_shake_as_an_error(
        self, svc: AutoPipetteService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._protocol(
            tmp_path,
            monkeypatch,
            "plate_shake plate1 --freq 3 --radius 5 --seconds 30\n",
        )
        data = svc.validate_protocol("p.pipette").data
        assert data is not None
        errors = [f for f in data["findings"] if f["severity"] == "error"]
        assert [f["line_number"] for f in errors] == [1]
        assert "Hz" in errors[0]["message"]


def test_shake_emission_matches_the_golden_file(svc: AutoPipetteService) -> None:
    """The whole emission, byte for byte, in a protocol (drawer model).

    Hand-written from the contract: raise, PLATE_MOVE to the middle of
    travel ((0 + 407) / 2), one PLATE_SHAKE per cycle (round(5 s x 0.6 Hz)
    = 3), PLATE_MOVE back to where the drawer was.
    """
    gcode = emitted(
        svc,
        lambda: (
            svc.plate_move(PlateMoveArgs("plate1", "12.5", None)),
            svc.plate_shake(shake(0.6, 4, 5)),
        ),
    )
    assert "".join(gcode) == GOLDEN.read_text(encoding="utf-8")


@pytest.mark.parametrize("available", [True, False])
def test_plates_reports_whether_shake_is_available_and_the_limits(
    svc: AutoPipetteService, fake: FakeMoonrakerState, available: bool
) -> None:
    # The kiosk's Shake card checks against these and hides without the macro.
    fake.axis_config = replace(AXES, plate_shake=available)  # type: ignore[misc]
    data = svc.plates().data
    assert data is not None
    assert data["shake"] == {
        "available": available,
        "limit_velocity": 50.0,
        "limit_accel": 500.0,
    }
