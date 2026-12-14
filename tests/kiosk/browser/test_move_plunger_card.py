"""Real-browser coverage of the Move page's read-only Plunger card (issue #372).

`movement.plates`' `data["plunger"]` is covered in
`tests/daemon/test_service_plate_commands.py` and the `plate_axes` relay in
`tests/kiosk/test_move.py`; this file proves the card shows, hides and
follows the live push.
"""

from __future__ import annotations

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from playwright.sync_api import Page, expect
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

from tricca_autopipette.daemon.moonraker_state import AxisConfig, PipetteAxis


def _with_plunger(
    plane: LiveControlPlane, *, stage: int = 2, homed: bool = True
) -> FakeMoonrakerState:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    limits = (-68.0, 0.0) if stage == 2 else (None, None)
    fake.axis_config = AxisConfig(pipette=PipetteAxis("P", stage, *limits))  # type: ignore[misc]
    fake.plunger_homed = homed
    fake.positions = {"P": -12.4}
    return fake


def _open_move(page: Page, server: LiveKioskServer) -> None:
    page.goto(server.url)
    page.click('.tab-btn[data-page="move"]')


def _push(plane: LiveControlPlane, status: dict[str, object]) -> None:
    client = plane.service.client
    assert isinstance(client, FakeWebSocketClient)
    client.trigger_notification("notify_status_update", [status, 1.0])


def test_hidden_without_a_p_axis(
    page: Page, live_kiosk_server: LiveKioskServer
) -> None:
    _open_move(page, live_kiosk_server)

    expect(page.locator("#movePlungerCard")).to_have_count(1)
    expect(page.locator("#movePlungerCard")).to_be_hidden()


def test_hidden_at_stage_1(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_plunger(live_control_plane, stage=1)
    _open_move(page, live_kiosk_server)

    expect(page.locator("#plateSelector")).to_have_count(1)
    page.wait_for_load_state("networkidle")
    expect(page.locator("#movePlungerCard")).to_be_hidden()


def test_shows_homed_position_limits_and_the_loaded_pipette(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_plunger(live_control_plane)
    _open_move(page, live_kiosk_server)

    card = page.locator("#movePlungerCard")
    expect(card).to_be_visible()
    expect(page.locator("#plungerHomed")).to_have_text("Homed")
    expect(page.locator("#plungerPos")).to_have_text("-12.40")
    expect(page.locator("#plungerLimits")).to_have_text("(-68.00 to 0.00)")
    pill = page.locator("#pipettePillLabel").inner_text()
    assert pill
    expect(page.locator("#plungerPipette")).to_have_text(pill)


def test_not_homed_reads_dashes(
    page: Page, live_kiosk_server: LiveKioskServer, live_control_plane: LiveControlPlane
) -> None:
    _with_plunger(live_control_plane, homed=False)
    _open_move(page, live_kiosk_server)

    expect(page.locator("#plungerHomed")).to_have_text("Not homed")
    expect(page.locator("#plungerPos")).to_have_text("--")


def test_follows_the_live_push(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    _with_plunger(live_control_plane, homed=False)
    _open_move(page, live_kiosk_server_with_moonraker)
    expect(page.locator("#plungerHomed")).to_have_text("Not homed")

    _push(
        live_control_plane,
        {
            "gcode_move": {
                "position": [0.0, 0.0, 0.0, 0.0, -30.25],
                "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "P": 4},
            },
            "gcode_macro _PIPETTE_STATE": {"homed": True},
            "stepper_enable": {"steppers": {"manual_stepper pipette_stepper": True}},
        },
    )

    expect(page.locator("#plungerHomed")).to_have_text("Homed")
    expect(page.locator("#plungerPos")).to_have_text("-30.25")


def test_klipper_not_ready_reads_unknown(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Fail closed like the plate readouts (#258): the last push no longer holds.
    fake = _with_plunger(live_control_plane)
    _open_move(page, live_kiosk_server_with_moonraker)
    expect(page.locator("#plungerPos")).to_have_text("-12.40")

    fake.set_klippy_state("shutdown", "Emergency stop")

    expect(page.locator("#plungerHomed")).to_have_text("Not homed")
    expect(page.locator("#plungerPos")).to_have_text("--")
