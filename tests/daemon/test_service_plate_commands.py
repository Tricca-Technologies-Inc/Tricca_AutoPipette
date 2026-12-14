"""Plate commands: ``plate_move``, ``plates_out``, ``plates`` (issue #143, TAP-4).

Klipper is faked at the Moonraker boundary (``FakeMoonrakerState``: axis
config, homed plates, live axis positions); G-code is read back through
``GCodeManager``'s batch mode, the same buffer a protocol run uploads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import (
    HomeArgs,
    PlateMoveArgs,
    TAPCmdParsers,
    args_from_namespace,
)
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_exceptions import NotHomedError
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    PipetteAxis,
    PlateAxis,
)
from tricca_autopipette.daemon.service import AutoPipetteService

GOLDEN = (
    Path(__file__).parents[1] / "fixtures" / "gcode" / "plate_commands_emission.gcode"
)

AXES = AxisConfig(
    plates=(
        PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),
        PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),
    ),
    z_safe=0.0,
    park_tol=0.1,
)

DECK: dict[str, Any] = {
    "drawers": {
        "plate2": {
            "stops": {"work_a": 0, "work_b": 120, "cover": 300, "load": 350},
            "pipetting": ["work_a", "work_b"],
            "opens": "right",
        },
    },
    "plates": [
        {
            "name": "sample_plate",
            "type": "array",
            "x": 100,
            "y": 10,
            "z": 5,
            "dip_top": 5,
            "num_row": 1,
            "num_col": 4,
            "spacing_col": 9,
            "drawer": "plate2",
            "stop": "work_b",
        },
    ],
}


@pytest.fixture
def fake(service: AutoPipetteService) -> FakeMoonrakerState:
    state = service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    return state


@pytest.fixture
def svc(service: AutoPipetteService, fake: FakeMoonrakerState) -> AutoPipetteService:
    # Plates configured, gantry and every plate homed, drawers block loaded.
    fake.axis_config = AXES  # type: ignore[misc]
    fake.set_homed(True)
    fake.homed_plates = {"plate1", "plate2"}
    lm = service._autopipette.location_manager
    lm.set_axis_config(AXES)
    lm.apply_locations_data(DECK, source="deck.json")
    return service


def emitted(service: AutoPipetteService, call: Callable[[], object]) -> list[GCode]:
    service.gcode_manager.start_batch()
    try:
        call()
    finally:
        gcode = service.gcode_manager.end_batch()
    return [g for g in gcode if g.strip() and not g.startswith(";")]


def move(
    plate: str, target: str, speed: float | None = None, *, rel: bool = False
) -> PlateMoveArgs:
    return PlateMoveArgs(plate=plate, target=target, speed=speed, rel=rel)


def model(service: AutoPipetteService) -> dict[str, float]:
    return service._autopipette.location_manager.drawer_positions


#: The raise a plate move starts with unless Z is known to be at or above
#: z_safe (owner decision D49): absolute mode, then z_safe at the gantry's Z
#: speed (default_gantry.json's speed_z).
RAISE = ["G90\n", "G1 Z0.0 F12000.0\n"]


def interactive(
    service: AutoPipetteService,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[], object],
) -> list[GCode]:
    # What a command uploads outside a batch (a tap/kiosk command).
    sent: list[GCode] = []

    def capture(gcode: list[GCode], *args: object, **kwargs: object) -> None:
        del args, kwargs
        sent.extend(gcode)

    monkeypatch.setattr(service, "output_gcode", capture)
    call()
    return [g for g in sent if g.strip() and not g.startswith(";")]


class TestPlateMove:
    def test_to_a_named_stop(self, svc: AutoPipetteService) -> None:
        gcode = emitted(svc, lambda: svc.plate_move(move("plate2", "work_b")))
        assert gcode == [*RAISE, "PLATE_MOVE PLATE=plate2 POS=120.0\n"]

    def test_to_raw_mm_with_speed(self, svc: AutoPipetteService) -> None:
        gcode = emitted(svc, lambda: svc.plate_move(move("plate1", "42.5", 25)))
        assert gcode == [*RAISE, "PLATE_MOVE PLATE=plate1 POS=42.5 SPEED=25\n"]

    @pytest.mark.parametrize("target", ["V", "v", "PLATE2"])
    def test_axis_letter_and_name_are_case_insensitive(
        self, svc: AutoPipetteService, target: str
    ) -> None:
        gcode = emitted(svc, lambda: svc.plate_move(move(target, "load")))
        assert gcode == [*RAISE, "PLATE_MOVE PLATE=plate2 POS=350.0\n"]

    def test_updates_the_drawer_model(self, svc: AutoPipetteService) -> None:
        emitted(svc, lambda: svc.plate_move(move("plate2", "cover")))
        assert model(svc) == {"plate2": 300.0}

    @pytest.mark.parametrize(
        ("plate", "target", "match"),
        [
            ("plate9", "0", r"Unknown plate 'plate9'.*plate1 \(U\), plate2 \(V\)"),
            ("plate2", "lid", r"Unknown stop 'lid'.*cover, load, work_a, work_b"),
            ("plate1", "load", r"plate1 has no named stops"),
            ("plate2", "350.5", r"outside .*0 to 350"),
            ("plate2", "-1", r"outside .*0 to 350"),
            ("plate2", "nan", r"outside|not a number"),
        ],
    )
    def test_bad_input_refused_before_any_gcode(
        self, svc: AutoPipetteService, plate: str, target: str, match: str
    ) -> None:
        gcode: list[GCode] = []
        with pytest.raises(ValueError, match=match):
            gcode = emitted(svc, lambda: svc.plate_move(move(plate, target)))
        assert gcode == []
        assert "plate2" not in model(svc)

    @pytest.mark.parametrize("speed", [0, -5, float("inf")])
    def test_bad_speed_refused(self, svc: AutoPipetteService, speed: float) -> None:
        with pytest.raises(ValueError, match="speed"):
            svc.plate_move(move("plate2", "load", speed))

    def test_refused_when_the_plate_is_not_homed(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.homed_plates = {"plate1"}
        with pytest.raises(NotHomedError, match="plate2 not homed"):
            svc.plate_move(move("plate2", "load"))
        assert "plate2" not in model(svc)

    def test_not_configured(self, service: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="No plates configured"):
            service.plate_move(move("plate1", "0"))


class TestRelativePlateMove:
    """``plate_move <plate> <mm> --rel`` (issue #215): the kiosk's plate jog."""

    def test_offsets_the_live_position_at_the_gantry_jog_speed(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # default_gantry.json has no plate_jog_speed: the model default,
        # 600 mm/min, goes out as SPEED= in mm/s.
        fake.positions = {"V": 120.0}
        gcode = interactive(
            svc, monkeypatch, lambda: svc.plate_move(move("V", "-10", rel=True))
        )
        assert gcode == [*RAISE, "PLATE_MOVE PLATE=plate2 POS=110.0 SPEED=10.0\n"]

    def test_an_explicit_speed_wins(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.positions = {"V": 120.0}
        gcode = interactive(
            svc, monkeypatch, lambda: svc.plate_move(move("V", "0.1", 5, rel=True))
        )
        assert gcode[-1] == "PLATE_MOVE PLATE=plate2 POS=120.1 SPEED=5\n"

    def test_in_a_batch_offsets_the_drawer_model_not_live_position(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"V": 120.0}
        gcode = emitted(
            svc,
            lambda: (
                svc.plate_move(move("plate2", "cover")),
                svc.plate_move(move("plate2", "25", rel=True)),
            ),
        )
        assert gcode[-1] == "PLATE_MOVE PLATE=plate2 POS=325.0 SPEED=10.0\n"

    @pytest.mark.parametrize(("live", "offset"), [(345.0, "10"), (5.0, "-10")])
    def test_out_of_range_target_refused_not_clamped(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
        live: float,
        offset: str,
    ) -> None:
        fake.positions = {"V": live}
        gcode: list[GCode] = []
        with pytest.raises(ValueError, match=r"outside .*0 to 350"):
            gcode = interactive(
                svc, monkeypatch, lambda: svc.plate_move(move("V", offset, rel=True))
            )
        assert gcode == []

    def test_unknown_position_refused(
        self, svc: AutoPipetteService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(ValueError, match="position is unknown"):
            interactive(
                svc, monkeypatch, lambda: svc.plate_move(move("V", "1", rel=True))
            )

    def test_a_stop_name_is_not_an_offset(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"V": 120.0}
        with pytest.raises(ValueError, match="offset in mm"):
            svc.plate_move(move("V", "load", rel=True))

    def test_refused_when_the_plate_is_not_homed(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"V": 120.0}
        fake.homed_plates = {"plate1"}
        with pytest.raises(NotHomedError, match="plate2 not homed"):
            svc.plate_move(move("V", "1", rel=True))

    def test_tap_parser_takes_a_negative_offset(self) -> None:
        ns = TAPCmdParsers.parser_plate_move.parse_args(["plate2", "-10", "--rel"])
        assert args_from_namespace(PlateMoveArgs, ns) == move("plate2", "-10", rel=True)


class TestPlatesIn:
    def test_emits_plates_out_and_models_every_plate_in(
        self, svc: AutoPipetteService
    ) -> None:
        gcode = emitted(svc, svc.plates_out)
        assert gcode == [*RAISE, "PLATES_OUT\n"]
        assert model(svc) == {"plate1": 0.0, "plate2": 0.0}

    def test_needs_every_plate_homed(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.homed_plates = {"plate2"}
        with pytest.raises(NotHomedError, match="plate1 not homed"):
            svc.plates_out()

    def test_not_configured(self, service: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="No plates configured"):
            service.plates_out()


class TestRaisesTheTipFirst:
    """D49: a plate move raises the tip to z_safe unless Z is known safe."""

    @pytest.mark.parametrize("command", ["plate_move", "plates_out"])
    def test_skipped_when_live_z_is_already_safe(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
        command: str,
    ) -> None:
        fake.positions = {"Z": 0.0}
        gcode = interactive(
            svc,
            monkeypatch,
            (lambda: svc.plate_move(move("plate2", "load")))
            if command == "plate_move"
            else svc.plates_out,
        )
        assert gcode[-1].startswith(("PLATE_MOVE", "PLATES_OUT"))
        assert not any(g.startswith(("G1", "G90")) for g in gcode)

    def test_raised_when_live_z_is_below_z_safe(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.positions = {"Z": 5.0}
        gcode = interactive(svc, monkeypatch, svc.plates_out)
        assert gcode == [*RAISE, "PLATES_OUT\n"]

    def test_raised_to_the_configured_z_safe(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.axis_config = replace(AXES, z_safe=2.5)  # type: ignore[misc]
        fake.positions = {"Z": 7.0}
        gcode = interactive(svc, monkeypatch, svc.plates_out)
        assert gcode == ["G90\n", "G1 Z2.5 F12000.0\n", "PLATES_OUT\n"]

    def test_never_lowers_a_tip_already_above_z_safe(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.axis_config = replace(AXES, z_safe=2.5)  # type: ignore[misc]
        fake.positions = {"Z": 1.0}
        gcode = interactive(svc, monkeypatch, svc.plates_out)
        assert gcode == ["PLATES_OUT\n"]

    def test_raised_to_z0_when_z_safe_is_unknown(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.axis_config = replace(AXES, z_safe=None)  # type: ignore[misc]
        fake.positions = {"Z": 7.0}
        gcode = interactive(svc, monkeypatch, svc.plates_out)
        assert gcode == [*RAISE, "PLATES_OUT\n"]

    def test_raised_when_live_z_is_unknown(
        self, svc: AutoPipetteService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gcode = interactive(svc, monkeypatch, svc.plates_out)
        assert gcode == [*RAISE, "PLATES_OUT\n"]

    def test_always_raised_in_a_batch(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        # Live Z is where the tip was before the protocol, not where its
        # earlier lines leave it.
        fake.positions = {"Z": 0.0}
        assert emitted(svc, svc.plates_out) == [*RAISE, "PLATES_OUT\n"]

    def test_refused_before_raising_when_z_is_not_homed(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.set_homed(False)
        gcode: list[GCode] = []
        with pytest.raises(NotHomedError, match="Z not homed"):
            gcode = emitted(svc, svc.plates_out)
        assert gcode == []


class TestHomingUpdatesTheModel:
    @pytest.mark.parametrize(
        ("motors", "expected"),
        [("plates", {"plate1": 0.0, "plate2": 0.0}), ("v", {"plate2": 0.0})],
    )
    def test_plate_homing_leaves_plates_out(
        self, svc: AutoPipetteService, motors: str, expected: dict[str, float]
    ) -> None:
        emitted(svc, lambda: svc.home(HomeArgs(motors)))
        assert model(svc) == expected

    @pytest.mark.parametrize("motors", ["all", None])
    def test_full_home_homes_the_plates_too(
        self, svc: AutoPipetteService, motors: str | None
    ) -> None:
        emitted(svc, svc.init if motors is None else lambda: svc.home(HomeArgs(motors)))
        assert model(svc) == {"plate1": 0.0, "plate2": 0.0}

    def test_no_plates_leaves_the_model_alone(
        self, service: AutoPipetteService
    ) -> None:
        emitted(service, service.init)
        assert model(service) == {}


class TestLivePositions:
    def test_only_homed_plates_with_a_live_position_count(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"U": 350.0, "V": 120.0}
        fake.homed_plates = {"plate2"}
        assert svc._live_drawer_positions() == {"plate2": 120.0}

    def test_dispatch_seeds_the_model_so_a_linked_location_is_usable(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.positions = {"V": 120.0}
        svc._seed_drawer_model()
        svc._autopipette.location_manager.check_drawer("sample_plate")


class TestPlatesStatus:
    def test_reports_each_plate(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.homed_plates = {"plate2"}
        fake.positions = {"U": 200.0, "V": 120.05}

        result = svc.plates()

        assert result.ok
        assert result.data == {
            "plates": [
                {
                    "name": "plate1",
                    "letter": "U",
                    "homed": False,
                    "position": 200.0,
                    "stop": None,
                    "tip_safe": False,
                    "position_min": 0.0,
                    "position_max": 350.0,
                    "opens": None,
                    "stops": {},
                },
                {
                    "name": "plate2",
                    "letter": "V",
                    "homed": True,
                    "position": 120.05,
                    "stop": "work_b",
                    "tip_safe": True,
                    "position_min": 0.0,
                    "position_max": 350.0,
                    "opens": "right",
                    "stops": {
                        "work_a": 0.0,
                        "work_b": 120.0,
                        "cover": 300.0,
                        "load": 350.0,
                    },
                },
            ],
            "plunger": None,
            "shake": {
                "available": False,
                "limit_velocity": None,
                "limit_accel": None,
            },
        }

    def test_reports_each_plates_travel(self, svc: AutoPipetteService) -> None:
        # Issue #308: the kiosk checks a typed plate target against these
        # before sending anything.
        data = svc.plates().data
        assert data is not None

        assert [(p["position_min"], p["position_max"]) for p in data["plates"]] == [
            (0.0, 350.0),
            (0.0, 350.0),
        ]

    @pytest.mark.parametrize(("pos", "stop"), [(0.0, "out"), (350.0, "in")])
    def test_ends_of_travel_read_out_and_in_without_a_named_stop(
        self, svc: AutoPipetteService, fake: FakeMoonrakerState, pos: float, stop: str
    ) -> None:
        fake.positions = {"U": pos}
        data = svc.plates().data
        assert data is not None
        assert data["plates"][0]["stop"] == stop
        assert data["plates"][0]["tip_safe"] is True

    def test_not_configured(self, service: AutoPipetteService) -> None:
        result = service.plates()
        assert not result.ok
        assert "No plates configured" in result.message

    def test_no_plunger_without_a_p_axis(self, svc: AutoPipetteService) -> None:
        data = svc.plates().data
        assert data is not None
        assert data["plunger"] is None

    @pytest.mark.parametrize(("homed", "position"), [(True, -12.4), (False, None)])
    def test_reports_the_plunger(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        homed: bool,
        position: float | None,
    ) -> None:
        # Issue #372: an unhomed plunger's position is unknown, not stale.
        fake.axis_config = replace(AXES, pipette=PipetteAxis("P", 2, -68.0, 0.0))  # type: ignore[misc]
        fake.plunger_homed = homed
        fake.positions = {"P": -12.4}

        data = svc.plates().data

        assert data is not None
        assert data["plunger"] == {
            "letter": "P",
            "stage": 2,
            "homed": homed,
            "position": position,
            "position_min": -68.0,
            "position_max": 0.0,
        }

    def test_a_plunger_without_plates_still_reports(
        self, service: AutoPipetteService, fake: FakeMoonrakerState
    ) -> None:
        fake.axis_config = AxisConfig(pipette=PipetteAxis("P", 2, -68.0, 0.0))  # type: ignore[misc]

        result = service.plates()

        assert result.ok
        assert result.data is not None
        assert result.data["plates"] == []
        assert result.data["plunger"]["letter"] == "P"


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

    def test_plate_lines_dispatch_and_feed_the_drawer_model(
        self, svc: AutoPipetteService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._protocol(
            tmp_path,
            monkeypatch,
            "plates_out\nplate_move V work_b --speed 30\nmove_loc sample_plate\n",
        )
        # move_loc would raise DrawerNotAtStopError had plate_move not
        # updated the compile-time model.
        svc._run_protocol_sync("p.pipette")

    def test_a_refused_plate_line_aborts_the_batch(
        self, svc: AutoPipetteService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._protocol(tmp_path, monkeypatch, "plate_move plate2 lid\n")
        with pytest.raises(ValueError, match="Unknown stop"):
            svc._run_protocol_sync("p.pipette")

    def test_validate_follows_the_model_on_an_unhomed_machine(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.set_homed(False)
        fake.homed_plates = set()
        self._protocol(
            tmp_path,
            monkeypatch,
            "plate_move plate2 load\nmove_loc sample_plate\n"
            "plate_move plate2 work_b\nmove_loc sample_plate\n",
        )

        data = svc.validate_protocol("p.pipette").data
        assert data is not None
        errors = [f for f in data["findings"] if f["severity"] == "error"]

        assert [f["line_number"] for f in errors] == [2]
        assert "at 350 mm" in errors[0]["message"]

    def test_a_relative_line_follows_the_model_and_validate_reports_overtravel(
        self,
        svc: AutoPipetteService,
        fake: FakeMoonrakerState,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake.set_homed(False)
        fake.homed_plates = set()
        self._protocol(
            tmp_path,
            monkeypatch,
            "plate_move plate2 cover\nplate_move plate2 -180 --rel\n"
            "move_loc sample_plate\nplate_move plate2 300 --rel\n",
        )

        data = svc.validate_protocol("p.pipette").data
        assert data is not None
        errors = [f for f in data["findings"] if f["severity"] == "error"]

        # 300 - 180 = 120 (work_b), so move_loc is fine; +300 overtravels.
        assert [f["line_number"] for f in errors] == [4]
        assert "outside" in errors[0]["message"]


def test_plate_emissions_match_the_golden_file(svc: AutoPipetteService) -> None:
    """Every plate-command emission, byte for byte (issue #143).

    The golden was written by hand from the Klipper <-> tapd contract
    (umbrella §6.3; ``plate-macros.cfg``'s ``PLATE_MOVE``/``PLATES_OUT``
    parameters), not captured from the code.
    """
    gcode = emitted(
        svc,
        lambda: (
            svc.plate_move(move("plate2", "work_b")),
            svc.plate_move(move("plate2", "load", 50)),
            svc.plate_move(move("U", "12.5")),
            svc.plate_move(move("plate1", "0", 25.5)),
            svc.plate_move(move("plate1", "10", rel=True)),
            svc.plate_move(move("U", "-2.5", 5, rel=True)),
            svc.plates_out(),
        ),
    )
    assert "".join(gcode) == GOLDEN.read_text(encoding="utf-8")
