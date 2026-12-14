"""Real-browser coverage of the Move page's Shake card (issue #379).

The `/plate_shake` route is covered at the HTTP level in
`tests/kiosk/test_move.py`; this file proves the card hides without
Klipper's macro, Start names the failing check, Start and Stop reach the
daemon, and the last values survive a reload.
"""

from __future__ import annotations

from dataclasses import replace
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
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis

AXES = AxisConfig(
    plates=(
        PlateAxis("plate1", "U", 0.0, 407.0, (0.0, 407.0)),
        PlateAxis("plate2", "V", 0.0, 407.0, (0.0, 407.0)),
    ),
    z_safe=0.0,
    park_tol=0.1,
    limit_velocity=50.0,
    limit_accel=500.0,
    plate_shake=True,
)


def _with_shake(plane: LiveControlPlane, *, available: bool = True) -> list[str]:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = replace(AXES, plate_shake=available)  # type: ignore[misc]
    fake.set_homed(True)
    fake.homed_plates = {"plate1", "plate2"}
    fake.positions = {"U": 100.0, "V": 0.0, "Z": 0.0}
    written: list[str] = []
    real_output = plane.service.output_gcode

    def spy(gcode: list[GCode], *args: Any, **kwargs: Any) -> None:
        written.extend(gcode)
        real_output(gcode, *args, **kwargs)

    plane.service.output_gcode = spy  # type: ignore[method-assign]
    return written


def _open(page: Page, server: LiveKioskServer) -> None:
    page.goto(server.url)
    open_page(page, "move")
    page.click('.move-view-btn[data-view="outputs"]')


def _fill(page: Page, freq: str, radius: str, seconds: str) -> None:
    page.fill("#shakeFreq", freq)
    page.fill("#shakeRadius", radius)
    page.fill("#shakeSeconds", seconds)


def test_hidden_without_klippers_macro(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_shake(live_control_plane, available=False)
    _open(page, live_kiosk_server)

    expect(page.locator("#movePanelOutputs")).to_be_visible()
    expect(page.locator("#shakeCard")).to_be_hidden()


def test_start_names_the_failing_check_and_the_live_line_the_limits(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_shake(live_control_plane)
    _open(page, live_kiosk_server)
    start = page.locator("#shakeStartBtn")

    expect(start).to_be_disabled()
    expect(start).to_have_text("Start: type a frequency")

    _fill(page, "2", "5", "30")
    expect(start).to_be_disabled()
    expect(start).to_have_text("Start: at most 1.59 Hz for 5 mm")
    expect(page.locator("#shakeLive")).to_have_text(
        "Peak 62.8 of 50 mm/s · 790 of 500 mm/s² · max 1.59 Hz for this radius"
    )

    page.fill("#shakeRadius", "210")
    expect(start).to_have_text("Start: radius at most 203.5 mm")

    page.fill("#shakeRadius", "5")
    page.fill("#shakeFreq", "1")
    expect(start).to_be_enabled()
    expect(start).to_have_text("Start")


def test_start_shakes_and_stop_cancels_the_print(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    written = _with_shake(live_control_plane)
    _open(page, live_kiosk_server_with_moonraker)

    page.click('#shakePlateSelector [data-plate="plate1"]')
    _fill(page, "1", "5", "3")
    page.click("#shakeStartBtn")
    expect(page.locator("#shakeFeedback")).to_contain_text("Shaking plate1: 3 cycle")
    assert written.count("PLATE_SHAKE PLATE=plate1 FREQ=1.0 RADIUS=5.0\n") == 3

    page.click("#shakeStopBtn")
    expect(page.locator("#shakeFeedback")).to_have_text("Stop sent.")
    client = live_control_plane.service.client
    assert isinstance(client, FakeWebSocketClient)
    assert any(r["method"] == "printer.print.cancel" for r in client.sent_requests)


def test_last_values_survive_a_reload(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_shake(live_control_plane)
    _open(page, live_kiosk_server)
    page.click('#shakePlateSelector [data-plate="plate2"]')
    _fill(page, "1.5", "4", "20")
    page.fill("#shakeMinutes", "2")

    _open(page, live_kiosk_server)

    expect(page.locator("#shakeFreq")).to_have_value("1.5")
    expect(page.locator("#shakeRadius")).to_have_value("4")
    expect(page.locator("#shakeMinutes")).to_have_value("2")
    expect(page.locator("#shakeSeconds")).to_have_value("20")
    expect(page.locator('#shakePlateSelector [data-plate="plate2"]')).to_have_class(
        "btn btn-toggle plate-sel-btn active"
    )
