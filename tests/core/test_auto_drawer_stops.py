"""Pipetting moves a drawer to the stop its location is linked to.

``aspirate``/``dispense``/``pipette``/``--splits`` used to refuse a linked
location whose drawer was elsewhere (``DrawerNotAtStopError``). They now raise
the tip to ``z_safe``, emit ``PLATE_MOVE`` to the linked stop and carry on.
A pipette's ``location_suffix`` (e.g. ``_p1000``) makes it use the twin
location ``<name>_p1000`` when one exists, so one protocol serves both
pipettes. ``move_loc`` and a drawer at an unknown position still refuse.
"""

from __future__ import annotations

import pytest

from tricca_autopipette.core.autopipette import AutoPipette, DispenseTarget
from tricca_autopipette.core.pipette_exceptions import DrawerNotAtStopError
from tricca_autopipette.core.pipette_models import TipState
from tricca_autopipette.core.splits import parse_splits_spec
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis

Z_SAFE = 2.0
AXES = AxisConfig(
    plates=(
        PlateAxis("plate2", "V", 0.0, 400.0, (0.0, 100.0, 140.0)),
        PlateAxis("plate3", "W", 0.0, 400.0, (0.0, 100.0, 140.0)),
    ),
    z_safe=Z_SAFE,
    park_tol=0.1,
)


def _plate(name: str, drawer: str, stop: str, x: float) -> dict[str, object]:
    return {
        "name": name,
        "drawer": drawer,
        "stop": stop,
        "type": "array",
        "x": x,
        "y": 60.0,
        "z": 5.0,
        "num_row": 1,
        "num_col": 2,
    }


@pytest.fixture
def ap(pipette_with_plates: AutoPipette) -> AutoPipette:
    """A deck with linked ``bay`` (+ ``bay_p1000`` twin) and ``bay_b`` plates.

    Returns:
        ``pipette_with_plates`` with plate2 and plate3 at 0 (out).
    """
    lm = pipette_with_plates.location_manager
    lm.set_axis_config(AXES)
    lm.apply_locations_data(
        {
            "drawers": {
                "plate2": {
                    "stops": {"in": 100, "in_p1000": 140},
                    "pipetting": ["in", "in_p1000"],
                },
                "plate3": {"stops": {"in": 100}, "pipetting": ["in"]},
            },
            "plates": [
                _plate("bay", "plate2", "in", 150.0),
                _plate("bay_p1000", "plate2", "in_p1000", 190.0),
                _plate("bay_b", "plate3", "in", 250.0),
            ],
        },
        source="deck.json",
    )
    lm.drawer_positions = {"plate2": 0.0, "plate3": 0.0}
    pipette_with_plates.state.tip_state = TipState.ATTACHED
    pipette_with_plates.get_gcode()
    return pipette_with_plates


def _lines(ap: AutoPipette) -> list[str]:
    return [g.rstrip("\n") for g in ap.get_gcode() if not g.startswith(";")]


def _aspirate(ap: AutoPipette, name: str = "bay") -> None:
    ap.aspirate_volume(
        10.0, name, 0, 0, pre_air_gap_ul=0.0, post_air_gap_ul=0.0, prewet_cycles=0
    )


class TestAutoMove:
    def test_aspirate_moves_the_drawer_to_its_stop_after_raising_the_tip(
        self, ap: AutoPipette
    ) -> None:
        _aspirate(ap)
        lines = _lines(ap)

        move = lines.index("PLATE_MOVE PLATE=plate2 POS=100.0")
        assert lines[move - 1] == f"G1 Z{Z_SAFE} F{ap.gantry.speed_z}"
        # The raise and the move both come before any XY travel to the well.
        first_xy = next(i for i, ln in enumerate(lines) if ln.startswith("G1 X"))
        assert move < first_xy
        assert ap.location_manager.drawer_positions["plate2"] == pytest.approx(100.0)

    def test_plate_raise_off_moves_the_drawer_without_the_raise(
        self, ap: AutoPipette
    ) -> None:
        # Issue #388: Klipper's plate_z_check is off, so no z_safe raise.
        ap.plate_raise = False

        _aspirate(ap)
        lines = _lines(ap)

        move = lines.index("PLATE_MOVE PLATE=plate2 POS=100.0")
        assert f"G1 Z{Z_SAFE} F{ap.gantry.speed_z}" not in lines[:move]

    def test_a_drawer_already_at_its_stop_is_not_moved(self, ap: AutoPipette) -> None:
        ap.location_manager.drawer_positions["plate2"] = 100.0

        _aspirate(ap)

        assert not any(ln.startswith("PLATE_MOVE") for ln in _lines(ap))

    def test_second_visit_does_not_move_again(self, ap: AutoPipette) -> None:
        _aspirate(ap)
        ap.get_gcode()
        _aspirate(ap)

        assert not any(ln.startswith("PLATE_MOVE") for ln in _lines(ap))

    def test_dispense_moves_the_destination_drawer(self, ap: AutoPipette) -> None:
        _aspirate(ap)
        ap.get_gcode()

        ap.dispense_to([DispenseTarget("bay_b", 0, 0, None)])

        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in _lines(ap)

    def test_pipette_moves_source_and_destination_drawers(
        self, ap: AutoPipette
    ) -> None:
        ap.pipette(
            10.0,
            "bay",
            "bay_b",
            pre_air_gap_ul=0.0,
            post_air_gap_ul=0.0,
            prewet_cycles=0,
        )
        lines = _lines(ap)

        assert "PLATE_MOVE PLATE=plate2 POS=100.0" in lines
        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in lines

    def test_a_drawer_at_an_unknown_position_still_refuses(
        self, ap: AutoPipette
    ) -> None:
        ap.location_manager.drawer_positions.pop("plate2")

        with pytest.raises(DrawerNotAtStopError, match="unknown position"):
            _aspirate(ap)
        assert not any(ln.startswith("PLATE_MOVE") for ln in _lines(ap))

    def test_get_deck_coordinate_still_refuses_a_drawer_elsewhere(
        self, ap: AutoPipette
    ) -> None:
        with pytest.raises(DrawerNotAtStopError):
            ap.get_deck_coordinate("bay", 0, 0)

    def test_splits_validation_emits_nothing_and_allows_a_drawer_elsewhere(
        self, ap: AutoPipette
    ) -> None:
        resolved = ap.resolve_splits(10.0, parse_splits_spec("bay_b:10@A1"))

        assert [t.dest for t in resolved] == ["bay_b"]
        assert _lines(ap) == []

    def test_tip_pickup_moves_the_tipbox_drawer(self, ap: AutoPipette) -> None:
        ap.location_manager.drawer_links["tipbox"] = ("plate3", "in")
        ap.state.tip_state = TipState.DETACHED

        ap.next_tip("tipbox")

        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in _lines(ap)

    def test_returning_a_tip_moves_its_box_drawer_back(self, ap: AutoPipette) -> None:
        ap.location_manager.drawer_links["tipbox"] = ("plate3", "in")
        ap.state.tip_state = TipState.DETACHED
        ap.next_tip("tipbox")
        ap.location_manager.drawer_positions["plate3"] = 0.0
        ap.get_gcode()

        ap.return_tip()

        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in _lines(ap)

    def test_disposing_a_tip_moves_the_waste_drawer(self, ap: AutoPipette) -> None:
        ap.location_manager.drawer_links["waste"] = ("plate3", "in")

        ap.dispose_tip()

        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in _lines(ap)

    def test_splits_validation_still_rejects_an_undefined_drawer(
        self, ap: AutoPipette
    ) -> None:
        ap.location_manager.drawers.pop("plate3")

        with pytest.raises(DrawerNotAtStopError, match="not defined"):
            ap.resolve_splits(10.0, parse_splits_spec("bay_b:10@A1"))


class TestLocationSuffix:
    def test_pipette_without_a_suffix_uses_the_plain_location(
        self, ap: AutoPipette
    ) -> None:
        _aspirate(ap)

        assert "PLATE_MOVE PLATE=plate2 POS=100.0" in _lines(ap)

    def test_suffix_picks_the_twin_location_and_its_stop(self, ap: AutoPipette) -> None:
        ap.pipette_model.location_suffix = "_p1000"

        _aspirate(ap)
        lines = _lines(ap)

        assert "PLATE_MOVE PLATE=plate2 POS=140.0" in lines
        assert "G1 X190.0 Y60.0 F38000.0" in lines

    def test_suffix_is_ignored_when_there_is_no_twin(self, ap: AutoPipette) -> None:
        ap.pipette_model.location_suffix = "_p1000"

        _aspirate(ap, "bay_b")

        assert "PLATE_MOVE PLATE=plate3 POS=100.0" in _lines(ap)

    def test_a_name_that_already_has_the_suffix_is_kept(self, ap: AutoPipette) -> None:
        ap.pipette_model.location_suffix = "_p1000"

        _aspirate(ap, "bay_p1000")

        assert "PLATE_MOVE PLATE=plate2 POS=140.0" in _lines(ap)
