"""Browser test for the Settings Safeties card and the safety-off header pill (#309)."""

from __future__ import annotations

import re

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from playwright.sync_api import Page, expect
from support.kiosk_nav import open_page
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer


def test_off_asks_first_shows_on_every_tab_and_on_does_not_ask(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    page.goto(live_kiosk_server.url)
    open_page(page, "settings")
    row = page.locator('#settingsSafety [data-safety="z_max"]')
    pill = page.locator("#safetyPill")
    expect(row).to_contain_text("Z travel limit (z_max): on")
    expect(pill).to_be_hidden()

    row.get_by_role("button", name="Turn off").click()
    expect(row).to_contain_text("Turn off Z travel limit (z_max)?")
    assert live_control_plane.service.status_dict()["safeties_off"] == []
    row.get_by_role("button", name="Yes, turn off").click()

    expect(row).to_contain_text("Z travel limit (z_max): OFF")
    expect(pill).to_have_text("Safety off")
    expect(pill).to_have_attribute(
        "title", re.compile(r"Off: Z travel limit \(z_max\)")
    )
    open_page(page, "run")
    expect(pill).to_be_visible()
    assert pill.evaluate("el => el.closest('header') !== null")

    pill.click()
    expect(page.locator("#page-settings")).to_be_visible()
    row.get_by_role("button", name="Turn on").click()

    expect(pill).to_be_hidden()
    expect(row).to_contain_text("Z travel limit (z_max): on")
    assert live_control_plane.service.status_dict()["safeties_off"] == []


def test_descent_check_row_follows_klipper(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    service = live_control_plane.service
    klipper = service.moonraker_state
    assert isinstance(klipper, FakeMoonrakerState)
    page.goto(live_kiosk_server.url)
    open_page(page, "settings")
    row = page.locator('#settingsSafety [data-safety="descent_check"]')
    pill = page.locator("#safetyPill")

    # The fake Klipper has no `_SAFETY.descent_check`: nothing to offer.
    expect(row).to_contain_text("Descent interlock (I2): unavailable")
    expect(row.locator("button")).to_have_count(2)
    expect(row.get_by_role("button", name="Turn off")).to_be_hidden()
    expect(row.get_by_role("button", name="Turn on")).to_be_hidden()

    klipper.set_safety_variable("descent_check", False)
    service._broadcast_status()
    expect(row).to_contain_text("Descent interlock (I2): OFF")
    expect(row.get_by_role("button", name="Turn on")).to_be_visible()
    expect(pill).to_be_visible()

    # A FIRMWARE_RESTART puts Klipper's variable back on by itself.
    klipper.set_safety_variable("descent_check", True)
    service._broadcast_status()
    expect(row).to_contain_text("Descent interlock (I2): on")
    expect(row.get_by_role("button", name="Turn off")).to_be_visible()
    expect(pill).to_be_hidden()


def test_xy_travel_height_has_a_row(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Issue #297: the fourth safety, off from tap, shows in the kiosk.
    page.goto(live_kiosk_server.url)
    open_page(page, "settings")
    row = page.locator('#settingsSafety [data-safety="xy_travel_height"]')
    expect(row).to_contain_text("XY travel height: on")

    live_control_plane.service.set_safety("xy_travel_height", enabled=False)

    expect(row).to_contain_text("XY travel height: OFF")
    expect(page.locator("#safetyPill")).to_be_visible()


def test_plate_raise_row_follows_klipper(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Issue #388: Klipper's plate_z_check, shown like descent_check.
    service = live_control_plane.service
    klipper = service.moonraker_state
    assert isinstance(klipper, FakeMoonrakerState)
    page.goto(live_kiosk_server.url)
    open_page(page, "settings")
    row = page.locator('#settingsSafety [data-safety="plate_raise"]')
    expect(row).to_contain_text("Tip raise before plate moves: unavailable")

    klipper.set_safety_variable("plate_z_check", False)
    service._broadcast_status()

    expect(row).to_contain_text("Tip raise before plate moves: OFF")
    expect(page.locator("#safetyPill")).to_be_visible()
