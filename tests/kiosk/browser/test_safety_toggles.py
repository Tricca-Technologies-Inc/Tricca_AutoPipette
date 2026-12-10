"""Browser test for the Settings Safeties card and the safety-off banner (#309)."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright")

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
    banner = page.locator("#safetyBanner")
    expect(row).to_contain_text("Z travel limit (z_max): on")
    expect(banner).to_be_hidden()

    row.get_by_role("button", name="Turn off").click()
    expect(row).to_contain_text("Turn off Z travel limit (z_max)?")
    assert live_control_plane.service.status_dict()["safeties_off"] == []
    row.get_by_role("button", name="Yes, turn off").click()

    expect(row).to_contain_text("Z travel limit (z_max): OFF")
    expect(banner).to_contain_text("Safety off: Z travel limit (z_max)")
    open_page(page, "run")
    expect(banner).to_be_visible()

    open_page(page, "settings")
    row.get_by_role("button", name="Turn on").click()

    expect(banner).to_be_hidden()
    expect(row).to_contain_text("Z travel limit (z_max): on")
    assert live_control_plane.service.status_dict()["safeties_off"] == []
