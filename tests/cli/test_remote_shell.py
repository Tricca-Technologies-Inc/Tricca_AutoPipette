"""Tests for the actual `tap` CLI (`cli/remote_shell.py`) against a real,
in-process control plane.

`RemoteTapShell` owns no domain/Moonraker objects of its own -- every
`do_*` is a hand-written method that builds a `ControlRequests` request and
dispatches it through the shared `_call_and_print`/`_send` helpers. What a
request-builder-level test can't exercise honestly is the *client-side
reaction* to what comes back over the wire: `_on_run_status` reacts to
real `notify_run_status` pushes (issue #37's specific
ask), and `_call_and_print`/`_send` react to a real JSON-RPC error frame,
not a canned one. Every test here drives a real `RemoteTapShell` against a
real `ControlServer` (`tests/support/live_control_plane.py`, via the
`live_control_plane` fixture in `tests/conftest.py`) over a real localhost
socket -- no mocking at the `send_jsonrpc` boundary.

`cli/tap_shell.py` and its `commands/*.py` CommandSets were removed in issue
#39 once `RemoteTapShell` reached full command parity: this file only
covers `RemoteTapShell`, the actual `tap` CLI.
"""

from __future__ import annotations

import io
import json
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from support.live_control_plane import LiveControlPlane
from support.polling import poll_until

from tricca_autopipette.cli import remote_shell as remote_shell_module
from tricca_autopipette.cli.remote_shell import RemoteTapShell
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.core.pipette_models import TipState
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    Output,
    PipetteAxis,
    PlateAxis,
)
from tricca_autopipette.daemon.service import RunStatus


@pytest.fixture
def shell(live_control_plane: LiveControlPlane) -> Iterator[RemoteTapShell]:
    """A `RemoteTapShell` connected to a real, in-process control plane.

    `stdout` is swapped for a plain `io.StringIO()` rather than left as
    cmd2's default (`sys.stdout`) captured via pytest's `capsys`: cmd2 reads
    `self.stdout` fresh on every `poutput()` call, but `self.stdout` itself
    is a snapshot taken once, here during fixture *setup* -- pytest's capsys
    swaps in a distinct stdout proxy per test phase (setup/call/teardown),
    so a snapshot taken during setup silently stops matching the proxy
    `capsys.readouterr()` reads from during the test's own call phase. A
    plain `io.StringIO()` sidesteps that entirely. `perror` (stderr) has no
    such problem -- it looks up `sys.stderr` fresh each call rather than a
    cached attribute -- so stderr-focused tests below use `capsys` directly.

    Yields:
        The connected shell, torn down via `postloop()` after the test.
    """
    tap = RemoteTapShell(live_control_plane.url)
    tap.stdout = io.StringIO()
    tap.preloop()
    assert tap.client.is_connected()
    tap.stdout = io.StringIO()  # discard preloop's own "Connecting.../Connected."
    yield tap
    tap.postloop()


def _output(shell: RemoteTapShell) -> str:
    """Read everything written to `shell.stdout` so far.

    `Cmd.stdout` is typed as the more general `TextIO`; the `shell` fixture
    always sets it to a real `io.StringIO()`, so narrowing here is safe.

    Returns:
        Everything written to `shell.stdout` since it was created.
    """
    stream = shell.stdout
    assert isinstance(stream, io.StringIO)
    return stream.getvalue()


@pytest.fixture
def protocol_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect `DefaultPaths.DIR_PROTOCOL` to an empty temp dir for the test.

    `AutoPipetteService.start_run` reads this class attribute fresh on every
    call, so patching it for the duration of one test is enough -- no need
    to thread a protocols-dir override through the service/fixture chain the
    way `gcode_path`/`locations_dir` already are in `tests/conftest.py`.

    Returns:
        The empty temp dir now patched in as the protocols directory.
    """
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
    return tmp_path


class TestConnectionLifecycle:
    def test_preloop_connects_and_reports_success(
        self, live_control_plane: LiveControlPlane, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tap = RemoteTapShell(live_control_plane.url)
        tap.preloop()
        try:
            assert tap.client.is_connected()
            assert "Connected." in capsys.readouterr().out
        finally:
            tap.postloop()

    def test_preloop_reports_failure_when_daemon_unreachable(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(remote_shell_module, "WEBSOCKET_TIMEOUT_SECONDS", 0.3)
        # Nothing listens on this port -- connection is refused immediately.
        tap = RemoteTapShell("ws://127.0.0.1:1/control")
        tap.preloop()
        try:
            assert not tap.client.is_connected()
            assert "Failed to connect" in capsys.readouterr().err
        finally:
            tap.postloop()

    def test_postloop_disconnects(self, live_control_plane: LiveControlPlane) -> None:
        tap = RemoteTapShell(live_control_plane.url)
        tap.preloop()
        assert tap.client.is_connected()

        tap.postloop()

        assert not tap.client.is_connected()

    def test_preloop_identifies_the_connection_as_tap(
        self, live_control_plane: LiveControlPlane
    ) -> None:
        """`preloop` sends `daemon.identify("tap")` so the server's RPC log
        can attribute this connection's later calls (issue #53).
        """
        tap = RemoteTapShell(live_control_plane.url)
        tap.preloop()
        try:
            # tests/ disables reportPrivateUsage (see pyproject.toml) --
            # reaching into the live server's client registry to observe
            # the identity `preloop` just sent is deliberate white-box
            # testing, the same style `live_control_plane.py` itself uses.
            server = live_control_plane._server  # pyright: ignore[reportPrivateUsage]
            assert server is not None
            assert "tap" in server._clients.values()  # pyright: ignore[reportPrivateUsage]
        finally:
            tap.postloop()

    def test_preloop_prints_the_splash_banner(
        self, live_control_plane: LiveControlPlane, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`preloop` prints the ported `TAP_CLR_BANNER` before connecting."""
        tap = RemoteTapShell(live_control_plane.url)
        tap.preloop()
        try:
            # A literal (non-rich-markup) fragment of the ASCII art -- stable
            # across rendering, unlike the `[bold ...]` tags around it.
            assert "___(_)__________" in capsys.readouterr().out
        finally:
            tap.postloop()

    def test_preloop_prints_the_pipette_host_below_the_banner(
        self, live_control_plane: LiveControlPlane, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The pipette's configured Moonraker host prints after connecting.

        `live_control_plane`'s underlying `service` fixture is built with
        `connect_websocket=False` (see `tests/conftest.py`), so `tapd` has no
        live Moonraker connection here -- the line falls back to the
        "configured but not connected" form (Q6 of the design).
        """
        tap = RemoteTapShell(live_control_plane.url)
        host = live_control_plane.service.hostname
        tap.preloop()
        try:
            out = capsys.readouterr().out
            assert f"Pipette: {host} (not connected)" in out
        finally:
            tap.postloop()

    def test_pipette_status_line_is_skipped_if_the_rpc_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No "Pipette: ..." line, and no crash, if `tapd` is unreachable."""
        monkeypatch.setattr(remote_shell_module, "WEBSOCKET_TIMEOUT_SECONDS", 0.3)
        tap = RemoteTapShell("ws://127.0.0.1:1/control")
        tap.preloop()
        try:
            assert "Pipette:" not in capsys.readouterr().out
        finally:
            tap.postloop()


class TestReconnect:
    def test_reconnect_refreshes_the_pipette_status_line(
        self, shell: RemoteTapShell
    ) -> None:
        """`reconnect` re-fetches and reprints the pipette host line.

        `shell`'s underlying service has no Moonraker client (see the
        `service` fixture), so `ws.reconnect` itself errors server-side --
        the status line should still refresh regardless of whether the
        reconnect attempt it followed succeeded.
        """
        shell.onecmd_plus_hooks("reconnect")

        assert "Pipette:" in _output(shell)


class TestRunLifecycleAlerts:
    """The alert-driven state handling issue #37 specifically calls out."""

    def test_do_run_renders_the_reply_and_pushes_a_running_alert(
        self, shell: RemoteTapShell, protocol_dir: Path
    ) -> None:
        (protocol_dir / "smoke.pipette").write_text('gcode_print "hi"\n')

        shell.onecmd_plus_hooks("run smoke.pipette")

        # 1. The direct run.start reply, rendered synchronously by
        #    _call_and_print.
        assert "running: Running smoke.pipette" in _output(shell)

        # 2. The daemon's own notify_run_status broadcast, delivered
        #    asynchronously and rendered by _on_run_status -> add_alert --
        #    the part a request-builder-level test can't reach at all.
        assert poll_until(
            lambda: any(
                a.msg and "[run:running] Running smoke.pipette" in a.msg
                for a in shell._alert_queue
            )
        )

    def test_do_run_surfaces_a_missing_protocol_file_as_a_real_rpc_error(
        self,
        shell: RemoteTapShell,
        protocol_dir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        del protocol_dir  # exists (redirected), just empty
        capsys.readouterr()

        shell.onecmd_plus_hooks("run does_not_exist.pipette")

        err = capsys.readouterr().err
        assert "Protocol not found" in err
        assert "does_not_exist.pipette" in err

    def test_do_run_without_a_filename_reports_usage_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("run")

        assert "Usage: run <filename>" in capsys.readouterr().err


class TestRunStatusNamesTheProtocol:
    """``run_status`` names the protocol, as the kiosk does (issue #275)."""

    def test_a_finished_run_is_named(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        live_control_plane.service._current = RunStatus(
            status="done",
            message="Protocol completed successfully",
            filename="examples/a.pipette",
        )

        shell.onecmd_plus_hooks("run_status")

        assert "done: Protocol completed successfully (examples/a.pipette)" in _output(
            shell
        )


class TestPausedRunAlert:
    """A paused run's ``notify_run_status`` reaches ``tap`` as an alert."""

    def test_the_pause_reason_is_shown(self, shell: RemoteTapShell) -> None:
        shell._on_run_status({
            "status": "running",
            "message": "Paused: Out of tips: load a full box in tb, then Resume",
            "paused": True,
        })

        assert any(a.msg and "Paused: Out of tips" in a.msg for a in shell._alert_queue)


class TestLastJobAlert:
    """A failed immediate job (issue #187) reaches ``tap`` as an alert."""

    def test_a_failed_job_shows_klippers_message_once(
        self, shell: RemoteTapShell
    ) -> None:
        push = {
            "status": "idle",
            "message": "",
            "last_job": {
                "filename": "home_all.gcode",
                "state": "cancelled",
                "message": "Endstop z3 still triggered after retract",
            },
        }
        shell._on_run_status(push)
        shell._on_run_status(push)  # a later push, e.g. a pipette swap

        shown = [
            a.msg
            for a in shell._alert_queue
            if a.msg
            and "home_all.gcode cancelled: Endstop z3 still triggered after retract"
            in a.msg
        ]
        assert len(shown) == 1

    def test_a_completed_job_and_an_unchanged_run_say_nothing(
        self, shell: RemoteTapShell
    ) -> None:
        # Every immediate job now ends in a push; only news is shown.
        idle = {"status": "idle", "message": ""}
        shell._on_run_status(idle)
        before = len(shell._alert_queue)

        shell._on_run_status({
            **idle,
            "last_job": {"filename": "a.gcode", "state": "completed", "message": ""},
        })
        shell._on_run_status({**idle, "last_job": None})

        assert len(shell._alert_queue) == before


class TestKlippyStateAlert:
    """Klipper leaving or regaining ``ready`` reaches ``tap`` (issue #258)."""

    def test_a_shutdown_and_recovery_are_each_shown_once(
        self, shell: RemoteTapShell
    ) -> None:
        idle = {"status": "idle", "message": "", "klippy_state": "ready"}
        shell._on_run_status(idle)
        before = len(shell._alert_queue)
        down = {**idle, "klippy_state": "shutdown", "klippy_message": "Emergency stop"}

        shell._on_run_status(down)
        shell._on_run_status(down)
        shell._on_run_status(idle)

        alerts = [a.msg for a in list(shell._alert_queue)[before:]]
        assert alerts == ["[klipper:shutdown] Emergency stop", "[klipper:ready]"]

    def test_a_klipper_not_yet_heard_from_is_shown(self, shell: RemoteTapShell) -> None:
        # Issue #303: tapd reports `unknown` until Moonraker says anything.
        before = len(shell._alert_queue)

        shell._on_run_status({
            "status": "idle",
            "message": "",
            "klippy_state": "unknown",
        })

        alerts = [a.msg for a in list(shell._alert_queue)[before:]]
        assert "[klipper:unknown]" in alerts


class TestValidateCommand:
    """Issue #36: `validate <file>` dry-runs a protocol over the control plane."""

    def test_validate_reports_findings_without_homing_or_blocking(
        self, shell: RemoteTapShell, protocol_dir: Path
    ) -> None:
        (protocol_dir / "check.pipette").write_text("move_loc missing\nbreak\n")

        # live_control_plane's `service` fixture starts unhomed -- a real
        # `run` of this file would raise NotHomedError before even reaching
        # the bad location; `validate` must not.
        shell.onecmd_plus_hooks("validate check.pipette")

        output = _output(shell)
        assert "2 finding(s)" in output
        assert "missing is not a named location" in output
        assert "[info]" in output  # the break line
        assert "NotHomedError" not in output

    def test_validate_clean_file_reports_no_issues(
        self, shell: RemoteTapShell, protocol_dir: Path
    ) -> None:
        (protocol_dir / "clean.pipette").write_text('gcode_print "hi"\n')

        shell.onecmd_plus_hooks("validate clean.pipette")

        assert "No issues found." in _output(shell)

    def test_validate_prints_the_protocol_description(
        self, shell: RemoteTapShell, protocol_dir: Path
    ) -> None:
        (protocol_dir / "d.pipette").write_text('# Fill the plate.\ngcode_print "hi"\n')

        shell.onecmd_plus_hooks("validate d.pipette")

        assert "Fill the plate." in _output(shell)

    def test_validate_without_a_filename_reports_usage_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("validate")

        assert "Usage: validate <filename>" in capsys.readouterr().err


class TestStructuredCommands:
    """One passing and one failing round trip through a hand-written `do_*`."""

    def test_wait_dispatches_through_the_handler(self, shell: RemoteTapShell) -> None:
        shell.onecmd_plus_hooks("wait 5")

        assert "Wait: 5 ms" in _output(shell)

    def test_move_without_homing_surfaces_the_real_interlock_error(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # live_control_plane's underlying `service` fixture starts unhomed
        # (FakeMoonrakerState(homed=False)) -- this is the real
        # require_homed decorator raising NotHomedError inside the daemon,
        # not a canned client-side response.
        capsys.readouterr()

        shell.onecmd_plus_hooks("move 10 10 10")

        err = capsys.readouterr().err
        assert "NotHomedError" not in err  # message only (issue #283)
        assert "not homed" in err


class TestReporting:
    """`ls`/`list_liquids` rendering real data fetched over the wire."""

    def test_ls_system_renders_the_real_default_config(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("ls system")

        # The exact table layout is build_system_table's concern (already
        # covered where that's tested); this just confirms the real
        # config.system_summary round trip reached the renderer at all.
        assert _output(shell).strip() != ""

    def test_ls_system_reports_extra_axes_not_configured(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("ls system")

        out = _output(shell)
        assert "Plates" in out
        assert "not configured" in out

    def test_ls_system_renders_discovered_extra_axes(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        live_control_plane.service.moonraker_state.axis_config = AxisConfig(  # type: ignore[union-attr]
            plates=(PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),),
            z_safe=0.0,
            park_tol=0.1,
            pipette=PipetteAxis("P", 2, -60.0, 0.0),
        )

        shell.onecmd_plus_hooks("ls system")

        out = _output(shell)
        assert "plate2 (V)" in out
        assert "0 to 350 mm, tip-safe at 0, 120, 350" in out
        assert "z_safe 0, park_tol 0.1" in out
        assert "P, stage 2, -60 to 0 mm" in out

    def test_list_liquids_reports_the_active_liquid(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("list_liquids")

        assert "Active liquid:" in _output(shell)


class TestRpcErrorSurfacing:
    """A control command failing for a reason unrelated to run lifecycle."""

    def test_do_stop_with_no_moonraker_connection_reports_the_real_error(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The underlying service was built with connect_websocket=False
        # (tests/conftest.py's `service` fixture) -- emergency_stop's
        # RuntimeError ("no connected WebSocket client") is real, not
        # injected for this test.
        capsys.readouterr()

        shell.onecmd_plus_hooks("stop")

        assert "WebSocket not connected" in capsys.readouterr().err


class TestUtilityCommands:
    def test_webcam_prints_the_url_moonraker_reports(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        client = FakeWebSocketClient(connected=True)
        client.queue_response({
            "result": {
                "webcams": [
                    {
                        "name": "deck",
                        "enabled": True,
                        "stream_url": "/webcam/?action=stream",
                        "snapshot_url": "",
                    }
                ]
            }
        })
        live_control_plane.service.client = client  # type: ignore[assignment]

        shell.onecmd_plus_hooks("webcam")

        hostname = live_control_plane.service.hostname
        assert f"http://{hostname}/webcam/?action=stream" in _output(shell)

    def test_webcam_without_a_camera_says_so(self, shell: RemoteTapShell) -> None:
        shell.onecmd_plus_hooks("webcam")

        assert "No camera configured" in _output(shell)

    def test_mm_to_vol_rejects_a_non_numeric_argument_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # do_mm_to_vol parses its argument itself before sending
        # anything -- no round trip to the daemon for this one.
        capsys.readouterr()

        shell.onecmd_plus_hooks("mm_to_vol not-a-number")

        assert "Invalid travel value" in capsys.readouterr().err

    def test_mm_to_vol_rejects_a_negative_value_server_side(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("mm_to_vol -5")

        assert "cannot be negative" in _output(shell).lower()


class TestWebSocketDiagnostics:
    """The `ws.*` diagnostics/reporting group -- entirely hand-written,

    entirely unexercised before this PR.
    """

    def test_ws_status_reports_no_moonraker_client_configured(
        self, shell: RemoteTapShell
    ) -> None:
        # connect_websocket=False in the underlying `service` fixture, so
        # `self.client is None` server-side -- a real, not injected, state.
        shell.onecmd_plus_hooks("ws_status")

        out = _output(shell).lower()
        assert "not initialized" in out
        # Still reports the configured URI even with no live client.
        assert "configured server:" in out

    def test_ping_surfaces_the_real_not_connected_error(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("ping")

        assert "not connected" in capsys.readouterr().err.lower()

    def test_send_rejects_invalid_json_params_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("send server.info not-valid-json")

        assert "Invalid JSON" in capsys.readouterr().err

    def test_subscribe_without_a_method_reports_usage_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("subscribe")

        assert "Usage: subscribe <method>" in capsys.readouterr().err

    def test_clients_lists_this_connection_as_tap(self, shell: RemoteTapShell) -> None:
        # The `shell` fixture's own `preloop()` already sent
        # `daemon.identify("tap")` (issue #53) -- this is the real
        # `daemon.clients` (issue #59) round trip reflecting that back.
        shell.onecmd_plus_hooks("clients")

        assert "tap" in _output(shell)

    def test_reconnect_surfaces_the_real_no_client_error(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("reconnect")

        # No Moonraker WebSocketClient exists at all in this service
        # (connect_websocket=False), so reconnect_websocket's own
        # precondition check is what's really being exercised here.
        assert capsys.readouterr().err != ""


class TestLsReporting:
    def test_ls_locs_reports_an_empty_deck(self, shell: RemoteTapShell) -> None:
        shell.onecmd_plus_hooks("ls locs")

        assert "No locations defined." in _output(shell)

    def test_ls_unknown_category_reports_the_valid_choices_locally(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()

        shell.onecmd_plus_hooks("ls nonsense")

        err = capsys.readouterr().err
        assert "Unknown category" in err
        assert "locs, plates, liquids, system" in err


class TestSetConfig:
    """``set_config`` end to end: tap -> control plane -> config writer."""

    @pytest.fixture
    def local_liquids(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        local = tmp_path / "local_liquids"
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_LIQUIDS", local)
        return local

    def test_writes_the_value_to_the_local_copy(
        self, shell: RemoteTapShell, local_liquids: Path
    ) -> None:
        shell.onecmd_plus_hooks("set_config liquids water.json density_g_ml 1.2")

        saved = json.loads((local_liquids / "water.json").read_text())
        assert saved["density_g_ml"] == 1.2  # ruff:ignore[float-equality-comparison]
        assert "water.json" in _output(shell)

    def test_unquoted_text_is_a_string_value(
        self, shell: RemoteTapShell, local_liquids: Path
    ) -> None:
        shell.onecmd_plus_hooks("set_config liquids water.json description tap water")

        saved = json.loads((local_liquids / "water.json").read_text())
        assert saved["description"] == "tap water"

    def test_rejected_write_is_reported_and_nothing_is_written(
        self, shell: RemoteTapShell, local_liquids: Path
    ) -> None:
        shell.onecmd_plus_hooks("set_config liquids water.json density_g_ml dense")

        assert "would not load" in _output(shell)
        assert not (local_liquids / "water.json").exists()

    def test_write_while_a_run_is_active_is_refused_with_the_reason(
        self,
        shell: RemoteTapShell,
        live_control_plane: LiveControlPlane,
        local_liquids: Path,
    ) -> None:
        live_control_plane.service._current = RunStatus(
            status="running", filename="a.pipette"
        )

        shell.onecmd_plus_hooks("set_config liquids water.json density_g_ml 1.2")

        assert "locked while a protocol is running" in _output(shell)
        assert not (local_liquids / "water.json").exists()


class TestLiveConfigCommands:
    """Load/unload/switch commands end to end (issue #33 slice b)."""

    def test_unload_liquid(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        shell.onecmd_plus_hooks("unload_liquid methanol")

        assert "Unloaded liquid: methanol" in _output(shell)
        liquids = live_control_plane.service._autopipette.system_config.liquids
        assert "methanol" not in liquids

    def test_load_pipette(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        shell.onecmd_plus_hooks("load_pipette default_pipette.json")

        assert "Home the machine before moving" in _output(shell)

    def test_switch_system(
        self,
        shell: RemoteTapShell,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        system = tmp_path / "system"
        system.mkdir()
        shutil.copy(DefaultPaths.DIR_LOCAL_SYSTEM / "default_system.json", system)
        (system / "other.json").write_text(
            json.dumps({"extends": "default_system.json", "system_name": "Other"})
        )
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_SYSTEM", system)

        shell.onecmd_plus_hooks("switch_system other.json")

        assert "Switched to system profile other.json" in _output(shell)
        assert (system / "active.json").resolve().name == "other.json"

    def test_settings_lists_each_field_with_its_set_config_arguments(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("settings")

        out = _output(shell)
        assert "set_config liquids water.json speed_aspirate" in out
        assert "syringe.max_volume_ul = 100.0  [1..1000]" in out


class TestCalibrate:
    """``calibrate`` end to end: tap -> control plane -> session -> writer."""

    @pytest.fixture
    def cal_shell(
        self,
        live_control_plane_with_plates: LiveControlPlane,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> Iterator[RemoteTapShell]:
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PIPETTE", tmp_path / "pipettes")
        service = live_control_plane_with_plates.service
        service.moonraker_state.set_homed(True)  # type: ignore[union-attr]
        service._autopipette.state.tip_state = TipState.ATTACHED
        tap = RemoteTapShell(live_control_plane_with_plates.url)
        tap.stdout = io.StringIO()
        tap.preloop()
        tap.stdout = io.StringIO()
        yield tap
        tap.postloop()

    def test_a_whole_session_saves_the_curve_locally(
        self, cal_shell: RemoteTapShell, tmp_path: Path
    ) -> None:
        for line in (
            "calibrate start plate_a plate_a --volumes 20 40",
            "calibrate dispense",
            "calibrate record 0.0195",
            "calibrate dispense",
            "calibrate record 0.0402",
            "calibrate preview",
            "calibrate commit",
        ):
            cal_shell.onecmd_plus_hooks(line)

        saved = json.loads((tmp_path / "pipettes" / "p100_vertical.json").read_text())
        assert saved["syringe"]["calibration_volumes"] == pytest.approx([19.5, 40.2])
        out = _output(cal_shell)
        assert "Fit: travel_mm" in out
        assert "Saved 2-point calibration" in out

    def test_an_out_of_order_step_is_refused_with_the_next_step(
        self, cal_shell: RemoteTapShell
    ) -> None:
        cal_shell.onecmd_plus_hooks("calibrate start plate_a plate_a --volumes 20 40")
        cal_shell.onecmd_plus_hooks("calibrate record 0.02")

        assert "next calibration step is 'dispense'" in _output(cal_shell)

    def test_help_warns_the_curve_is_keyed_by_filename(
        self, cal_shell: RemoteTapShell
    ) -> None:
        cal_shell.onecmd_plus_hooks("help calibrate")

        assert "recalibrate after swapping a syringe" in _output(cal_shell)


class TestPlateCommands:
    """`plate_move`/`plates_out`/`plates` over the wire (issue #143)."""

    @pytest.fixture
    def plates(self, live_control_plane: LiveControlPlane) -> FakeMoonrakerState:
        fake = live_control_plane.service.moonraker_state
        assert isinstance(fake, FakeMoonrakerState)
        fake.axis_config = AxisConfig(  # type: ignore[misc]
            plates=(PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),),
            z_safe=0.0,
            park_tol=0.1,
        )
        fake.set_homed(True)
        fake.homed_plates = {"plate2"}
        return fake

    @pytest.mark.usefixtures("plates")
    def test_plate_move_and_plates_out_reach_the_daemon(
        self, shell: RemoteTapShell
    ) -> None:
        shell.onecmd_plus_hooks("plate_move V 120 --speed 30")
        shell.onecmd_plus_hooks("plates_out")

        out = _output(shell)
        assert "Moving plate2 to 120 mm" in out
        assert "Moving every plate out" in out

    @pytest.mark.usefixtures("plates")
    def test_plate_shake_refusal_reaches_tap(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Issue #379: this fake Klipper has no PLATE_SHAKE macro.
        capsys.readouterr()
        shell.onecmd_plus_hooks("plate_shake V --freq 1 --radius 5 --seconds 3")
        assert "not available" in capsys.readouterr().err

    @pytest.mark.usefixtures("plates")
    def test_plate_move_refusal_is_surfaced(
        self, shell: RemoteTapShell, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capsys.readouterr()
        shell.onecmd_plus_hooks("plate_move plate2 999")
        assert "outside" in capsys.readouterr().err

    def test_plates_renders_a_status_table(
        self, shell: RemoteTapShell, plates: FakeMoonrakerState
    ) -> None:
        plates.positions = {"V": 120.0}

        shell.onecmd_plus_hooks("plates")

        out = _output(shell)
        assert "plate2" in out
        assert "120" in out
        assert "Tip-safe" in out

    @pytest.mark.parametrize(
        ("homed", "expected"),
        [
            (True, "Plunger (P, stage 2): homed, -12.4 mm (limits -68 to 0)"),
            (False, "Plunger (P, stage 2): not homed, -- mm (limits -68 to 0)"),
        ],
    )
    def test_plates_prints_one_plunger_line(
        self,
        shell: RemoteTapShell,
        plates: FakeMoonrakerState,
        homed: bool,
        expected: str,
    ) -> None:
        # Issue #372: after the drawer table.
        plates.axis_config = replace(  # type: ignore[misc]
            plates.axis_config, pipette=PipetteAxis("P", 2, -68.0, 0.0)
        )
        plates.plunger_homed = homed
        plates.positions = {"P": -12.4}

        shell.onecmd_plus_hooks("plates")

        out = _output(shell)
        assert expected in out
        assert out.index("Tip-safe") < out.index("Plunger")

    @pytest.mark.parametrize(
        ("volume", "expected"),
        [("20", "Aspirating 20 μL"), ("-10", "Dispensing 10 μL")],
    )
    def test_plunger_jog_reaches_the_daemon(
        self,
        shell: RemoteTapShell,
        plates: FakeMoonrakerState,
        volume: str,
        expected: str,
    ) -> None:
        # Issue #377: positive aspirates, negative dispenses.
        plates.axis_config = replace(  # type: ignore[misc]
            plates.axis_config, pipette=PipetteAxis("P", 2, -68.0, 0.0)
        )
        plates.plunger_homed = True
        plates.positions = {"P": -30.0}

        shell.onecmd_plus_hooks(f"plunger_jog {volume}")

        assert expected in _output(shell)

    def test_plates_not_configured(self, shell: RemoteTapShell) -> None:
        shell.onecmd_plus_hooks("plates")
        assert "No plates configured" in _output(shell)


class TestOutputs:
    """`outputs` and `trigger` by name over the wire (issue #348)."""

    def test_outputs_lists_each_with_type_and_live_state(
        self, shell: RemoteTapShell, live_control_plane: LiveControlPlane
    ) -> None:
        fake = live_control_plane.service.moonraker_state
        assert isinstance(fake, FakeMoonrakerState)
        fake.axis_config = AxisConfig(  # type: ignore[misc]
            outputs=(Output("nitrogen", "output_pin"), Output("fan", "fan_generic"))
        )
        fake.output_values = {"nitrogen": 1.0, "fan": 0.4}

        shell.onecmd_plus_hooks("outputs")

        out = _output(shell)
        assert "nitrogen" in out
        assert "on" in out
        assert "fan" in out
        assert "40%" in out

    def test_outputs_none_configured(self, shell: RemoteTapShell) -> None:
        shell.onecmd_plus_hooks("outputs")
        assert "No outputs configured" in _output(shell)


class TestSafetyAlert:
    """A safety turned off or back on reaches ``tap`` (issue #309)."""

    def test_each_change_is_shown_once(self, shell: RemoteTapShell) -> None:
        idle: dict[str, object] = {"status": "idle", "message": "", "safeties_off": []}
        shell._on_run_status(idle)
        before = len(shell._alert_queue)
        off = {**idle, "safeties_off": ["z_max"]}

        shell._on_run_status(off)
        shell._on_run_status(off)
        shell._on_run_status(idle)

        alerts = [a.msg for a in list(shell._alert_queue)[before:]]
        assert alerts == ["[safety] OFF: z_max", "[safety] all on"]

    def test_klippers_descent_check_is_shown(self, shell: RemoteTapShell) -> None:
        # Klipper's I2 switch rides the same field; a FIRMWARE_RESTART turning
        # it back on shows as "all on" with no tap command (issue #309).
        idle: dict[str, object] = {"status": "idle", "message": "", "safeties_off": []}
        shell._on_run_status(idle)
        before = len(shell._alert_queue)

        shell._on_run_status({**idle, "safeties_off": ["descent_check"]})
        shell._on_run_status(idle)

        alerts = [a.msg for a in list(shell._alert_queue)[before:]]
        assert alerts == ["[safety] OFF: descent_check", "[safety] all on"]
