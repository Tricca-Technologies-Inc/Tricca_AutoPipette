"""Real-browser coverage of `move.js` (issue #86).

Covers the client-side wiring a `TestClient`-based test can't honestly
exercise: real DOM class toggling driven by a real `/ws/status` push (the
not-homed banner, live position fields), and the click -> fetch -> render
round trip for the step selector, D-pad, and named-location dropdown. The
`/move`/`/move_loc`/`/move_rel`/`/locations` routes' own status-code/error
mapping is already covered at the HTTP level in `tests/kiosk/test_move.py`;
this file only adds what a browser is needed to prove.
"""

from __future__ import annotations

import re
from typing import cast

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from playwright.sync_api import Page, expect
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

ACTIVE = re.compile(r"\bactive\b")
ERROR = re.compile(r"\berror\b")


def _push_position(live_control_plane: LiveControlPlane, position: list[float]) -> None:
    assert isinstance(live_control_plane.service.client, FakeWebSocketClient)
    live_control_plane.service.client.trigger_notification(
        "notify_status_update",
        [{"toolhead": {"position": [*position, 0.0], "homed_axes": "xyz"}}, 1.0],
    )


def test_move_tab_shows_not_homed_banner_by_default(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    # live_control_plane's plain `service` starts unhomed (see
    # tests/conftest.py) -- the banner should reflect that immediately,
    # before any toolhead push has ever arrived.
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')

    expect(page.locator("#moveNotHomedBanner")).to_have_class(ACTIVE)


def test_toolhead_update_hides_banner_and_populates_live_position(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    assert isinstance(live_control_plane.service.client, FakeWebSocketClient)
    page.goto(live_kiosk_server_with_moonraker.url)
    page.click('.tab-btn[data-page="move"]')
    expect(page.locator("#moveNotHomedBanner")).to_have_class(ACTIVE)

    live_control_plane.service.client.trigger_notification(
        "notify_status_update",
        [{"toolhead": {"position": [12.5, 34.0, 5.25, 0.0], "homed_axes": "xyz"}}, 1.0],
    )

    expect(page.locator("#moveNotHomedBanner")).not_to_have_class(ACTIVE)
    expect(page.locator("#moveXLive")).to_have_text("12.500")
    expect(page.locator("#moveYLive")).to_have_text("34.000")
    expect(page.locator("#moveZLive")).to_have_text("5.250")
    # Issue #268: the field shows the live position as a placeholder only;
    # a push never writes into it.
    expect(page.locator("#moveXInput")).to_have_attribute("placeholder", "12.500")
    expect(page.locator("#moveXInput")).to_have_value("")


def test_fields_start_blank_with_a_dash_placeholder(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')

    for axis in "XYZ":
        expect(page.locator(f"#move{axis}Input")).to_have_value("")
        expect(page.locator(f"#move{axis}Input")).to_have_attribute("placeholder", "--")


def test_a_typed_value_survives_a_live_update_after_focus_moves_on(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Issue #268: typing X, then moving to Y, used to let the next push
    # replace X with the live position, and Go sent that instead.
    page.goto(live_kiosk_server_with_moonraker.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282

    page.fill("#moveXInput", "222")
    page.click("#moveYInput")
    _push_position(live_control_plane, [1.0, 2.0, 3.0])

    expect(page.locator("#moveXLive")).to_have_text("1.000")
    expect(page.locator("#moveXInput")).to_have_value("222")
    expect(page.locator("#moveYInput")).to_have_value("")


def test_step_selector_is_mutually_exclusive(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    expect(page.locator('.step-btn[data-step="1"]')).to_have_class(ACTIVE)

    page.click('.step-btn[data-step="10"]')

    expect(page.locator('.step-btn[data-step="10"]')).to_have_class(ACTIVE)
    expect(page.locator('.step-btn[data-step="1"]')).not_to_have_class(ACTIVE)
    expect(page.locator("#dpadStepLabel")).to_have_text("10 mm")


def test_banner_shows_when_a_config_change_invalidated_homing(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Klipper still says xyz is homed, but tapd refuses moves until a full
    # home; the banner must side with tapd.
    assert isinstance(live_control_plane.service.client, FakeWebSocketClient)
    page.goto(live_kiosk_server_with_moonraker.url)
    page.click('.tab-btn[data-page="move"]')
    live_control_plane.service.client.trigger_notification(
        "notify_status_update",
        [{"toolhead": {"position": [0.0, 0.0, 0.0, 0.0], "homed_axes": "xyz"}}, 1.0],
    )
    expect(page.locator("#moveNotHomedBanner")).not_to_have_class(ACTIVE)

    live_control_plane.service._homing_invalidated = True

    expect(page.locator("#moveNotHomedBanner")).to_have_class(ACTIVE)


def test_go_is_disabled_until_a_target_is_typed(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    go = page.locator("#moveAbsGoBtn")
    expect(go).to_be_disabled()
    expect(go).to_have_text("Go: type a target")

    page.fill("#moveXInput", "222")

    expect(go).to_be_enabled()
    expect(go).to_have_text("Go to X 222 · Y stay · Z stay")


def test_go_sends_only_the_typed_axes_with_no_live_position(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    # No push has arrived, so no live position is known: Go still works.
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    page.fill("#moveZInput", "5")

    with page.expect_request("**/move") as request:
        page.click("#moveAbsGoBtn")

    assert request.value.post_data_json == {"z": 5, "jog": True}


def test_a_refused_move_keeps_the_typed_values(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    # The plain daemon starts unhomed, so the move is refused (409).
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    page.fill("#moveXInput", "222")
    page.fill("#moveYInput", "10")

    page.click("#moveAbsGoBtn")

    expect(page.locator("#moveAbsFeedback")).to_have_class(ERROR)
    expect(page.locator("#moveXInput")).to_have_value("222")
    expect(page.locator("#moveYInput")).to_have_value("10")


def test_a_successful_move_clears_the_fields(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    assert isinstance(live_control_plane.service.moonraker_state, FakeMoonrakerState)
    live_control_plane.service.moonraker_state.set_homed(True)
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    page.fill("#moveXInput", "222")

    page.click("#moveAbsGoBtn")

    expect(page.locator("#moveAbsFeedback")).not_to_have_class(ERROR)
    expect(page.locator("#moveXInput")).to_have_value("")
    expect(page.locator("#moveAbsGoBtn")).to_be_disabled()


def test_clear_empties_every_field(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    page.fill("#moveXInput", "1")
    page.fill("#moveYInput", "2")
    page.fill("#moveZInput", "3")

    page.click("#moveAbsClearBtn")

    for axis in "XYZ":
        expect(page.locator(f"#move{axis}Input")).to_have_value("")
    expect(page.locator("#moveAbsGoBtn")).to_have_text("Go: type a target")


def test_dpad_click_refused_by_the_daemon_shows_its_error(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Proves the click -> POST /move_rel -> error-feedback round trip end
    # to end against the real daemon, not a mocked fetch: Klipper reports
    # xyz homed (so the buttons are enabled, issue #282), but tapd's own
    # state is unhomed and refuses the move.
    page.goto(live_kiosk_server_with_moonraker.url)
    page.click('.tab-btn[data-page="move"]')
    _push_position(live_control_plane, [0.0, 0.0, 0.0])

    page.click(".dpad-xplus")

    expect(page.locator("#moveJogFeedback")).to_have_class(re.compile(r"\berror\b"))
    expect(page.locator("#moveJogFeedback")).to_contain_text(re.compile(r"home", re.I))


@pytest.mark.parametrize(
    ("button", "axis", "sign"),
    [
        # X0 is the machine's right edge and X grows to the left, Y0 is the
        # back and Y grows toward the operator (deck.js's map draws both that
        # way); Z0 is fully raised and Z grows downward.
        (".dpad-yplus", "y", -1),  # ▲ moves back
        (".dpad-yminus", "y", 1),  # ▼ moves to the front
        (".dpad-xminus", "x", 1),  # ◀ moves left
        (".dpad-xplus", "x", -1),  # ▶ moves right
        (".dpad-zplus", "z", -1),  # Z ▲ raises
        (".dpad-zminus", "z", 1),  # Z ▼ lowers
    ],
)
def test_dpad_arrows_move_the_way_they_point(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
    button: str,
    axis: str,
    sign: int,
) -> None:
    page.goto(live_kiosk_server_with_moonraker.url)
    page.click('.tab-btn[data-page="move"]')
    _push_position(live_control_plane, [0.0, 0.0, 0.0])  # enables jog (#282)

    with page.expect_request("**/move_rel") as request:
        page.click(button)

    body = cast("dict[str, float]", request.value.post_data_json)
    assert body[axis] * sign > 0
    assert all(body[other] == 0 for other in "xyz" if other != axis)


def test_location_dropdown_lists_locations_and_shows_a_well_grid_for_a_plate(
    page: Page, live_kiosk_server_with_plates: LiveKioskServer
) -> None:
    # Issue #292: a plate's wells are picked on a grid, A1 by default.
    page.goto(live_kiosk_server_with_plates.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="loc"]')

    expect(page.locator("#moveLocSelect option")).to_have_count(4)  # placeholder + 3
    expect(page.locator("#moveLocWells")).to_be_hidden()

    page.select_option("#moveLocSelect", "plate_a")

    cells = page.locator("#moveLocWells .tip-cell")
    expect(cells).to_have_count(4)  # 1x4
    expect(cells.nth(0)).to_have_attribute("aria-label", "A1")
    expect(cells.nth(0)).to_have_class(re.compile(r"\bselected\b"))
    expect(page.locator("#moveLocGoBtn")).to_have_text("Go to plate_a A1")


def test_location_go_sends_the_picked_well(
    page: Page,
    live_kiosk_server_with_plates: LiveKioskServer,
) -> None:
    page.goto(live_kiosk_server_with_plates.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="loc"]')
    page.select_option("#moveLocSelect", "plate_a")

    page.click('#moveLocWells .tip-cell[aria-label="A3"]')
    expect(page.locator("#moveLocGoBtn")).to_have_text("Go to plate_a A3")
    with page.expect_request("**/move_loc") as request:
        page.click("#moveLocGoBtn")

    assert request.value.post_data_json == {
        "name_loc": "plate_a",
        "jog": True,
        "well": "A3",
    }


def test_go_refuses_a_field_that_is_not_a_number(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    # A number field holding text the browser can't read (here "1e") reads
    # as blank; Go must not treat it as "stay" and move the other axes.
    page.goto(live_kiosk_server.url)
    page.click('.tab-btn[data-page="move"]')
    page.click('.move-view-btn[data-view="goto"]')  # issue #282
    page.fill("#moveYInput", "10")
    page.locator("#moveXInput").press_sequentially("1e")

    expect(page.locator("#moveAbsGoBtn")).to_be_disabled()
    expect(page.locator("#moveAbsGoBtn")).to_have_text("Go: X is not a number")
