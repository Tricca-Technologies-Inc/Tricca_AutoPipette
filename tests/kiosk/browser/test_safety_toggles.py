"""Browser test for the Settings Safeties card and the safety-off header pill (#309)."""

from __future__ import annotations

import re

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
