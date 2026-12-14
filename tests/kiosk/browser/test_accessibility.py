"""The kiosk's size, contrast and naming rules, on every page (#277, #278, #290).

Measured by `kiosk_measure.js`, the same script the screenshot gallery
reports with: on the 5" touch layout, in both themes, no control is
smaller than `--tap` (52 px), no text is under 14 px, and no text falls
below WCAG AA contrast, disabled and locked controls included. Every
control has an accessible name from its text, a label or `aria-label`
(a `title` tooltip doesn't count: a touch panel never shows one).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from playwright.sync_api import Page
from support.kiosk_nav import open_page
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

from tricca_autopipette.daemon.moonraker_state import AxisConfig, PipetteAxis

PANEL = {"width": 800, "height": 480}
LIMITS = {"target": 52, "text": 14}
MEASURE = (Path(__file__).parent / "kiosk_measure.js").read_text()

PAGES = [
    *("protocols", "run", "tips", "deck", "move"),
    *("settings", "calibrate", "commands"),
]
MOVE_VIEWS = ["goto", "loc", "outputs"]

UNNAMED = """() => [...document.querySelectorAll('button, input, select, textarea')]
  .filter((el) => el.type !== 'hidden')
  .filter((el) => {
    const byIds = (el.getAttribute('aria-labelledby') || '').split(/\\s+/)
      .map((id) => document.getElementById(id)).filter(Boolean)
      .map((n) => n.textContent).join('');
    const labels = [...(el.labels || [])].map((l) => l.textContent).join('');
    const text = el.tagName === 'BUTTON' ? el.textContent : '';
    return !`${el.getAttribute('aria-label') || ''}${byIds}${labels}${text}`.trim();
  })
  .map((el) => el.id || el.outerHTML.slice(0, 80))"""

# Show a plate's well picker on Move > Location (locked here, so by script).
PICK_PLATE = """() => {
  const select = document.getElementById('moveLocSelect');
  select.value = 'plate_a';
  select.dispatchEvent(new Event('change'));
}"""


def _views(page: Page) -> list[tuple[str, Any]]:
    """Open each page (and Move's sub-views) and measure it.

    Returns:
        `(view, measurements)` pairs, in the order shown.
    """
    shown: list[tuple[str, Any]] = []
    for name in PAGES:
        open_page(page, name)
        page.wait_for_timeout(300)
        if name == "settings":
            for summary in page.locator("#page-settings summary:visible").all():
                summary.click()
        shown.append((name, page.evaluate(MEASURE, LIMITS)))
        if name == "move":
            for view in MOVE_VIEWS:
                page.click(f'.move-view-btn[data-view="{view}"]')
                if view == "loc":
                    page.evaluate(PICK_PLATE)
                    page.wait_for_timeout(300)  # Go's colour transition
                shown.append((f"move/{view}", page.evaluate(MEASURE, LIMITS)))
    return shown


def _failures(shown: list[tuple[str, Any]]) -> dict[str, Any]:
    return {
        name: {k: m[k] for k in ("smallTargets", "smallText", "lowContrast") if m[k]}
        for name, m in shown
        if m["smallTargets"] or m["smallText"] or m["lowContrast"]
    }


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_sizes_and_contrast_on_every_page(
    page: Page,
    live_kiosk_server_with_plates: LiveKioskServer,
    live_control_plane_with_plates: LiveControlPlane,
    theme: str,
) -> None:
    # A stage-2 plunger, so Move's Plunger card (issue #372) is measured.
    fake = live_control_plane_with_plates.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = AxisConfig(pipette=PipetteAxis("P", 2, -68.0, 0.0))  # type: ignore[misc]
    fake.plunger_homed = True
    fake.positions = {"P": -12.4}
    page.set_viewport_size(PANEL)  # type: ignore[arg-type]
    page.goto(live_kiosk_server_with_plates.url)
    page.evaluate(f"localStorage.setItem('ap-theme', '{theme}')")
    page.reload()
    failures = _failures(_views(page))
    assert not failures, json.dumps(failures)


def test_lost_connection_stays_readable(
    page: Page, live_kiosk_server_with_plates: LiveKioskServer
) -> None:
    # The "Last known" state greys the page; its text must stay readable.
    page.set_viewport_size(PANEL)  # type: ignore[arg-type]
    page.goto(live_kiosk_server_with_plates.url)
    page.wait_for_timeout(300)
    page.evaluate("document.documentElement.classList.add('disconnected')")
    shown = [("run", page.evaluate(MEASURE, LIMITS))]
    failures = _failures(shown)
    assert not failures, json.dumps(failures)


def test_every_control_has_an_accessible_name(
    page: Page, live_kiosk_server_with_plates: LiveKioskServer
) -> None:
    page.goto(live_kiosk_server_with_plates.url)
    _views(page)
    # Wells are buttons: tappable and reachable by keyboard.
    assert page.locator("#moveLocWells > button").count() > 0
    assert page.locator("#moveLocWells > :not(button)").count() == 0
    unnamed = page.evaluate(UNNAMED)
    assert not unnamed, json.dumps(unnamed)
