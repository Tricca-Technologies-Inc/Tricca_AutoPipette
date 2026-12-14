"""Plunger jog by volume (issue #377): ``AutoPipetteService.plunger_jog``.

A manual control, not a protocol line: a signed volume (positive aspirates,
negative dispenses) moves the plunger by the active curve's travel for it,
at the current position. Klipper's axis config, plunger homed state and
reported P are faked at the Moonraker boundary (``FakeMoonrakerState``); the
G-code a command would upload is captured at ``output_gcode``.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.commands.tap_cmd_parsers import PlungerJogArgs
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.pipette_exceptions import NotHomedError
from tricca_autopipette.core.pipette_models import TipState
from tricca_autopipette.core.volume_converter import VolumeConverter
from tricca_autopipette.daemon import service as service_module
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
def sent(service: AutoPipetteService, monkeypatch: pytest.MonkeyPatch) -> list[GCode]:
    """A stage-2 service, plunger homed at -10 mm, 0.5 mm/μL curve.

    Returns:
        What each command would upload, as it is sent. The gantry is left
        unhomed: a plunger jog doesn't move it.
    """
    ap = service._autopipette
    ap.volume_converter = VolumeConverter([0.0, 100.0], [0.0, 50.0])
    ap.syringe.speed_aspirate = 20.0
    ap.syringe.speed_dispense = 40.0
    fake = _fake(service)
    fake.axis_config = STAGE2  # type: ignore[misc]
    fake.plunger_homed = True
    fake.positions = {"P": -10.0}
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


def test_is_not_a_protocol_file_command() -> None:
    assert "plunger_jog" not in service_module._LINE_DISPATCH
    assert "plunger_jog" not in service_module._STR_ARG_DISPATCH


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
