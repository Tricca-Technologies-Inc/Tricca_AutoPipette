"""Real-browser coverage of the Deck page's drawer info (issue #152).

A drawer-linked location's details show its drawer, stop, the stop's mm and
the drawer's live position with its nearest stop; a tile whose drawer is not
at its stop carries a written mark (not colour alone, never red). Read-only:
data from `GET /locations`, `GET /plates` and `/ws/status`'s `plate_axes`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from playwright.sync_api import Page, expect
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis

AXES = AxisConfig(
    plates=(PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),),
    z_safe=0.0,
    park_tol=0.1,
)

DECK: dict[str, Any] = {
    "drawers": {
        "plate2": {
            "stops": {"work_a": 0, "work_b": 120, "cover": 300, "load": 350},
            "pipetting": ["work_a", "work_b"],
        },
    },
    "coordinates": [{"name": "spot", "x": 200, "y": 200, "z": 0}],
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

TILE = '.deck-tile[data-name="sample_plate"]'


def _setup(plane: LiveControlPlane, position: float | None) -> FakeMoonrakerState:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = AXES  # type: ignore[misc]
    fake.set_homed(True)
    fake.homed_plates = {"plate2"} if position is not None else set()
    fake.positions = {"V": position} if position is not None else {}
    lm = plane.service._autopipette.location_manager
    lm.set_axis_config(AXES)
    lm.apply_locations_data(DECK, source="deck.json")
    return fake


def _open_deck(page: Page, server: LiveKioskServer) -> None:
    page.goto(server.url)
    page.click('.tab-btn[data-page="deck"]')


def test_details_show_drawer_stop_and_live_position(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _setup(live_control_plane, 120.0)
    _open_deck(page, live_kiosk_server_with_moonraker)

    page.click(TILE)

    info = page.locator("#deckInfo")
    expect(info).to_contain_text("plate2")
    expect(info).to_contain_text("work_b (120 mm)")
    expect(info).to_contain_text("120 mm (work_b)")
    expect(page.locator(f"{TILE} .deck-tile-flag")).to_have_count(0)
    expect(info.locator(".deck-drawer-note")).to_have_count(0)


def test_a_tile_whose_drawer_is_elsewhere_is_marked_in_words(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _setup(live_control_plane, 300.0)
    _open_deck(page, live_kiosk_server_with_moonraker)

    flag = page.locator(f"{TILE} .deck-tile-flag")
    expect(flag).to_have_text("Not at stop")
    expect(page.locator(TILE)).to_have_accessible_name(re.compile(r"Not at stop"))
    colours = flag.evaluate(
        "el => { const s = getComputedStyle(el);"
        " return [s.backgroundColor, s.borderTopColor, s.color]; }"
    )
    for colour in colours:
        r, g, b = (int(v) for v in re.findall(r"\d+", colour)[:3])
        assert not (r > 180 and g < 100 and b < 100), colour

    page.click(TILE)
    expect(page.locator("#deckInfo")).to_contain_text("300 mm (cover)")
    expect(page.locator("#deckInfo .deck-drawer-note")).to_contain_text("moves it")


def test_an_unhomed_drawer_reads_position_unknown(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _setup(live_control_plane, None)
    _open_deck(page, live_kiosk_server_with_moonraker)

    expect(page.locator(f"{TILE} .deck-tile-flag")).to_have_text("Position unknown")
    page.click(TILE)
    expect(page.locator("#deckInfo")).to_contain_text("unknown")
    expect(page.locator("#deckInfo .deck-drawer-note")).to_contain_text(
        "home the plates"
    )


def test_the_mark_and_details_follow_the_status_push(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    fake = _setup(live_control_plane, 120.0)
    _open_deck(page, live_kiosk_server_with_moonraker)
    page.click(TILE)
    expect(page.locator("#deckInfo")).to_contain_text("120 mm (work_b)")

    fake.positions["V"] = 300.0
    client = live_control_plane.service.client
    assert isinstance(client, FakeWebSocketClient)
    client.trigger_notification(
        "notify_status_update",
        [
            {
                "gcode_move": {
                    "position": [0.0, 0.0, 0.0, 0.0, 300.0],
                    "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "V": 4},
                },
            },
            1.0,
        ],
    )

    expect(page.locator(f"{TILE} .deck-tile-flag")).to_be_visible()
    expect(page.locator("#deckInfo")).to_contain_text("300 mm (cover)")


def test_an_unlinked_location_has_no_drawer_info(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _setup(live_control_plane, 300.0)
    _open_deck(page, live_kiosk_server_with_moonraker)

    page.click('.deck-tile[data-name="spot"]')

    expect(page.locator("#deckInfo")).not_to_contain_text("Drawer")
    expect(page.locator('.deck-tile[data-name="spot"] .deck-tile-flag')).to_have_count(
        0
    )


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_mark_and_details_meet_the_size_and_contrast_rules(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
    theme: str,
) -> None:
    # The same measurement test_accessibility.py holds every page to.
    _setup(live_control_plane, 300.0)
    page.set_viewport_size({"width": 800, "height": 480})
    page.goto(live_kiosk_server_with_moonraker.url)
    page.evaluate(f"localStorage.setItem('ap-theme', '{theme}')")
    page.reload()
    page.click('.tab-btn[data-page="deck"]')
    page.click(TILE)
    expect(page.locator("#deckInfo .deck-drawer-note")).to_be_visible()

    measure = (Path(__file__).parent / "kiosk_measure.js").read_text()
    shown = page.evaluate(measure, {"target": 52, "text": 14})
    failures = {k: shown[k] for k in ("smallText", "lowContrast") if shown[k]}
    assert not failures, failures
