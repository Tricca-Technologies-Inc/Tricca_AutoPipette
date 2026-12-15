"""Tests for the kiosk backend (`autopipette_kiosk/main.py`) against a real,

in-process control plane.

Issue #37 called this out as non-trivial logic, not pure forwarding: the
`/ws/status` re-broadcast and the daemon-error-to-HTTP-status mapping in
`/run`/`/home` are real client-side reactions to what a real `ControlServer`
sends back, not something a test mocking `send_jsonrpc` directly can
exercise honestly. Every test here drives the real FastAPI app (via
`fastapi.testclient.TestClient`) against a real `ControlServer`
(`tests/support/live_control_plane.py`, the same one `tests/cli/` uses for
`RemoteTapShell`) over a real localhost socket.

`autopipette_kiosk/main.py` keeps its run/websocket-client state
in plain module globals rather than per-request state (it's a long-lived
singleton in production) -- the `kiosk_client`/`protocols_dir` fixtures
(`tests/kiosk/conftest.py`) reset and redirect those per test.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes.fake_websocket_client import FakeWebSocketClient
from fastapi.testclient import TestClient
from support.live_control_plane import LiveControlPlane
from support.polling import poll_until

from autopipette_kiosk import main as kiosk_main
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.daemon.service import (
    AutoPipetteService,
    CommandResult,
    RunStatus,
)


class TestConnectionLifecycle:
    def test_lifespan_identifies_the_connection_as_kiosk(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        """The kiosk's `lifespan` sends `daemon.identify("kiosk")` right
        after connecting, so the server's RPC log can attribute this
        connection's later calls (issue #53). `kiosk_client` already
        entered the app's lifespan by the time this test body runs.
        """
        del kiosk_client  # only needed to enter the app's lifespan
        # tests/ disables reportPrivateUsage (see pyproject.toml) --
        # reaching into the live server's client registry to observe the
        # identity `lifespan` just sent is deliberate white-box testing,
        # the same style `live_control_plane.py` itself uses.
        server = live_control_plane._server  # pyright: ignore[reportPrivateUsage]
        assert server is not None
        assert "kiosk" in server._clients.values()  # pyright: ignore[reportPrivateUsage]

    def test_a_reconnect_to_tapd_subscribes_to_live_updates_again(
        self, kiosk_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tapd restart drops the relay `lifespan` asked for (issue #258)."""
        del kiosk_client
        calls: list[str] = []

        def record(_self: AutoPipetteService, method: str) -> CommandResult:
            calls.append(method)
            return CommandResult(ok=True, message="")

        monkeypatch.setattr(AutoPipetteService, "subscribe_raw", record)
        client = kiosk_main._control_client
        assert client is not None

        for callback in client.connect_callbacks:
            callback()

        assert calls == ["notify_status_update"]

    def test_status_says_whether_tapd_is_connected(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        """The browser can't see the kiosk-to-tapd link itself (#273)."""
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["tapd_connected"] is True

            live_control_plane.stop()

            assert ws.receive_json()["tapd_connected"] is False

    def test_a_connect_seeds_the_status_from_tapd(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        """A kiosk (re)started mid-run shows the run at once (issue #269).

        Pushes only report changes, so without asking `run.status` the
        kiosk read Idle (and Klipper unknown) until the next one.
        """
        service = live_control_plane.service
        service._current = RunStatus(
            status="running", filename="a.pipette", paused=True, started=True
        )
        client = kiosk_main._control_client
        assert client is not None

        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["status"] == "idle"
            for callback in client.connect_callbacks:
                callback()
            # Checked first: without the seed, no push ever arrives.
            assert kiosk_client.get("/status").json()["status"] == "running"
            pushed = ws.receive_json()

        assert pushed["status"] == "running"
        assert pushed["paused"] is True
        assert pushed["config_locked"] is True


class TestProtocolListing:
    def test_lists_nested_protocols_by_relative_path(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "examples").mkdir()
        (protocols_dir / "examples" / "transfer.pipette").write_text("wait 1\n")

        response = kiosk_client.get("/protocols")

        assert response.json() == [
            {"name": "transfer", "filename": "examples/transfer.pipette"}
        ]

    def test_nested_local_override_is_validated_instead_of_shared(
        self,
        kiosk_client: TestClient,
        protocols_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        shared = protocols_dir / "examples"
        shared.mkdir()
        (shared / "transfer.pipette").write_text("wait 1\n")
        local = tmp_path / "local-protocols"
        (local / "examples").mkdir(parents=True)
        (local / "examples" / "transfer.pipette").write_text("move_loc missing\n")
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PROTOCOL", local)

        assert kiosk_client.get("/protocols").json() == [
            {"name": "transfer", "filename": "examples/transfer.pipette"}
        ]
        result = kiosk_client.post(
            "/validate", json={"filename": "examples/transfer.pipette"}
        ).json()
        assert any(f["severity"] == "error" for f in result["data"]["findings"])

    def test_symlink_override_outside_root_is_not_listed_or_executable(
        self,
        kiosk_client: TestClient,
        protocols_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        shared = protocols_dir / "shared"
        shared.mkdir()
        (shared / "a.pipette").write_text("wait 1\n")
        monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", shared)
        outside = tmp_path / "outside.pipette"
        outside.write_text("wait 1\n")
        local = tmp_path / "local-protocols"
        local.mkdir()
        (local / "a.pipette").symlink_to(outside)
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PROTOCOL", local)
        assert kiosk_client.get("/protocols").json() == []
        assert (
            kiosk_client.post("/run", json={"filename": "a.pipette"}).status_code == 404
        )
        response = kiosk_client.post(
            "/validate", json={"filename": "../outside.pipette"}
        )
        assert response.status_code == 404

    def test_empty_dir_returns_empty_list(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        del protocols_dir  # exists (redirected), just empty
        response = kiosk_client.get("/protocols")

        assert response.status_code == 200
        assert response.json() == []

    def test_lists_pipette_files_sorted_by_name(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "b.pipette").write_text("wait 1\n")
        (protocols_dir / "a.pipette").write_text("wait 1\n")
        (protocols_dir / "not-a-protocol.txt").write_text("ignore me\n")

        response = kiosk_client.get("/protocols")

        assert response.json() == [
            {"name": "a", "filename": "a.pipette"},
            {"name": "b", "filename": "b.pipette"},
        ]

    def test_missing_dir_returns_empty_list(
        self,
        kiosk_client: TestClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path / "does-not-exist")

        response = kiosk_client.get("/protocols")

        assert response.json() == []

    def test_daemon_not_connected_returns_503(self) -> None:
        # No `with` block, so the lifespan never connects (see conftest).
        response = TestClient(kiosk_main.app).get("/protocols")

        assert response.status_code == 503

    def test_legacy_folder_is_hidden(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        """Converted legacy protocols are unverified on hardware and need a
        specific Murphy profile, so the kiosk never offers them; `tap` still
        lists and runs them.
        """
        (protocols_dir / "legacy" / "murphy_100").mkdir(parents=True)
        (protocols_dir / "legacy" / "murphy_100" / "a.pipette").write_text("wait 1\n")
        (protocols_dir / "b.pipette").write_text("wait 1\n")

        response = kiosk_client.get("/protocols")

        assert response.json() == [{"name": "b", "filename": "b.pipette"}]

    def test_local_only_protocol_is_listed_alongside_the_shared_ones(
        self,
        kiosk_client: TestClient,
        protocols_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (protocols_dir / "shared.pipette").write_text("wait 1\n")
        local_dir = tmp_path / "local-protocols"
        local_dir.mkdir()
        (local_dir / "local_only.pipette").write_text("wait 1\n")
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PROTOCOL", local_dir)

        response = kiosk_client.get("/protocols")

        assert response.json() == [
            {"name": "local_only", "filename": "local_only.pipette"},
            {"name": "shared", "filename": "shared.pipette"},
        ]

    def test_local_file_wins_over_a_same_named_shared_one(
        self,
        kiosk_client: TestClient,
        protocols_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (protocols_dir / "a.pipette").write_text("wait 1\n")
        local_dir = tmp_path / "local-protocols"
        local_dir.mkdir()
        (local_dir / "a.pipette").write_text("wait 2\n")
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PROTOCOL", local_dir)

        response = kiosk_client.get("/protocols")

        # Still just one entry -- a name collision resolves to the local
        # file, it doesn't produce two rows.
        assert response.json() == [{"name": "a", "filename": "a.pipette"}]


class TestRunEndpoint:
    def test_starts_nested_protocol(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "examples").mkdir()
        (protocols_dir / "examples" / "a.pipette").write_text('gcode_print "hi"\n')

        response = kiosk_client.post("/run", json={"filename": "examples/a.pipette"})

        assert response.status_code == 200
        assert response.json()["status"] == "running"

    def test_starts_a_run_and_returns_the_real_daemon_reply(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')

        response = kiosk_client.post("/run", json={"filename": "a.pipette"})

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "running"
        assert "a.pipette" in body["message"]

    def test_local_only_protocol_can_be_run(
        self,
        kiosk_client: TestClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Not in `protocols_dir` (the shared side) at all -- only in the
        # local root, which both the kiosk's own pre-check and the daemon's
        # real resolution must consult for this to succeed end to end.
        local_dir = tmp_path / "local-protocols"
        local_dir.mkdir()
        (local_dir / "local_only.pipette").write_text('gcode_print "hi"\n')
        monkeypatch.setattr(DefaultPaths, "DIR_LOCAL_PROTOCOL", local_dir)

        response = kiosk_client.post("/run", json={"filename": "local_only.pipette"})

        assert response.status_code == 200
        assert response.json()["status"] == "running"

    def test_missing_file_returns_404(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        del protocols_dir
        response = kiosk_client.post(
            "/run", json={"filename": "does-not-exist.pipette"}
        )

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "filename",
        [
            "legacy/murphy_100/a.pipette",
            "./legacy/murphy_100/a.pipette",
            "examples/../legacy/murphy_100/a.pipette",
        ],
    )
    @pytest.mark.parametrize("route", ["/run", "/validate"])
    def test_legacy_protocol_is_refused_however_it_is_spelled(
        self, kiosk_client: TestClient, protocols_dir: Path, route: str, filename: str
    ) -> None:
        (protocols_dir / "examples").mkdir()
        (protocols_dir / "legacy" / "murphy_100").mkdir(parents=True)
        (protocols_dir / "legacy" / "murphy_100" / "a.pipette").write_text(
            'gcode_print "hi"\n'
        )

        response = kiosk_client.post(route, json={"filename": filename})

        assert response.status_code == 404

    def test_a_status_push_arriving_before_the_run_response_is_not_clobbered(
        self,
        kiosk_client: TestClient,
        protocols_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue #102: the daemon's `notify_run_status` push for a run that
        fails immediately can reach the kiosk *before* the `run.start` RPC
        response does. `/run` must not then overwrite that newer status with
        the RPC's stale "running" result -- doing so left the kiosk (and
        every browser, via the next broadcast) stuck on "Running" forever.
        """
        # `next_tip` is homed-gated and the fake Moonraker starts unhomed, so
        # the daemon's run fails on line 1 and pushes "error" for real.
        (protocols_dir / "a.pipette").write_text("next_tip\n")
        client = kiosk_main._control_client  # pyright: ignore[reportPrivateUsage]
        assert client is not None
        real_send = client.send_jsonrpc

        def send_then_await_error_push(request: dict[str, object], **kwargs: object):
            response = real_send(request, **kwargs)  # pyright: ignore[reportArgumentType]
            # Hold the RPC response back until the real error push has
            # landed -- forcing the losing interleaving deterministically.
            poll_until(lambda: kiosk_main._current_run.status == "error")  # pyright: ignore[reportPrivateUsage]
            return response

        monkeypatch.setattr(client, "send_jsonrpc", send_then_await_error_push)

        kiosk_client.post("/run", json={"filename": "a.pipette"})

        assert kiosk_client.get("/status").json()["status"] == "error"

    def test_second_run_while_one_is_active_returns_409(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')
        first = kiosk_client.post("/run", json={"filename": "a.pipette"})
        assert first.status_code == 200

        second = kiosk_client.post("/run", json={"filename": "a.pipette"})

        assert second.status_code == 409
        # Issue #283: the daemon's message alone, no dict or type name.
        assert "RunAlreadyActiveError" not in second.json()["detail"]
        assert "{" not in second.json()["detail"]

    def test_returns_503_when_the_daemon_is_not_connected(
        self, protocols_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        # Not entered as `with TestClient(...) as client:` -- lifespan never
        # runs, so `_control_client` stays None regardless of the monkeypatch
        # above (belt-and-suspenders: makes the precondition explicit rather
        # than relying on "lifespan never ran" alone).
        client = TestClient(kiosk_main.app)
        response = client.post("/run", json={"filename": "a.pipette"})

        assert response.status_code == 503


class TestHomeEndpoint:
    def test_dispatches_init_and_reports_done(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.post("/home")

        assert response.status_code == 200
        assert response.json()["status"] == "done"

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.post("/home")

        assert response.status_code == 503


class TestCommandEndpoint:
    """`POST /command`: the command entry's one typed line, over `util.command`."""

    def test_forwards_the_daemons_result(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.post("/command", json={"command": "vol_to_mm 10"})

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert "mm" in response.json()["message"]

    def test_a_refusal_is_ok_false_not_an_http_error(
        self, kiosk_client: TestClient
    ) -> None:
        response = kiosk_client.post("/command", json={"command": "gcode_print hi"})

        assert response.status_code == 200
        assert response.json()["ok"] is False

    def test_not_homed_is_a_409(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.post("/command", json={"command": "move 1 2 3"})

        assert response.status_code == 409

    def test_an_overlong_command_is_rejected(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.post("/command", json={"command": "x" * 1025})

        assert response.status_code == 422


class TestTipsEndpoints:
    """Tests for `GET /tips`, `POST /tips/reset`, `POST /tips/set` (issue #17).

    Use `kiosk_client_with_plates`, not the plain `kiosk_client` -- these
    routes need a real registered tipbox (named ``"tipbox"``, 1x2, both
    positions present by default) to report or mutate.
    """

    def test_disable_then_enable_a_box(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        off = kiosk_client_with_plates.post("/tips/disable", json={"name": "tipbox"})
        assert off.json()["ok"] is True
        listed = kiosk_client_with_plates.get("/tips").json()["data"]["boxes"]
        assert listed[0]["enabled"] is False

        on = kiosk_client_with_plates.post("/tips/enable", json={"name": "tipbox"})
        assert on.json()["ok"] is True

    def test_list_reports_the_registered_tipbox(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        response = kiosk_client_with_plates.get("/tips")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        boxes = body["data"]["boxes"]
        assert len(boxes) == 1
        assert boxes[0]["name"] == "tipbox"
        assert boxes[0]["present"] == [True, True]

    def test_set_declares_exact_consumed_state(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        response = kiosk_client_with_plates.post(
            "/tips/set",
            json={"name": "tipbox", "ranges": ["A1"], "available": False},
        )

        assert response.status_code == 200
        assert response.json()["ok"] is True
        listing = kiosk_client_with_plates.get("/tips").json()
        assert listing["data"]["boxes"][0]["present"] == [False, True]

    def test_set_invalid_range_reports_ok_false_not_an_http_error(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        # config.set_tips reports a bad range via CommandResult(ok=False),
        # not by raising -- so this is a normal 200, unlike /run's 404/409.
        response = kiosk_client_with_plates.post(
            "/tips/set",
            json={"name": "tipbox", "ranges": ["Z99"], "available": False},
        )

        assert response.status_code == 200
        assert response.json()["ok"] is False

    def test_reset_marks_the_box_full_again(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        kiosk_client_with_plates.post(
            "/tips/set",
            json={"name": "tipbox", "ranges": ["A1", "A2"], "available": False},
        )

        response = kiosk_client_with_plates.post("/tips/reset", json={"name": "tipbox"})

        assert response.status_code == 200
        assert response.json()["ok"] is True
        listing = kiosk_client_with_plates.get("/tips").json()
        assert listing["data"]["boxes"][0]["present"] == [True, True]

    def test_reset_unknown_box_reports_ok_false_not_an_http_error(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        response = kiosk_client_with_plates.post(
            "/tips/reset", json={"name": "does-not-exist"}
        )

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "does-not-exist" in body["message"]

    def test_list_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.get("/tips")

        assert response.status_code == 503


class TestLocationsEndpoint:
    """Tests for `GET /locations` (issue #87): a thin proxy over
    `config.list_locations`, for the kiosk Deck page's spatial tiles.
    """

    def test_lists_registered_locations_sorted_by_name(
        self, kiosk_client_with_plates: TestClient
    ) -> None:
        response = kiosk_client_with_plates.get("/locations")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        rows = body["data"]["locations"]
        assert [row["name"] for row in rows] == ["plate_a", "tipbox", "waste"]
        tipbox = next(row for row in rows if row["name"] == "tipbox")
        assert tipbox["type"] == "TipBox"
        assert tipbox["x"] == pytest.approx(10.0)
        assert tipbox["y"] == pytest.approx(10.0)

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.get("/locations")

        assert response.status_code == 503


class TestWebcamEndpoint:
    """`GET /webcam` (issue #242): a thin proxy over `util.webcam_url`."""

    def test_forwards_the_camera_moonraker_reports(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        fake = live_control_plane.service.client
        assert isinstance(fake, FakeWebSocketClient)
        fake.queue_response({
            "result": {
                "webcams": [
                    {
                        "name": "deck",
                        "enabled": True,
                        "stream_url": "/webcam/?action=stream",
                        "snapshot_url": "/webcam/?action=snapshot",
                    }
                ]
            }
        })

        response = kiosk_client_with_moonraker.get("/webcam")

        assert response.status_code == 200
        body = response.json()
        host = live_control_plane.service.hostname
        assert body["ok"] is True
        assert body["data"] == {
            "url": f"http://{host}/webcam/?action=stream",
            "snapshot_url": f"http://{host}/webcam/?action=snapshot",
            "name": "deck",
        }

    def test_a_failed_lookup_forwards_ok_false(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        fake = live_control_plane.service.client
        assert isinstance(fake, FakeWebSocketClient)
        fake.queue_response({"error": {"code": -32601, "message": "Method not found"}})

        response = kiosk_client_with_moonraker.get("/webcam")

        assert response.status_code == 200
        assert response.json()["ok"] is False
        assert response.json()["message"] == "Camera lookup failed: Method not found"

    def test_without_a_camera_forwards_ok_false(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.get("/webcam")

        assert response.status_code == 200
        assert response.json()["ok"] is False
        assert response.json()["message"] == "No camera configured"


class TestValidateEndpoint:
    """Tests for `POST /validate` (issue #88): a thin proxy over
    `run.validate`, for the Run tab's pre-flight "Check" button.
    """

    def test_clean_protocol_reports_ok_with_no_findings(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text("wait 1\n")

        response = kiosk_client.post("/validate", json={"filename": "a.pipette"})

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["data"]["findings"] == []

    def test_bad_location_reports_ok_false_with_an_error_finding(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text("move_loc missing\n")

        response = kiosk_client.post("/validate", json={"filename": "a.pipette"})

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        findings = body["data"]["findings"]
        assert len(findings) == 1
        assert findings[0]["severity"] == "error"

    def test_missing_file_returns_404(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        del protocols_dir
        response = kiosk_client.post(
            "/validate", json={"filename": "does-not-exist.pipette"}
        )

        assert response.status_code == 404

    def test_returns_503_when_the_daemon_is_not_connected(
        self, protocols_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (protocols_dir / "a.pipette").write_text("wait 1\n")
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.post("/validate", json={"filename": "a.pipette"})

        assert response.status_code == 503


class TestIndexRoute:
    def test_serves_the_frontend(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.get("/")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    def test_page_and_assets_require_revalidation(
        self, kiosk_client: TestClient
    ) -> None:
        # Without no-cache, a browser may heuristically reuse an old app.js
        # after an upgrade while serving the new index.html.
        for path in ("/", "/static/app.js", "/static/style.css"):
            response = kiosk_client.get(path)
            assert response.headers["cache-control"] == "no-cache"

    def test_unchanged_asset_revalidates_as_not_modified(
        self, kiosk_client: TestClient
    ) -> None:
        first = kiosk_client.get("/static/app.js")
        again = kiosk_client.get(
            "/static/app.js", headers={"If-None-Match": first.headers["etag"]}
        )

        assert again.status_code == 304
        assert again.headers["cache-control"] == "no-cache"


class TestRunResumeAndCancel:
    """The Run page pauses a print; it and the banner resume or cancel it."""

    @pytest.mark.parametrize("path", ["/run/pause", "/run/resume", "/run/cancel"])
    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.post(path)

        assert response.status_code == 503

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/run/pause", "printer.print.pause"),
            ("/run/resume", "printer.print.resume"),
            ("/run/cancel", "printer.print.cancel"),
        ],
    )
    def test_sends_the_matching_print_control(
        self,
        kiosk_client: TestClient,
        live_control_plane: LiveControlPlane,
        path: str,
        method: str,
    ) -> None:
        moonraker = FakeWebSocketClient()
        live_control_plane.service.client = moonraker  # type: ignore[assignment]

        response = kiosk_client.post(path)

        assert response.status_code == 200
        assert moonraker.sent_requests[-1]["method"] == method

    def test_stop_sends_the_emergency_stop(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        """`POST /stop` (issue #267): the header STOP, over `run.stop`."""
        moonraker = FakeWebSocketClient()
        live_control_plane.service.client = moonraker  # type: ignore[assignment]

        response = kiosk_client.post("/stop")

        assert response.status_code == 200
        assert moonraker.sent_requests[-1]["method"] == "printer.emergency_stop"

    def test_stop_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        response = TestClient(kiosk_main.app).post("/stop")

        assert response.status_code == 503

    def test_firmware_restart_forwards_the_result(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        """`POST /firmware_restart` (issue #272): the fault banner's button."""
        moonraker = FakeWebSocketClient()
        live_control_plane.service.client = moonraker  # type: ignore[assignment]

        response = kiosk_client.post("/firmware_restart")

        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert moonraker.sent_requests[-1]["method"] == "printer.firmware_restart"

    def test_a_paused_push_reaches_the_browser(self, kiosk_client: TestClient) -> None:
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["paused"] is False

            kiosk_main._on_run_status_notification({
                "status": "running",
                "message": "Paused: Out of tips",
                "paused": True,
            })

            pushed = ws.receive_json()
            assert pushed["paused"] is True
            assert pushed["message"] == "Paused: Out of tips"

    def test_progress_reaches_the_browser(self, kiosk_client: TestClient) -> None:
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["progress"] is None

            kiosk_main._on_run_status_notification({
                "status": "running",
                "message": "Running a.pipette",
                "progress": 0.42,
            })

            assert ws.receive_json()["progress"] == pytest.approx(0.42)

    def test_started_reaches_the_browser(self, kiosk_client: TestClient) -> None:
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["started"] is False

            kiosk_main._on_run_status_notification({
                "status": "running",
                "message": "Running a.pipette",
                "started": True,
            })

            assert ws.receive_json()["started"] is True

    def test_the_protocol_filename_reaches_the_browser(
        self, kiosk_client: TestClient
    ) -> None:
        # Issue #275: the Run page names the run after a reload.
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["filename"] is None

            kiosk_main._on_run_status_notification({
                "status": "done",
                "message": "Protocol completed successfully",
                "filename": "examples/a.pipette",
            })

            assert ws.receive_json()["filename"] == "examples/a.pipette"

    def test_a_failed_immediate_job_reaches_the_browser(
        self, kiosk_client: TestClient
    ) -> None:
        job = {
            "filename": "home_all.gcode",
            "state": "cancelled",
            "message": "Endstop z3 still triggered after retract",
        }
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["last_job"] is None

            kiosk_main._on_run_status_notification({
                "status": "idle",
                "message": "",
                "last_job": job,
            })

            assert ws.receive_json()["last_job"] == job

    @pytest.mark.parametrize("klippy_state", [None, "unknown"])
    def test_an_unknown_klipper_state_reads_unhomed(
        self,
        kiosk_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        klippy_state: str | None,
    ) -> None:
        # Not heard from Klipper yet is not ready (issue #303).
        monkeypatch.setattr(
            kiosk_main,
            "_current_toolhead",
            {"position": [1, 2, 3], "homed_axes": "xyz"},
        )
        monkeypatch.setattr(
            kiosk_main,
            "_live_axes",
            {
                "gcode_macro _PLATE_STATE": {"plate1": 1},
                "gcode_macro _PIPETTE_STATE": {"homed": True},
                "stepper_enable": {
                    "steppers": {
                        "manual_stepper plate1": True,
                        "manual_stepper pipette_stepper": True,
                    }
                },
            },
        )
        monkeypatch.setattr(
            kiosk_main,
            "_current_run",
            kiosk_main.RunStatus(status="idle", message="", klippy_state=klippy_state),
        )
        with kiosk_client.websocket_connect("/ws/status") as ws:
            pushed = ws.receive_json()

        assert pushed["toolhead"]["homed_axes"] == ""
        assert pushed["plate_axes"] == {
            "positions": {},
            "homed": {},
            "plunger_homed": False,
        }

    def test_a_klipper_shutdown_reaches_the_browser_and_reads_unhomed(
        self, kiosk_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Klipper sends nothing while shut down, so the last relayed
        # homed state can't be trusted (issue #258).
        monkeypatch.setattr(
            kiosk_main,
            "_current_run",
            kiosk_main.RunStatus(status="idle", message="", klippy_state="ready"),
        )
        monkeypatch.setattr(
            kiosk_main,
            "_current_toolhead",
            {"position": [1, 2, 3], "homed_axes": "xyz"},
        )
        monkeypatch.setattr(
            kiosk_main,
            "_live_axes",
            {
                "gcode_macro _PLATE_STATE": {"plate1": 1},
                "stepper_enable": {"steppers": {"manual_stepper plate1": True}},
            },
        )
        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["toolhead"]["homed_axes"] == "xyz"

            kiosk_main._on_run_status_notification({
                "status": "idle",
                "message": "",
                "klippy_state": "shutdown",
                "klippy_message": "Emergency stop",
            })

            pushed = ws.receive_json()
            assert pushed["klippy_state"] == "shutdown"
            assert pushed["klippy_message"] == "Emergency stop"
            assert pushed["toolhead"]["homed_axes"] == ""
            assert pushed["plate_axes"] == {
                "positions": {},
                "homed": {},
                "plunger_homed": False,
            }


class TestStatusEndpoint:
    def test_idle_by_default(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.get("/status")

        assert response.json() == {
            "status": "idle",
            "message": "",
            "filename": None,
            "paused": False,
            "progress": None,
            "started": False,
            "last_job": None,
            "klippy_state": "ready",  # seeded from tapd on connect (issue #269)
            "klippy_message": "",
            "safeties_off": [],
            "safeties_unavailable": ["descent_check", "plate_raise"],  # fake lacks both
        }

    def test_reflects_the_real_status_after_a_run_starts(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')

        kiosk_client.post("/run", json={"filename": "a.pipette"})
        response = kiosk_client.get("/status")

        assert response.json()["status"] == "running"


class TestWebSocketStatusBroadcast:
    def test_new_connection_receives_the_current_status_immediately(
        self, kiosk_client: TestClient
    ) -> None:
        with kiosk_client.websocket_connect("/ws/status") as ws:
            payload = ws.receive_json()

        assert payload == {
            "status": "idle",
            "message": "",
            "filename": None,
            "paused": False,
            "progress": None,
            "started": False,
            "last_job": None,
            "klippy_state": "ready",  # seeded from tapd on connect (issue #269)
            "klippy_message": "",
            "safeties_off": [],
            "safeties_unavailable": ["descent_check", "plate_raise"],  # fake lacks both
            "toolhead": {"position": None, "homed_axes": None},
            "plate_axes": {"positions": {}, "homed": {}, "plunger_homed": None},
            "outputs": {},
            "config_locked": False,
            "homing_invalidated": False,
            "tapd_connected": True,
        }

    def test_receives_a_push_when_a_run_starts(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')

        with kiosk_client.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["status"] == "idle"

            kiosk_client.post("/run", json={"filename": "a.pipette"})

            pushed = ws.receive_json()
            assert pushed["status"] == "running"
            assert pushed["paused"] is False

    def test_fans_out_to_every_connected_client(
        self, kiosk_client: TestClient, protocols_dir: Path
    ) -> None:
        (protocols_dir / "a.pipette").write_text('gcode_print "hi"\n')

        with (
            kiosk_client.websocket_connect("/ws/status") as ws1,
            kiosk_client.websocket_connect("/ws/status") as ws2,
        ):
            ws1.receive_json()
            ws2.receive_json()

            kiosk_client.post("/run", json={"filename": "a.pipette"})

            assert ws1.receive_json()["status"] == "running"
            assert ws2.receive_json()["status"] == "running"
