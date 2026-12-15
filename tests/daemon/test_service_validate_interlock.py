"""``validate_protocol`` knows about plates, stops and the interlock (issue #149).

TAP-8: the dry run reports, with the line number, every line Klipper's
interlock would refuse (I1/I2/I4 here; I6 and the plunger limits are in
``test_interlock_model.py``, since no protocol command emits ``G1 P`` yet),
plus pipetting at a drawer-linked location whose drawer isn't at its stop
(addendum D40). Klipper is faked at the Moonraker boundary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState

from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis
from tricca_autopipette.daemon.service import AutoPipetteService

AXES = AxisConfig(
    plates=(
        PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),
        PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),
    ),
    z_safe=0.0,
    park_tol=0.1,
)


def _plate(name: str, x: float, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "x": x,
        "y": 10,
        "z": 5,
        "dip_top": 5,
        "num_row": 1,
        "num_col": 4,
        "spacing_col": 9,
        **extra,
    }


DECK: dict[str, Any] = {
    "drawers": {
        "plate2": {
            "stops": {"work_a": 0, "work_b": 120, "load": 350},
            "pipetting": ["work_a", "work_b"],
        },
    },
    "plates": [
        _plate("tipbox", 200, type="tipbox"),
        _plate("sample_plate", 100, type="array", drawer="plate2", stop="work_b"),
    ],
}

COMPLIANT = """\
next_tip
move 10 20 0
plate_move plate2 load
plate_move plate2 work_b
aspirate 10 sample_plate
dispense sample_plate
move 10 20 0
plates_out
"""

VIOLATIONS = """\
next_tip
plate_move plate2 load
move 10 20 0
plate_move plate1 100
move 10 20 5
home plate1
aspirate 10 sample_plate
"""


@pytest.fixture
def svc(
    service: AutoPipetteService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AutoPipetteService:
    # Gantry and both plates homed; Z raised, plate1 in, plate2 at work_b.
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
    (tmp_path / "compliant.pipette").write_text(COMPLIANT)
    (tmp_path / "violations.pipette").write_text(VIOLATIONS)
    fake = service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = AXES  # type: ignore[misc]
    fake.set_homed(True)
    fake.homed_plates = {"plate1", "plate2"}
    fake.positions = {"Z": 0.0, "U": 0.0, "V": 120.0}
    lm = service._autopipette.location_manager
    lm.set_axis_config(AXES)
    lm.apply_locations_data(DECK, source="deck.json")
    return service


def findings(service: AutoPipetteService, filename: str) -> list[tuple[int, str, str]]:
    result = service.validate_protocol(filename)
    assert result.data is not None
    return [
        (f["line_number"], f["severity"], f["message"]) for f in result.data["findings"]
    ]


def test_compliant_protocol_has_no_findings(svc: AutoPipetteService) -> None:
    assert findings(svc, "compliant.pipette") == []


def test_plate_move_after_lowering_validates_clean(
    svc: AutoPipetteService, tmp_path: Path
) -> None:
    # D49: plate_move/plates_out raise the tip to z_safe first, so lowering
    # into a well and then moving a drawer is no longer an I1 refusal.
    (tmp_path / "lowered.pipette").write_text(
        "next_tip\nmove 10 20 5\nplate_move plate2 load\n"
        "move 10 20 5\nplates_out\nplate_move plate2 work_b\n"
        "aspirate 10 sample_plate\n"
    )
    assert findings(svc, "lowered.pipette") == []


def test_one_finding_per_violation_with_its_line(svc: AutoPipetteService) -> None:
    # Line 2's plate_move after next_tip raises the tip first (D49): no I1.
    assert findings(svc, "violations.pipette") == [
        (
            5,
            "error",
            "Klipper will refuse this (I2): plate1 not at a tip-safe position "
            "(100 mm).",
        ),
        (
            6,
            "error",
            "Klipper will refuse this (I4): home Z and raise the tip before "
            "homing plates (Z 5 > z_safe 0).",
        ),
        # Pipetting moves plate2 to work_b itself (issue #324): a note, not
        # an error.
        (
            7,
            "info",
            "Moving drawer plate2 to stop 'work_b' (120 mm) for 'sample_plate'.",
        ),
    ]


def test_i2_is_checked_with_klippers_descent_check_off(
    svc: AutoPipetteService,
) -> None:
    # Issue #309: validate checks with every safety on, Klipper's I2 switch
    # included, since the dry run's interlock model never reads it.
    fake = svc.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.set_safety_variable("descent_check", False)

    assert (
        5,
        "error",
        "Klipper will refuse this (I2): plate1 not at a tip-safe position (100 mm).",
    ) in findings(svc, "violations.pipette")


def test_plate_moves_are_raised_with_klippers_plate_z_check_off(
    svc: AutoPipetteService, tmp_path: Path
) -> None:
    # Issue #388: validate keeps the z_safe raise, so lowering then moving a
    # drawer stays clean rather than an I1 refusal.
    fake = svc.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.set_safety_variable("plate_z_check", False)
    svc._apply_safeties(svc.safeties_off)
    (tmp_path / "lowered.pipette").write_text(
        "next_tip\nmove 10 20 5\nplates_out\nmove 10 20 5\naspirate 10 sample_plate\n"
    )

    assert findings(svc, "lowered.pipette") == [
        (
            5,
            "info",
            "Moving drawer plate2 to stop 'work_b' (120 mm) for 'sample_plate'.",
        )
    ]


def test_an_automatic_drawer_move_is_still_checked_against_the_interlock(
    svc: AutoPipetteService, tmp_path: Path
) -> None:
    # The automatic move is reported, and the descent after it is still
    # checked: plate1 left off its tip-safe stops is an I2 refusal.
    (tmp_path / "auto.pipette").write_text(
        "next_tip\nplate_move plate2 load\nplate_move plate1 100\n"
        "aspirate 10 sample_plate\n"
    )
    assert findings(svc, "auto.pipette") == [
        (
            4,
            "info",
            "Moving drawer plate2 to stop 'work_b' (120 mm) for 'sample_plate'.",
        ),
        (
            4,
            "error",
            "Klipper will refuse this (I2): plate1 not at a tip-safe position "
            "(100 mm).",
        ),
    ]


def test_unhomed_machine_gets_warnings_not_errors(svc: AutoPipetteService) -> None:
    fake = svc.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.set_homed(False)
    fake.homed_plates = set()
    fake.positions = {}

    result = svc.validate_protocol("compliant.pipette")

    assert result.ok is True
    assert findings(svc, "compliant.pipette") == [
        (
            1,
            "warning",
            "plate1 is not homed now; Klipper will refuse this (I2) unless it "
            "is homed before the run.",
        ),
        (
            1,
            "warning",
            "plate2 is not homed now; Klipper will refuse this (I2) unless it "
            "is homed before the run.",
        ),
        (
            3,
            "warning",
            "Z is not homed now; Klipper will refuse this (I1) unless it is "
            "homed before the run.",
        ),
    ]
