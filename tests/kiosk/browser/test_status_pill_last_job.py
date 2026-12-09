"""Real-browser coverage of a failed immediate job on the header pill.

A Home (or any command outside a protocol) that Klipper cancels or errors
rides ``notify_run_status`` as ``last_job`` (issue #187); the pill shows
Klipper's message as an error.
"""

from __future__ import annotations

import re
from typing import cast

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from playwright.sync_api import Page, expect
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer


def _push_last_job(plane: LiveControlPlane, state: str, message: str) -> None:
    plane.service._last_job = {
        "filename": "home_all.gcode",
        "state": state,
        "message": message,
    }
    plane.service._broadcast_status()


def test_a_failed_home_shows_klippers_message(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    page.goto(live_kiosk_server.url)
    expect(page.locator("#statusPillLabel")).to_have_text("Idle")

    _push_last_job(
        live_control_plane, "cancelled", "Endstop z3 still triggered after retract"
    )

    expect(page.locator("#statusPillLabel")).to_have_text(
        "Endstop z3 still triggered after retract"
    )
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))


def test_a_completed_job_leaves_the_pill_alone(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    page.goto(live_kiosk_server.url)

    _push_last_job(live_control_plane, "cancelled", "Endstop z3 still triggered")
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))
    _push_last_job(live_control_plane, "completed", "")

    expect(page.locator("#statusPillLabel")).to_have_text("Idle")
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\bidle\b"))


def test_a_klipper_shutdown_shows_on_the_pill(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # Klipper sends nothing while shut down; the pill must say so (#258).
    page.goto(live_kiosk_server.url)
    expect(page.locator("#statusPillLabel")).to_have_text("Idle")
    state = cast("FakeMoonrakerState", live_control_plane.service.moonraker_state)
    state.klippy_state, state.klippy_message = "shutdown", "Emergency stop"

    live_control_plane.service._broadcast_status()

    expect(page.locator("#statusPillLabel")).to_have_text("Klipper shutdown")
    expect(page.locator("#statusPill")).to_have_attribute("title", "Emergency stop")
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))


def test_a_klipper_not_yet_heard_from_shows_waiting(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # tapd reads Klipper `unknown` until Moonraker reports it (#303).
    page.goto(live_kiosk_server.url)
    expect(page.locator("#statusPillLabel")).to_have_text("Idle")
    state = cast("FakeMoonrakerState", live_control_plane.service.moonraker_state)
    state.klippy_state = "unknown"

    live_control_plane.service._broadcast_status()

    expect(page.locator("#statusPillLabel")).to_have_text("Waiting for Klipper")
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))


LONG_MESSAGE = (
    "Endstop z3 still triggered after retract; check the Z endstop wiring "
    "and the switch, then home all axes again before running a protocol"
)


def test_a_long_message_keeps_home_clear_of_stop_and_stays_readable(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    # A long reason used to widen the header and push Home under STOP (#355).
    page.set_viewport_size({"width": 800, "height": 480})
    page.goto(live_kiosk_server.url)
    _push_last_job(live_control_plane, "cancelled", LONG_MESSAGE)
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))

    home = page.locator("#homeBtn").bounding_box()
    stop = page.locator("#stopBtn").bounding_box()
    assert home is not None and stop is not None
    assert home["x"] + home["width"] <= stop["x"]
    assert page.evaluate(
        "() => { const h = document.querySelector('header');"
        " return h.scrollWidth <= h.clientWidth; }"
    )

    # The pill truncates; a tap on it shows the whole reason.
    page.click("#statusPill")
    expect(page.locator("#noticeLine")).to_contain_text(LONG_MESSAGE)


# One unbroken token longer than the pill, e.g. a G-code file path in
# Klipper's message (from #357).
LONG_WORD = "Error:/var/lib/moonraker/gcodes/tap_cache/" + "0123456789abcdef" * 4


def test_an_unbroken_long_word_stays_inside_the_pill(
    page: Page,
    live_kiosk_server: LiveKioskServer,
    live_control_plane: LiveControlPlane,
) -> None:
    page.set_viewport_size({"width": 800, "height": 480})
    page.goto(live_kiosk_server.url)
    _push_last_job(live_control_plane, "error", LONG_WORD)
    expect(page.locator("#statusPill")).to_have_class(re.compile(r"\berror\b"))

    label = page.locator("#statusPillLabel").bounding_box()
    pill = page.locator("#statusPill").bounding_box()
    assert label is not None and pill is not None
    # The label keeps a readable width and its text breaks inside the pill
    # instead of running past it.
    assert label["width"] > 0
    assert label["x"] + label["width"] <= pill["x"] + pill["width"]
    assert page.evaluate(
        "() => { const l = document.getElementById('statusPillLabel');"
        " return l.scrollWidth <= l.clientWidth; }"
    )
