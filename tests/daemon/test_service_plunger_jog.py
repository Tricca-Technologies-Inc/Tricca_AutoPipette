"""Plunger jog by volume (issue #377): ``AutoPipetteService.plunger_jog``.

A manual control and a protocol line: a signed volume (positive aspirates,
negative dispenses) moves the plunger by the active curve's travel for it,
at the current position. Klipper's axis config, plunger homed state and
reported P are faked at the Moonraker boundary (``FakeMoonrakerState``); the
G-code a command would upload is captured at ``output_gcode``.
"""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import PlungerJogArgs
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.core.pipette_exceptions import NotHomedError
from tricca_autopipette.core.pipette_models import TipState
from tricca_autopipette.core.volume_converter import VolumeConverter
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PipetteAxis
from tricca_autopipette.daemon.service import (
    AutoPipetteService,
    RunAlreadyActiveError,
    RunStatus,
)

GOLDEN = Path(__file__).parents[1] / "fixtures" / "gcode" / "plunger_jog_emission.gcode"

STAGE2 = AxisConfig(pipette=PipetteAxis("P", 2, -60.0, 0.0))
STAGE1 = AxisConfig(pipette=PipetteAxis("P", 1, None, None))


def _fake(service: AutoPipetteService) -> FakeMoonrakerState:
    state = service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    return state


@pytest.fixture
def stage2(service: AutoPipetteService) -> AutoPipetteService:
    """A stage-2 service, plunger homed at -10 mm, 0.5 mm/μL curve.

    Returns:
        ``service``. The gantry is left unhomed: a plunger jog doesn't move
        it.
    """
    ap = service._autopipette
    ap.volume_converter = VolumeConverter([0.0, 100.0], [0.0, 50.0])
    ap.syringe.speed_aspirate = 20.0
    ap.syringe.speed_dispense = 40.0
    fake = _fake(service)
    fake.axis_config = STAGE2  # type: ignore[misc]
    fake.plunger_homed = True
    fake.positions = {"P": -10.0}
    return service


@pytest.fixture
def sent(stage2: AutoPipetteService, monkeypatch: pytest.MonkeyPatch) -> list[GCode]:
    """``stage2``, with what each command would upload captured as it is sent.

    Returns:
        The captured G-code.
    """
    service = stage2
    captured: list[GCode] = []

    def capture(gcode: list[GCode], *args: object, **kwargs: object) -> None:
        del args, kwargs
        captured.extend(gcode)

    monkeypatch.setattr(service, "output_gcode", capture)
    return captured


def _moves(gcode: list[GCode]) -> list[str]:
    return [g for g in gcode if g.startswith("G1 ")]


class TestStage2:
    def test_a_positive_volume_aspirates_at_the_aspirate_speed(
        self, service: AutoPipetteService, sent: list[GCode]
    ) -> None:
        result = service.plunger_jog(PlungerJogArgs(20.0))

        assert result.ok
        # 20 μL = 10 mm, aspiration negative (D26): -10 -> -20.
        assert _moves(sent) == ["G1 P-20.0 F1200.0\n"]

    def test_a_negative_volume_dispenses_at_the_dispense_speed(
        self, service: AutoPipetteService, sent: list[GCode]
    ) -> None:
        service.plunger_jog(PlungerJogArgs(-10.0))

        assert _moves(sent) == ["G1 P-5.0 F2400.0\n"]

    def test_a_target_past_the_limit_is_refused_not_clamped(
        self, service: AutoPipetteService, sent: list[GCode]
    ) -> None:
        _fake(service).positions = {"P": -55.0}

        with pytest.raises(ValueError, match="outside"):
            service.plunger_jog(PlungerJogArgs(20.0))
        assert sent == []
        assert service._autopipette.get_gcode() == []

    def test_an_unhomed_plunger_is_refused(
        self, service: AutoPipetteService, sent: list[GCode]
    ) -> None:
        _fake(service).plunger_homed = False

        with pytest.raises(NotHomedError, match="Plunger not homed"):
            service.plunger_jog(PlungerJogArgs(5.0))
        assert sent == []


class TestStage1:
    def test_moves_relative_with_manual_stepper(
        self, service: AutoPipetteService, sent: list[GCode]
    ) -> None:
        _fake(service).axis_config = STAGE1  # type: ignore[misc]

        service.plunger_jog(PlungerJogArgs(20.0))

        assert any(g.startswith("MANUAL_STEPPER") and "MOVE=" in g for g in sent)
        assert _moves(sent) == []


@pytest.mark.parametrize("volume", [0.0, math.nan, math.inf])
def test_a_zero_or_non_finite_volume_is_refused(
    service: AutoPipetteService, sent: list[GCode], volume: float
) -> None:
    with pytest.raises(ValueError, match="volume"):
        service.plunger_jog(PlungerJogArgs(volume))
    assert sent == []


def test_refused_during_a_run(service: AutoPipetteService, sent: list[GCode]) -> None:
    service.client = object()  # type: ignore[assignment]
    service._current = RunStatus(status="running", filename="a.pipette")

    with pytest.raises(RunAlreadyActiveError):
        service.plunger_jog(PlungerJogArgs(5.0))
    assert sent == []


def test_the_tips_contents_are_unknown_afterwards(
    service: AutoPipetteService, sent: list[GCode]
) -> None:
    # tapd doesn't know whether the tip was in liquid: like after a restart.
    state = service._autopipette.state
    state.tip_state = TipState.ATTACHED
    state.has_liquid, state.liquid_ul = True, 50.0
    state.pre_air_gap_ul = state.post_air_gap_ul = 5.0

    service.plunger_jog(PlungerJogArgs(-5.0))

    assert state.has_liquid is True
    assert (state.liquid_ul, state.pre_air_gap_ul, state.post_air_gap_ul) == (
        0.0,
        0.0,
        0.0,
    )
    assert _fake(service).saved_states[-1][1] is True  # persisted


class TestProtocolLines:
    """``plunger_jog`` as a ``.pipette`` line (owner decision on #377)."""

    @pytest.fixture(autouse=True)
    def _protocols_in_tmp(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)

    @staticmethod
    def _write(tmp_path: Path, *lines: str) -> str:
        (tmp_path / "p.pipette").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return "p.pipette"

    def _run(
        self, service: AutoPipetteService, tmp_path: Path, *lines: str
    ) -> list[str]:
        manager = service.gcode_manager
        with patch.object(
            manager, "write_gcode_file", wraps=manager.write_gcode_file
        ) as spy:
            service._run_protocol_sync(self._write(tmp_path, *lines))
        return [g.rstrip("\n") for g in spy.call_args.args[0]]

    def test_stage2_lines_chain_on_the_compile_time_model(
        self, service: AutoPipetteService, stage2: AutoPipetteService, tmp_path: Path
    ) -> None:
        gcode = self._run(service, tmp_path, "plunger_jog 20", "plunger_jog -10")

        # From Klipper's -10: aspirate 10 mm to -20, then dispense 5 mm to -15.
        assert [g for g in gcode if g.startswith("G1 P")] == [
            "G1 P-20.0 F1200.0",
            "G1 P-15.0 F2400.0",
        ]
        state = service._autopipette.state
        assert (state.has_liquid, state.liquid_ul) == (True, 0.0)
        assert _fake(service).saved_states[-1][1] is True  # flushed on success

    def test_stage1_lines_are_relative_manual_stepper_moves(
        self, service: AutoPipetteService, stage2: AutoPipetteService, tmp_path: Path
    ) -> None:
        _fake(service).axis_config = STAGE1  # type: ignore[misc]

        gcode = self._run(service, tmp_path, "plunger_jog 20", "plunger_jog -10")

        moves = [g for g in gcode if "MOVE=" in g]
        assert [g.split(" SPEED=")[1].split()[0] for g in moves] == ["20.0", "40.0"]
        assert not any(g.startswith("G1 P") for g in gcode)

    def test_validate_reports_a_jog_past_the_limit_on_an_unhomed_machine(
        self, service: AutoPipetteService, stage2: AutoPipetteService, tmp_path: Path
    ) -> None:
        # A dry run reads an unhomed plunger as 0: 20 μL = -10, 200 μL = -110.
        _fake(service).plunger_homed = False

        data = service.validate_protocol(
            self._write(tmp_path, "plunger_jog 20", "plunger_jog 200")
        ).data
        assert data is not None

        errors = [f for f in data["findings"] if f["severity"] == "error"]
        assert [f["line_number"] for f in errors] == [2]
        assert "outside" in errors[0]["message"]

    def test_validate_and_a_failed_run_leave_the_tip_state_alone(
        self, service: AutoPipetteService, stage2: AutoPipetteService, tmp_path: Path
    ) -> None:
        state = service._autopipette.state
        state.tip_state = TipState.ATTACHED
        state.has_liquid, state.liquid_ul = True, 50.0
        fake = _fake(service)
        fake.set_homed(True)  # so the run fails on the location, not homing

        service.validate_protocol(self._write(tmp_path, "plunger_jog -5"))
        with pytest.raises(Exception, match="nowhere"):
            self._run(service, tmp_path, "plunger_jog -5", "move_loc nowhere")

        assert (state.has_liquid, state.liquid_ul) == (True, 50.0)
        assert fake.saved_states == []


def test_emissions_match_the_golden_file(
    service: AutoPipetteService, sent: list[GCode]
) -> None:
    """Stage 2 up and down, then stage 1 up and down, byte for byte."""
    service.plunger_jog(PlungerJogArgs(20.0))
    _fake(service).positions = {"P": -20.0}
    service.plunger_jog(PlungerJogArgs(-10.0))
    _fake(service).axis_config = STAGE1  # type: ignore[misc]
    service.plunger_jog(PlungerJogArgs(20.0))
    service.plunger_jog(PlungerJogArgs(-10.0))

    gcode = [g for g in sent if g.strip() and not g.startswith(";")]
    assert "".join(gcode) == GOLDEN.read_text(encoding="utf-8")
