"""Real-browser coverage of the Move page's Outputs view (issue #348).

The `/outputs`/`/trigger` routes and the `/ws/status` relay are covered at the
HTTP level in `tests/kiosk/test_move.py`; this file proves the toggle, the
slider sending once on release, the live state and the empty message.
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
from support.kiosk_nav import open_page
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.daemon.moonraker_state import AxisConfig, Output

ACTIVE = re.compile(r"\bactive\b")


def _with_outputs(plane: LiveControlPlane) -> list[list[str]]:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = AxisConfig(  # type: ignore[misc]
        outputs=(Output("nitrogen", "output_pin"), Output("fan", "fan_generic"))
    )
    fake.output_values = {"nitrogen": 0.0, "fan": 0.0}
    written: list[list[str]] = []
    real_write = plane.service.gcode_manager.write_gcode_file

    def spy(gcode: list[GCode], *args: Any, **kwargs: Any) -> Path:
        written.append(list(gcode))
        return real_write(gcode, *args, **kwargs)

    plane.service.gcode_manager.write_gcode_file = spy  # type: ignore[method-assign]
    return written


def _open_outputs(page: Page, server: LiveKioskServer) -> None:
    page.goto(server.url)
    open_page(page, "move")
    page.click('.move-view-btn[data-view="outputs"]')


def test_without_outputs_says_so(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    _open_outputs(page, live_kiosk_server)

    expect(page.locator("#movePanelOutputs")).to_be_visible()
    expect(page.locator("#outputsEmpty")).to_be_visible()
    expect(page.locator(".output-row")).to_have_count(0)


def test_a_pin_toggles_and_a_fan_sends_once_on_release(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    written = _with_outputs(live_control_plane)
    _open_outputs(page, live_kiosk_server_with_moonraker)

    toggle = page.locator('.output-row[data-output="nitrogen"] .output-toggle')
    expect(toggle).to_have_text("Off")
    toggle.click()
    expect(page.locator("#moveOutputsFeedback")).to_have_text("Trigger 'nitrogen' on")

    # fill() sets the value and fires input then change, like a release.
    page.locator('.output-row[data-output="fan"] .output-range').fill("40")
    expect(page.locator("#moveOutputsFeedback")).to_have_text("Trigger 'fan' 0.4")

    assert written == [
        ["M400\n", "SET_PIN PIN=nitrogen VALUE=1\n"],
        ["M400\n", "SET_FAN_SPEED FAN=fan SPEED=0.4\n"],
    ]


def test_live_state_follows_klipper(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _with_outputs(live_control_plane)
    _open_outputs(page, live_kiosk_server_with_moonraker)
    expect(page.locator(".output-row")).to_have_count(2)

    client = live_control_plane.service.client
    assert isinstance(client, FakeWebSocketClient)
    client.trigger_notification(
        "notify_status_update",
        [
            {"output_pin nitrogen": {"value": 1.0}, "fan_generic fan": {"speed": 0.25}},
            1.0,
        ],
    )

    toggle = page.locator('.output-row[data-output="nitrogen"] .output-toggle')
    expect(toggle).to_have_text("On")
    expect(toggle).to_have_class(ACTIVE)
    expect(page.locator('.output-row[data-output="fan"] .output-value')).to_have_text(
        "25%"
    )
