"""Opt-in kiosk state gallery: screenshots and measurements (ADR-0003).

For visual review of a UI change, not an automated test. Deliberately not
named `test_*.py`: it reuses this directory's fixtures, but plain `pytest`'s
collection never picks it up, so it never runs by accident. Name the file:

    # one state, one PNG
    pytest tests/kiosk/browser/capture_screenshot.py \
        --capture-page=tips --capture-out=/tmp/tips.png

    # every state: 800x480 at 1x and 2x, the full scrolled page, the dark
    # theme, the desktop layout, and a measured report (report.md, report.json)
    pytest tests/kiosk/browser/capture_screenshot.py --capture-all=/tmp/gallery

    # keep the fake-backed kiosk up in one state, to drive by hand
    pytest -s tests/kiosk/browser/capture_screenshot.py --capture-serve=paused

`STATES` names every state; add one there rather than a new script. The
browser sees only the fonts a rig has (`RIG_FONTS`), so text widths and
missing glyphs match the panel rather than this workstation.

Native dialogs (`window.confirm`) aren't in the page, so no screenshot has
them.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("playwright")

from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from playwright.sync_api import Browser, Page, Route, ViewportSize
from support.kiosk_nav import open_page
from support.live_control_plane import LiveControlPlane
from support.live_kiosk_server import LiveKioskServer

from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.core.plates import PlateParams
from tricca_autopipette.core.well import StrategyType, Well
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    Output,
    PipetteAxis,
    PlateAxis,
)
from tricca_autopipette.daemon.service import RunStatus

KIOSK: ViewportSize = {"width": 800, "height": 480}  # the 5" panel
DESKTOP: ViewportSize = {"width": 1440, "height": 900}

# Reported, never asserted. The 5" panel has about 187 px per inch; 52 px
# is the agreed 7 mm floor for a control (issue #266).
LIMITS = {"target": 52, "text": 14}

MEASURE = (Path(__file__).parent / "kiosk_measure.js").read_text()

# The font files a rig's fontconfig picks from (nick, 2026-12-01).
RIG_FONTS = [
    "DejaVuSans",
    "DejaVuSans-Bold",
    "DejaVuSansMono",
    "DejaVuSansMono-Bold",
    "DejaVuSansMono-Oblique",
    "DejaVuSansMono-BoldOblique",
    "DejaVuSerif",
    "DejaVuSerif-Bold",
]
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")

CAMERA_URL = "http://127.0.0.1:9/webcam/?action=stream"
CAMERA_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 480">'
    '<rect width="640" height="480" fill="#555"/></svg>'
)

PROTOCOLS = {
    "serial_dilution": (
        "# Serial dilution: 12 columns, 1:2, 100 uL per well.\n"
        "# Reservoir filled to 20 mL before starting.\n"
        + "next_tip\neject_tip\n" * 70
        + "break\nmove_loc no_such_place\n"
    ),
    "plate_to_plate_transfer": "# Copy a plate.\nnext_tip\neject_tip\n",
    "a_protocol_with_quite_a_long_descriptive_name_for_the_lab": "break\n",
    "examples/home_and_move": "break\n",
    "validation/gravimetric_check": "break\n",
}


@dataclass
class Rig:
    """What a state may change: the page, and the daemon behind it."""

    page: Page
    plane: LiveControlPlane

    @property
    def machine(self) -> FakeMoonrakerState:
        """The fake live machine state behind the daemon."""
        state = self.plane.service.moonraker_state
        assert isinstance(state, FakeMoonrakerState)
        return state

    @property
    def moonraker(self) -> FakeWebSocketClient:
        """The daemon's fake Moonraker connection."""
        client = self.plane.service.client
        assert isinstance(client, FakeWebSocketClient)
        return client

    def push(self, status: RunStatus | None = None) -> None:
        """Push a run status, or re-push the current one."""
        if status is not None:
            self.plane.service._current = status
        self.plane.service._broadcast_status()


Step = Callable[[Rig], object]  # the result is ignored


def _nothing(rig: Rig) -> None:
    del rig


def _click(selector: str) -> Step:
    return lambda rig: rig.page.click(selector)


def _scroll_to(selector: str) -> Step:
    return lambda rig: rig.page.locator(selector).scroll_into_view_if_needed()


@dataclass
class State:
    """One named kiosk state.

    Attributes:
        tab: The tab to open.
        before: Runs before the page loads.
        daemon: Changes the daemon once the tab is open.
        after: Page steps, run last.
        bare: Leave the deck, plates and homing as an unconfigured rig's.
    """

    tab: str = "run"
    before: Step = _nothing
    daemon: Step = _nothing
    after: Step = _nothing
    bare: bool = False


def _run(**changes: Any) -> Step:
    """Push a run status with these fields.

    Returns:
        The step.
    """
    fields: dict[str, Any] = {
        "status": "running",
        "message": "Running serial_dilution",
        "run_id": "r1",
        "filename": "serial_dilution.pipette",
        "started": True,
        "progress": 0.42,
    }
    return lambda rig: rig.push(RunStatus(**{**fields, **changes}))


PAUSED = _run(
    paused=True,
    message="Paused: Out of tips: load a full box in tipbox_a, tipbox_b, then Resume",
)
LONG = "Paused: " + "Load the second source plate, check the waste level, then " * 3


def _klippy(state: str, message: str = "") -> Step:
    """Set Klipper's state and push it.

    Returns:
        The step.
    """

    def step(rig: Rig) -> None:
        rig.machine.klippy_state, rig.machine.klippy_message = state, message
        rig.push()

    return step


_klipper_down = _klippy("shutdown", "Emergency stop: run FIRMWARE_RESTART")


def _safety_off(rig: Rig) -> None:
    """Turn the z_max safety off (issue #309); `set_safety` pushes it."""
    rig.plane.service.set_safety("z_max", enabled=False)


def _home_required(rig: Rig) -> None:
    _klipper_down(rig)
    rig.page.wait_for_selector("#faultBanner.active")
    rig.machine.set_homed(False)
    _klippy("ready")(rig)
    _push_toolhead(rig)


def _lost_tapd(rig: Rig) -> None:
    rig.page.evaluate("document.documentElement.classList.add('disconnected')")


def _failed_home(rig: Rig) -> None:
    rig.plane.service._last_job = {
        "filename": "home_all.gcode",
        "state": "cancelled",
        # Long on purpose: it once pushed Home under STOP (#355).
        "message": "Endstop z3 still triggered after retract; check the Z "
        "endstop wiring, then home all axes again",
    }
    rig.push()


def _not_homed(rig: Rig) -> None:
    rig.machine.set_homed(False)


def _plunger(rig: Rig) -> None:
    """A stage-2 plunger, homed part-way down (issue #372)."""
    rig.machine.axis_config = replace(  # type: ignore[misc]
        rig.machine.axis_config, pipette=PipetteAxis("P", 2, -68.0, 0.0)
    )
    rig.machine.plunger_homed = True
    rig.machine.positions["P"] = -12.4


def _plunger_jog(rig: Rig) -> None:
    """A volume typed into the Plunger card (issue #377)."""
    rig.page.fill("#plungerVolInput", "10")
    rig.page.locator("#movePlungerCard").scroll_into_view_if_needed()


def _shake(rig: Rig) -> None:
    """The Outputs view's Shake card, filled in (issue #379)."""
    rig.page.click('.move-view-btn[data-view="outputs"]')
    rig.page.fill("#shakeFreq", "1")
    rig.page.fill("#shakeRadius", "5")
    rig.page.fill("#shakeSeconds", "30")
    rig.page.locator("#shakeCard").scroll_into_view_if_needed()


def _no_plates(rig: Rig) -> None:
    rig.machine.axis_config = AxisConfig()  # type: ignore[misc]


def _no_connection(rig: Rig) -> None:
    rig.page.route_web_socket("**/ws/status", lambda ws: ws.close())


def _connection_lost_banner(rig: Rig) -> None:
    rig.page.locator("#connLostBanner.active").wait_for()  # shows after 2 s


def _home(rig: Rig) -> None:
    """Tap Home, then confirm it."""
    rig.page.click("#homeBtn")
    rig.page.locator("header").get_by_role("button", name="Yes, home").click()


def _home_refused(rig: Rig) -> None:
    rig.page.route(
        "**/home",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail": "Not connected to Moonraker"}',
        ),
    )


def _select_protocol(rig: Rig) -> None:
    rig.page.click('.protocol-item[data-filename="serial_dilution.pipette"]')


def _check(rig: Rig) -> None:
    _select_protocol(rig)
    rig.page.click("#checkBtn")
    rig.page.wait_for_selector("#findingsList .finding-item")


def _load(rig: Rig) -> None:
    _select_protocol(rig)
    rig.page.click("#loadBtn")
    rig.page.wait_for_selector("#protocolInfoCard:visible")


def _cal_session(step: str) -> Step:
    """Answer `GET /calibrate` with a session at `step`.

    Returns:
        The step.
    """
    done = {"travel_mm": 1.2345, "mass_g": 0.0101, "volume_ul": 10.12}
    index = 5 if step in {"preview", "commit"} else 2
    data = {
        "active": True,
        "step": step,
        "index": index,
        "targets_ul": [10.0, 30.0, 50.0, 70.0, 90.0],
        "points": [done] * index,
        "source": "reservoir",
        "dest": "balance",
        "config_category": "pipettes",
        "config_file": "p100.json",
    }
    body = json.dumps({"ok": True, "message": "", "data": data})

    def answer(route: Route) -> None:
        route.fulfill(content_type="application/json", body=body)

    return lambda rig: rig.page.route("**/calibrate", answer)


def _commands(rig: Rig) -> None:
    for line in ("vol_to_mm 10", "vol_to_mm nonsense"):
        rig.page.fill("#commandInput", line)
        rig.page.click("#commandSendBtn")
        rig.page.wait_for_timeout(200)


def _camera(rig: Rig) -> None:
    send = rig.moonraker.send_jsonrpc

    def send_jsonrpc(payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        if payload.get("method") == "server.webcams.list":
            cam = {"name": "deck", "enabled": True, "stream_url": CAMERA_URL}
            return {"result": {"webcams": [cam]}}
        return send(payload, timeout)

    rig.moonraker.send_jsonrpc = send_jsonrpc  # type: ignore[method-assign]
    rig.page.route(
        "**/webcam/?action=stream",
        lambda route: route.fulfill(content_type="image/svg+xml", body=CAMERA_SVG),
    )


STATES: dict[str, State] = {
    # Every page, nothing happening.
    "run": State(),
    "protocols": State("protocols"),
    "tips": State("tips"),
    "move": State("move"),
    "deck": State("deck"),
    "more": State("more"),
    "settings": State("settings"),
    "calibrate": State("calibrate"),
    "commands": State("commands"),
    # An unconfigured rig.
    "bare_protocols": State("protocols", bare=True),
    "bare_tips": State("tips", bare=True),
    "bare_move": State("move", bare=True),
    "bare_deck": State("deck", bare=True),
    # A run, start to end.
    "protocol_selected": State("protocols", after=_select_protocol),
    "protocol_checked": State("protocols", after=_check),
    "run_loaded": State("protocols", after=_load),
    "run_preparing": State(daemon=_run(started=False, progress=None)),
    "running": State(daemon=_run()),
    "running_camera": State(before=_camera, daemon=_run()),
    "camera_fullscreen": State(before=_camera, after=_click("#cameraPanel")),
    "paused": State(daemon=PAUSED),
    "paused_long": State(daemon=_run(paused=True, message=LONG)),
    "paused_long_camera": State(before=_camera, daemon=_run(paused=True, message=LONG)),
    "paused_cancel_confirm": State(daemon=PAUSED, after=_click("#pauseCancelBtn")),
    "paused_tips": State("tips", daemon=PAUSED),
    "paused_move": State("move", daemon=PAUSED),
    "done": State(
        daemon=_run(status="done", message="Protocol complete", progress=1.0)
    ),
    "run_error": State(
        daemon=_run(
            status="error",
            message="PLATE_MOVE refused: tip is below z_safe (Z=31.2, z_safe=0.0)",
        )
    ),
    # Faults.
    "klipper_shutdown": State(daemon=_klipper_down),
    "klipper_shutdown_move": State("move", daemon=_klipper_down),
    "klipper_error": State(
        daemon=_klippy(
            "error", "Option 'step_pin' in section 'stepper_x' must be specified"
        )
    ),
    "klipper_startup": State(daemon=_klippy("startup")),
    "home_required": State(daemon=_home_required),
    "stop_sent": State(after=_click("#stopBtn")),
    "safety_off": State(daemon=_safety_off),
    "safety_settings": State(
        "settings",
        daemon=_safety_off,
        after=_click('[data-safety="drawer_check"] button:text-is("Turn off")'),
    ),
    "stop_unavailable": State(after=_lost_tapd),
    "failed_home": State(daemon=_failed_home),
    "home_confirm": State(after=_click("#homeBtn")),
    "home_refused": State(before=_home_refused, after=_home),
    "reconnecting": State(before=_no_connection, after=_connection_lost_banner),
    "not_homed": State("move", before=_not_homed),
    "jog_refused": State("move", before=_not_homed, after=_click(".dpad-zminus")),
    "no_plates": State("move", before=_no_plates),
    "plunger_card": State(
        "move", before=_plunger, after=_scroll_to("#movePlungerCard")
    ),
    "plunger_jog": State("move", before=_plunger, after=_plunger_jog),
    "move_outputs": State("move", after=_click('.move-view-btn[data-view="outputs"]')),
    "move_shake": State("move", after=_shake),
    # Config locked by a run.
    "locked_tips": State("tips", daemon=_run()),
    "locked_settings": State("settings", daemon=_run()),
    "locked_calibrate": State("calibrate", daemon=_run()),
    "locked_commands": State("commands", daemon=_run()),
    # Other interactions.
    "deck_selected": State("deck", after=_click('.deck-tile[data-name="reservoir"]')),
    "deck_tipbox": State("deck", after=_click('.deck-tile[data-name="tipbox_a"]')),
    "pipette_switcher": State(after=_click("#pipettePill")),
    "command_results": State("commands", after=_commands),
    "calibrate_dispense": State("calibrate", before=_cal_session("dispense")),
    "calibrate_record": State("calibrate", before=_cal_session("record")),
    "calibrate_commit": State("calibrate", before=_cal_session("commit")),
}


def _populate(plane: LiveControlPlane) -> None:
    """Give the rig a full deck, six plates and homed axes."""
    locations = plane.service._autopipette.location_manager
    deck = [
        # Wells run toward X0 from a plate's origin: 11 columns x 9 mm.
        ("tipbox_a", "tipbox", 120.0, 60.0, 8, 12),
        ("tipbox_b", "tipbox", 120.0, 200.0, 8, 12),
        ("waste", "waste_container", 360.0, 60.0, 1, 1),
        ("reservoir", "singleton", 360.0, 200.0, 1, 1),
        ("sample_plate_with_a_long_name", "array", 250.0, 60.0, 8, 12),
        ("dilution_plate", "array", 250.0, 200.0, 8, 12),
    ]
    for name, kind, x, y, rows, cols in deck:
        well = Well(
            coor=Coordinate(x=x, y=y, z=20.0),
            dip_top=5.0,
            strategy_type=StrategyType.SIMPLE,
        )
        locations.set_plate(
            name,
            PlateParams(
                plate_type=kind,
                well_template=well,
                num_row=rows,
                num_col=cols,
                spacing_row=9.0,
                spacing_col=9.0,
            ),
        )
    locations.tipbox_manager.set_consumed("tipbox_a", set(range(30)))
    locations.tipbox_manager.return_tip("tipbox_a", 30)

    state = plane.service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    names = [f"plate{n}" for n in range(1, 7)]
    state.axis_config = AxisConfig(  # type: ignore[misc]
        plates=tuple(
            PlateAxis(name, letter, 0.0, 407.0, (0.0, 162.0, 407.0))
            for name, letter in zip(names, "UVWABC", strict=True)
        ),
        z_safe=0.0,
        park_tol=0.1,
        outputs=(Output("nitrogen", "output_pin"), Output("fan", "fan_generic")),
        limit_velocity=50.0,
        limit_accel=500.0,
        plate_shake=True,
    )
    state.output_values = {"nitrogen": 1.0, "fan": 0.4}
    state.homed_plates = set(names)
    state.positions = dict.fromkeys("UVWABC", 0.0) | {"Z": 0.0}
    state.set_homed(True)


def _push_toolhead(rig: Rig) -> None:
    """Send the live position and homed axes, as Moonraker would."""
    axes = "xyz" if rig.machine.is_homed() else ""
    rig.moonraker.trigger_notification(
        "notify_status_update",
        [{"toolhead": {"position": [150, 150, 0, 0], "homed_axes": axes}}, 1.0],
    )


@pytest.fixture(scope="session")
def browser_type_launch_args(
    browser_type_launch_args: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    """Launch Chromium with a rig's scrollbars and only a rig's fonts.

    Playwright hides scrollbars by default; on a rig one takes 16 px of the
    page's width.

    Returns:
        The launch arguments, with `FONTCONFIG_FILE` set when the DejaVu
        fonts are installed here.
    """
    browser_type_launch_args = {
        **browser_type_launch_args,
        "ignore_default_args": ["--hide-scrollbars"],
    }
    if not (FONT_DIR / "DejaVuSans.ttf").exists():
        return browser_type_launch_args
    root = tmp_path_factory.mktemp("rig-fonts")
    fonts = root / "fonts"
    fonts.mkdir()
    for name in RIG_FONTS:
        source = FONT_DIR / f"{name}.ttf"
        if source.exists():
            (fonts / source.name).symlink_to(source)
    conf = root / "fonts.conf"
    conf.write_text(
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "fonts.dtd"><fontconfig>'
        f"<dir>{fonts}</dir><cachedir>{root / 'cache'}</cachedir>"
        "<alias><family>sans-serif</family><prefer><family>DejaVu Sans</family>"
        "</prefer></alias><alias><family>monospace</family><prefer>"
        "<family>DejaVu Sans Mono</family></prefer></alias></fontconfig>"
    )
    env = {**os.environ, "FONTCONFIG_FILE": str(conf)}
    return {**browser_type_launch_args, "env": env}


@pytest.fixture
def gallery_protocols(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A protocol directory holding `PROTOCOLS`.

    Returns:
        The directory.
    """
    root = tmp_path / "gallery_protocols"
    for name, text in PROTOCOLS.items():
        path = root / f"{name}.pipette"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", root)
    return root


def _open(rig: Rig, server: LiveKioskServer, state: State) -> None:
    if not state.bare:
        _populate(rig.plane)
    state.before(rig)
    rig.page.goto(server.url)
    rig.page.wait_for_timeout(300)
    if state.tab != "run":
        open_page(rig.page, state.tab)
    if not state.bare:
        _push_toolhead(rig)
    rig.page.wait_for_timeout(300)
    state.daemon(rig)
    rig.page.wait_for_timeout(200)
    state.after(rig)
    rig.page.wait_for_timeout(400)  # let the just-triggered render settle


def _full_scroll(page: Page, path: Path) -> None:
    """Screenshot the active page unrolled to its full content height."""
    height = page.evaluate(
        "() => { const p = document.querySelector('.page.active');"
        " return innerHeight + p.scrollHeight - p.clientHeight; }"
    )
    page.set_viewport_size({"width": KIOSK["width"], "height": int(height)})
    page.wait_for_timeout(100)
    page.screenshot(path=path)
    page.set_viewport_size(KIOSK)


def test_capture(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
    gallery_protocols: Path,
    pytestconfig: pytest.Config,
) -> None:
    """Save one state (`--capture-page`) to `--capture-out`."""
    del gallery_protocols
    name = pytestconfig.getoption("capture_page")
    if not name:
        pytest.skip("pass --capture-page=<name> to run this (see STATES)")
    if name not in STATES:
        pytest.fail(f"Unknown --capture-page {name!r}; choices: {sorted(STATES)}")
    page.set_viewport_size(KIOSK)
    _open(Rig(page, live_control_plane), live_kiosk_server_with_moonraker, STATES[name])
    out = Path(str(pytestconfig.getoption("capture_out")))
    page.screenshot(path=out)
    print(f"\nSaved {name!r} screenshot to {out}")


@pytest.mark.parametrize("name", STATES)
def test_capture_all(
    name: str,
    browser: Browser,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
    gallery_protocols: Path,
    pytestconfig: pytest.Config,
) -> None:
    """Save one state's PNGs and measurements under `--capture-all`."""
    del gallery_protocols
    target = pytestconfig.getoption("capture_all")
    if not target:
        pytest.skip("pass --capture-all=<dir> to run this")
    out = Path(str(target))
    for folder in ("1x", "2x", "full", "dark", "desktop", "measured"):
        (out / folder).mkdir(parents=True, exist_ok=True)

    context = browser.new_context(viewport=KIOSK, device_scale_factor=2)
    page = context.new_page()
    _open(Rig(page, live_control_plane), live_kiosk_server_with_moonraker, STATES[name])
    page.screenshot(path=out / "2x" / f"{name}.png")
    page.screenshot(path=out / "1x" / f"{name}.png", scale="css")
    measured = page.evaluate(MEASURE, LIMITS)
    (out / "measured" / f"{name}.json").write_text(json.dumps(measured, indent=1))
    _full_scroll(page, out / "full" / f"{name}.png")
    page.evaluate("document.documentElement.classList.add('theme-dark')")
    page.wait_for_timeout(300)  # let the buttons' colour transitions finish
    page.screenshot(path=out / "dark" / f"{name}.png", scale="css")
    page.evaluate("document.documentElement.classList.remove('theme-dark')")
    page.set_viewport_size(DESKTOP)
    page.evaluate("document.documentElement.classList.add('desktop-mode')")
    page.wait_for_timeout(100)
    page.screenshot(path=out / "desktop" / f"{name}.png", scale="css")
    context.close()


def test_report(pytestconfig: pytest.Config) -> None:
    """Collect every state's measurements into `report.md`/`report.json`."""
    target = pytestconfig.getoption("capture_all")
    if not target:
        pytest.skip("pass --capture-all=<dir> to run this")
    out = Path(str(target))
    states: dict[str, Any] = {
        path.stem: json.loads(path.read_text())
        for path in sorted((out / "measured").glob("*.json"))
        if path.stem in STATES
    }
    (out / "report.json").write_text(json.dumps(states, indent=1))
    kinds = ("smallTargets", "smallText", "lowContrast", "clippedText", "belowFold")
    lines = [
        f"# Kiosk gallery report (targets < {LIMITS['target']} px, "
        f"text < {LIMITS['text']} px, contrast below WCAG AA)",
        "",
        "| State | Content / view px | Overflow x | " + " | ".join(kinds) + " |",
        "|---|---|---|" + "---|" * len(kinds),
    ]
    for name, m in states.items():
        counts = " | ".join(str(sum(i["count"] for i in m[kind])) for kind in kinds)
        overflow = "yes" if m["horizontalOverflow"] else ""
        size = f"{m['contentHeight']} / {m['viewHeight']}"
        lines.append(f"| {name} | {size} | {overflow} | {counts} |")
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print(f"\nWrote {out / 'report.md'} ({len(states)} states)")


def test_serve(
    page: Page,
    live_kiosk_server_with_moonraker: LiveKioskServer,
    live_control_plane: LiveControlPlane,
    gallery_protocols: Path,
    pytestconfig: pytest.Config,
) -> None:
    """Keep the fake-backed kiosk up until Ctrl-C (`--capture-serve`).

    Applies the state's daemon side. Its page steps (a click, a mocked
    route) belong to whichever browser drives it.
    """
    del gallery_protocols
    name = pytestconfig.getoption("capture_serve")
    if not name:
        pytest.skip("pass --capture-serve=<state> to run this")
    rig = Rig(page, live_control_plane)
    if not STATES[name].bare:
        _populate(live_control_plane)
        _push_toolhead(rig)
    STATES[name].daemon(rig)
    print(f"\nKiosk at {live_kiosk_server_with_moonraker.url} (Ctrl-C to stop)")
    while True:
        time.sleep(1)
