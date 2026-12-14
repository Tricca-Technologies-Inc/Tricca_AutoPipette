"""Tests for the kiosk's Move page backend (`main.py`, issue #86).

Same real-control-plane style as `test_main.py`: every route here is
exercised via `TestClient` against a real `ControlServer`/`AutoPipetteService`
(`LiveControlPlane`), mocking only at the Moonraker boundary
(`FakeMoonrakerState`/`FakeWebSocketClient`) -- see `docs/agents/tdd.md`.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient
from fastapi.testclient import TestClient
from support.live_control_plane import LiveControlPlane

from autopipette_kiosk import main as kiosk_main
from tricca_autopipette.core.coordinate import Coordinate
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    Output,
    PipetteAxis,
    PlateAxis,
)
from tricca_autopipette.daemon.service import RunStatus


def _set_homed(plane: LiveControlPlane, *, homed: bool = True) -> None:
    assert isinstance(plane.service.moonraker_state, FakeMoonrakerState)
    plane.service.moonraker_state.set_homed(homed)
    # Just homed: the tip is at Z0, above the XY travel height (issue #297).
    plane.service.moonraker_state.positions = {"Z": 0.0} if homed else {}


class TestMoveEndpoint:
    def test_moves_to_absolute_coordinates_when_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move", json={"x": 1.0, "y": 2.0, "z": 3.0})

        assert response.status_code == 200
        assert "1.0" in response.json()["message"]

    def test_an_omitted_axis_stays(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #268: Go sends only the typed axes.
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move", json={"x": 222.0})

        assert response.status_code == 200
        assert response.json()["message"] == "Moving to X:222.0 Y:stay Z:stay"

    def test_the_jog_flag_reaches_the_daemon(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #368: the page's Go moves at the jog speeds.
        _set_homed(live_control_plane)
        ap = live_control_plane.service._autopipette

        with patch.object(ap, "move_axes", wraps=ap.move_axes) as spy:
            kiosk_client.post("/move", json={"x": 1.0, "jog": True})

        assert spy.call_args.kwargs["jog"] is True

    def test_no_axis_is_a_400(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move", json={})

        assert response.status_code == 400
        assert "at least one axis" in response.json()["detail"]

    def test_returns_409_when_not_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        del live_control_plane  # starts unhomed by default

        response = kiosk_client.post("/move", json={"x": 1.0, "y": 2.0, "z": 3.0})

        assert response.status_code == 409

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)  # no lifespan, see TestRunEndpoint above
        response = client.post("/move", json={"x": 1.0, "y": 2.0, "z": 3.0})

        assert response.status_code == 503


class TestMoveLocEndpoint:
    def test_moves_to_a_named_location_when_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)
        live_control_plane.service._autopipette.location_manager.set_coordinate(
            "bench", Coordinate(x=1, y=2, z=3)
        )

        response = kiosk_client.post("/move_loc", json={"name_loc": "bench"})

        assert response.status_code == 200
        assert "bench" in response.json()["message"]

    def test_returns_404_for_an_unknown_location(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move_loc", json={"name_loc": "does-not-exist"})

        assert response.status_code == 404

    def test_returns_409_when_not_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        del live_control_plane  # starts unhomed by default

        response = kiosk_client.post("/move_loc", json={"name_loc": "bench"})

        assert response.status_code == 409

    def test_forwards_a_well_name(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #292: the well reaches the daemon, which refuses one on a
        # coordinate (a 400 naming it).
        _set_homed(live_control_plane)
        live_control_plane.service._autopipette.location_manager.set_coordinate(
            "bench", Coordinate(x=1, y=2, z=3)
        )

        response = kiosk_client.post(
            "/move_loc", json={"name_loc": "bench", "well": "A1"}
        )

        assert response.status_code == 400
        assert "no wells" in response.json()["detail"]

    def test_the_jog_flag_reaches_the_daemon(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #368: the page's location Go moves at the jog speeds.
        _set_homed(live_control_plane)
        ap = live_control_plane.service._autopipette
        ap.location_manager.set_coordinate("bench", Coordinate(x=1, y=2, z=3))

        with patch.object(ap, "move_to", wraps=ap.move_to) as spy:
            kiosk_client.post("/move_loc", json={"name_loc": "bench", "jog": True})

        assert spy.call_args.kwargs == {"jog": True}

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)
        response = client.post("/move_loc", json={"name_loc": "bench"})

        assert response.status_code == 503


class TestMoveRelEndpoint:
    def test_moves_relative_when_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move_rel", json={"x": 1.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 200

    def test_the_jog_flag_reaches_the_daemon(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)
        ap = live_control_plane.service._autopipette

        with patch.object(ap, "move_to", wraps=ap.move_to) as spy:
            kiosk_client.post("/move_rel", json={"x": 1.0, "jog": True})

        assert spy.call_args.kwargs == {"jog": True}

    def test_an_xy_jog_below_the_travel_height_is_refused(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #297: the jog feedback line shows the daemon's message.
        _set_homed(live_control_plane)
        state = live_control_plane.service.moonraker_state
        assert isinstance(state, FakeMoonrakerState)
        state.positions = {"Z": 50.0}

        response = kiosk_client.post("/move_rel", json={"x": 1.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 409
        assert response.json()["detail"].startswith("Raise the tip first")

    def test_all_zero_offsets_is_a_200_not_an_error(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # move_rel's all-zero case is a soft no-op CommandResult(ok=False),
        # not a raised exception -- unlike NotHomedError/NotALocationError,
        # this must not translate to an HTTP error status.
        _set_homed(live_control_plane)

        response = kiosk_client.post("/move_rel", json={"x": 0.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 200
        assert "zero" in response.json()["message"].lower()

    def test_returns_409_when_not_homed(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        del live_control_plane  # starts unhomed by default

        response = kiosk_client.post("/move_rel", json={"x": 1.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 409

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)
        response = client.post("/move_rel", json={"x": 1.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 503


class TestLocationsEndpoint:
    def test_lists_defined_locations(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        live_control_plane.service._autopipette.location_manager.set_coordinate(
            "bench", Coordinate(x=1, y=2, z=3)
        )

        response = kiosk_client.get("/locations")

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        names = [loc["name"] for loc in body["data"]["locations"]]
        assert "bench" in names

    def test_empty_deck_reports_ok_false_not_an_http_error(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        del live_control_plane

        response = kiosk_client.get("/locations")

        assert response.status_code == 200
        assert response.json()["ok"] is False

    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)
        response = client.get("/locations")

        assert response.status_code == 503


class TestToolheadRelay:
    def test_ws_status_carries_toolhead_position_and_homed_axes(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        # kiosk_client_with_moonraker's lifespan already sent
        # ws.subscribe("notify_status_update") to the (fake-backed) daemon,
        # so the daemon's own "Moonraker connection" firing that
        # notification should reach this browser-facing /ws/status socket
        # as part of the existing status payload (issue #86: extends the
        # existing re-broadcast, no new push type).
        assert isinstance(live_control_plane.service.client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["status"] == "idle"

            live_control_plane.service.client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "toolhead": {
                            "position": [1.0, 2.0, 3.0, 0.0],
                            "homed_axes": "xyz",
                        }
                    },
                    123.0,
                ],
            )

            pushed = ws.receive_json()
            assert pushed["toolhead"] == {
                "position": [1.0, 2.0, 3.0, 0.0],
                "homed_axes": "xyz",
            }

    def test_partial_toolhead_update_only_overwrites_the_fields_present(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        assert isinstance(live_control_plane.service.client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            ws.receive_json()

            live_control_plane.service.client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "toolhead": {
                            "position": [1.0, 2.0, 3.0, 0.0],
                            "homed_axes": "xyz",
                        }
                    },
                    1.0,
                ],
            )
            ws.receive_json()

            # Klipper only sends the fields that changed -- a later push
            # naming only position must not clobber the previously known
            # homed_axes back to unset.
            live_control_plane.service.client.trigger_notification(
                "notify_status_update",
                [{"toolhead": {"position": [4.0, 5.0, 6.0, 0.0]}}, 2.0],
            )
            pushed = ws.receive_json()

            assert pushed["toolhead"] == {
                "position": [4.0, 5.0, 6.0, 0.0],
                "homed_axes": "xyz",
            }

    def test_non_toolhead_status_updates_are_ignored(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        assert isinstance(live_control_plane.service.client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["toolhead"] == {
                "position": None,
                "homed_axes": None,
            }

            live_control_plane.service.client.trigger_notification(
                "notify_status_update", [{"print_stats": {"state": "printing"}}, 1.0]
            )

            # No toolhead data in this push -- nothing to broadcast, so the
            # next thing this socket receives is whatever the *next* real
            # update sends, not a spurious duplicate. Prove it indirectly:
            # trigger a real toolhead update and confirm exactly one more
            # message (not the print_stats one) arrives with the data.
            live_control_plane.service.client.trigger_notification(
                "notify_status_update",
                [{"toolhead": {"position": [9.0, 9.0, 9.0, 0.0]}}, 2.0],
            )
            pushed = ws.receive_json()
            assert pushed["toolhead"]["position"] == [9.0, 9.0, 9.0, 0.0]


#: Two plates, as Klipper's config would describe them (issue #215).
PLATE_AXES = AxisConfig(
    plates=(
        PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),
        PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 350.0)),
    ),
    z_safe=0.0,
    park_tol=0.1,
)


def _with_plates(plane: LiveControlPlane, **positions: float) -> FakeMoonrakerState:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = PLATE_AXES  # type: ignore[misc]
    fake.set_homed(True)
    fake.homed_plates = {"plate1", "plate2"}
    fake.positions = dict(positions)
    return fake


class TestPlateEndpoints:
    """`/plate_move`, `/plates_out`, `/plates` (issue #215, the plate jog)."""

    def test_a_relative_plate_move_reaches_the_daemon(
        self,
        kiosk_client: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        _with_plates(live_control_plane, V=120.0, Z=0.0)

        response = kiosk_client.post(
            "/plate_move", json={"plate": "plate2", "target": "-10", "rel": True}
        )

        assert response.status_code == 200
        assert "110" in response.json()["message"]

    def test_a_plunger_jog_reaches_the_daemon(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #377: the Plunger card's arrows.
        _with_plunger(live_control_plane, homed=True)

        response = kiosk_client.post("/plunger_jog", json={"volume_ul": -5})

        assert response.status_code == 200
        assert "Dispensing 5" in response.json()["message"]

    def test_an_unhomed_plunger_jog_is_a_409(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plunger(live_control_plane, homed=False)

        response = kiosk_client.post("/plunger_jog", json={"volume_ul": 5})

        assert response.status_code == 409
        assert "not homed" in response.json()["detail"].lower()

    def test_a_plunger_jog_past_the_limit_is_a_400(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plunger(live_control_plane, homed=True)

        response = kiosk_client.post("/plunger_jog", json={"volume_ul": 1000})

        assert response.status_code == 400
        assert "outside" in response.json()["detail"]

    def test_an_out_of_range_jog_is_a_400_with_the_daemons_reason(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plates(live_control_plane, V=5.0)

        response = kiosk_client.post(
            "/plate_move", json={"plate": "V", "target": "-10", "rel": True}
        )

        assert response.status_code == 400
        assert "outside" in response.json()["detail"]

    def test_an_unhomed_plate_is_a_409(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plates(live_control_plane, V=120.0).homed_plates = {"plate1"}

        response = kiosk_client.post(
            "/plate_move", json={"plate": "V", "target": "1", "rel": True}
        )

        assert response.status_code == 409

    def test_a_plate_shake_reaches_the_daemon(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        # Issue #379: the Shake card's Start.
        fake = _with_plates(live_control_plane, V=120.0, Z=0.0)
        fake.axis_config = replace(  # type: ignore[misc]
            PLATE_AXES, limit_velocity=50.0, limit_accel=500.0, plate_shake=True
        )

        response = kiosk_client.post(
            "/plate_shake",
            json={"plate": "V", "freq": 1, "radius": 5, "minutes": 0.5},
        )

        assert response.status_code == 200
        assert "30 cycle" in response.json()["message"]

    def test_a_shake_klipper_cannot_run_is_a_400(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plates(live_control_plane, V=120.0)

        response = kiosk_client.post(
            "/plate_shake", json={"plate": "V", "freq": 1, "radius": 5, "seconds": 3}
        )

        assert response.status_code == 400
        assert "not available" in response.json()["detail"]

    def test_plates_out(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plates(live_control_plane)

        response = kiosk_client.post("/plates_out")

        assert response.status_code == 200
        assert "in" in response.json()["message"]

    def test_plates_out_without_plates_is_a_400(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _set_homed(live_control_plane)

        response = kiosk_client.post("/plates_out")

        assert response.status_code == 400

    def test_plates_forwards_the_daemons_result(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_plates(live_control_plane, V=350.0)

        body = kiosk_client.get("/plates").json()

        assert body["ok"] is True
        plate2 = body["data"]["plates"][1]
        assert (plate2["name"], plate2["position"], plate2["stop"]) == (
            "plate2",
            350.0,
            "in",
        )

    def test_plates_without_plates_is_ok_false_not_an_http_error(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        del live_control_plane

        response = kiosk_client.get("/plates")

        assert response.status_code == 200
        assert response.json()["ok"] is False

    @pytest.mark.parametrize(
        ("method", "path"),
        [("post", "/plate_move"), ("post", "/plates_out"), ("get", "/plates")],
    )
    def test_returns_503_when_the_daemon_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch, method: str, path: str
    ) -> None:
        monkeypatch.setattr(kiosk_main, "_control_client", None)

        client = TestClient(kiosk_main.app)
        if method == "get":
            response = client.get(path)
        else:
            response = client.post(
                path, json={"plate": "V", "target": "1", "rel": True}
            )

        assert response.status_code == 503


def _with_plunger(plane: LiveControlPlane, *, homed: bool) -> None:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = AxisConfig(pipette=PipetteAxis("P", 2, -68.0, 0.0))  # type: ignore[misc]
    fake.plunger_homed = homed
    fake.positions = {"P": -30.0}


class TestPlateRelay:
    def test_ws_status_carries_live_plate_positions_and_homed_state(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        client = live_control_plane.service.client
        assert isinstance(client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["plate_axes"] == {
                "positions": {},
                "homed": {},
                "plunger_homed": None,  # not reported yet (issue #372)
            }

            client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "gcode_move": {
                            "position": [0.0, 0.0, 0.0, 0.0, 42.5],
                            "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "V": 4},
                        },
                        "gcode_macro _PLATE_STATE": {"plate2": True},
                        "stepper_enable": {"steppers": {"manual_stepper plate2": True}},
                    },
                    1.0,
                ],
            )
            pushed = ws.receive_json()["plate_axes"]
            assert pushed["positions"]["V"] == pytest.approx(42.5)
            assert pushed["homed"] == {"plate2": True}

            # Only the changed field arrives next; homed state is kept.
            client.trigger_notification(
                "notify_status_update",
                [{"gcode_move": {"position": [0.0, 0.0, 0.0, 0.0, 40.0]}}, 2.0],
            )
            pushed = ws.receive_json()["plate_axes"]
            assert pushed["positions"]["V"] == pytest.approx(40.0)
            assert pushed["homed"] == {"plate2": True}

    def test_ws_status_carries_the_plungers_live_homed_state(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        # Issue #372: Klipper's own test, the flag AND the stepper enabled.
        client = live_control_plane.service.client
        assert isinstance(client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            ws.receive_json()
            client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "gcode_macro _PIPETTE_STATE": {"homed": True},
                        "stepper_enable": {
                            "steppers": {"manual_stepper pipette_stepper": True}
                        },
                    },
                    1.0,
                ],
            )
            assert ws.receive_json()["plate_axes"]["plunger_homed"] is True

            # Motors off without M84: the flag outlives the stepper.
            client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "stepper_enable": {
                            "steppers": {"manual_stepper pipette_stepper": False}
                        }
                    },
                    2.0,
                ],
            )
            assert ws.receive_json()["plate_axes"]["plunger_homed"] is False


@pytest.mark.parametrize(
    ("path", "body"), [("/home", None), ("/move", {"x": 1.0, "y": 2.0, "z": 3.0})]
)
def test_a_paused_run_refuses_home_and_moves(
    kiosk_client_with_moonraker: TestClient,
    live_control_plane: LiveControlPlane,
    path: str,
    body: dict[str, float] | None,
) -> None:
    _set_homed(live_control_plane)
    service = live_control_plane.service
    service._current = RunStatus(status="running", filename="a.pipette", paused=True)

    response = kiosk_client_with_moonraker.post(path, json=body)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "a.pipette" in detail
    # Issue #283: the daemon's message alone, no dict or type name.
    assert "RunAlreadyActiveError" not in detail
    assert "{" not in detail
    client = service.client
    assert isinstance(client, FakeWebSocketClient)
    assert client.uploaded_files == []


class TestDaemonErrorText:
    """Issue #283: the kiosk shows the daemon error's message, nothing else."""

    def test_not_homed_shows_only_the_message(self, kiosk_client: TestClient) -> None:
        response = kiosk_client.post("/move_rel", json={"x": 1.0, "y": 0.0, "z": 0.0})

        assert response.status_code == 409
        assert response.json()["detail"] == (
            "Pipette not homed. Home the machine first."
        )

    def test_an_unrecognized_error_says_something_went_wrong(
        self,
        kiosk_client: TestClient,
        live_control_plane: LiveControlPlane,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _set_homed(live_control_plane)
        ap = live_control_plane.service._autopipette
        with patch.object(ap, "move_axes", side_effect=OSError("disk gone")):
            response = kiosk_client.post("/move", json={"x": 1.0})

        assert response.status_code == 500
        assert response.json()["detail"] == "Something went wrong: disk gone"
        assert "OSError" in caplog.text

    def test_a_timeout_says_something_went_wrong(
        self, kiosk_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = kiosk_main._control_client
        assert client is not None

        def time_out(*_args: object, **_kwargs: object) -> None:
            raise TimeoutError("no reply from tapd")

        monkeypatch.setattr(client, "send_jsonrpc", time_out)

        response = kiosk_client.post("/home")

        assert response.status_code == 500
        assert response.json()["detail"] == "Something went wrong: no reply from tapd"


OUTPUTS = AxisConfig(
    outputs=(Output("nitrogen", "output_pin"), Output("fan", "fan_generic"))
)


def _with_outputs(plane: LiveControlPlane) -> FakeMoonrakerState:
    fake = plane.service.moonraker_state
    assert isinstance(fake, FakeMoonrakerState)
    fake.axis_config = OUTPUTS  # type: ignore[misc]
    return fake


class TestOutputs:
    """The Move page's Outputs view (issue #348): `/outputs`, `/trigger`."""

    def test_outputs_forwards_each_with_kind_and_state(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_outputs(live_control_plane).output_values = {"fan": 0.5}

        body = kiosk_client.get("/outputs").json()

        assert body["data"]["outputs"] == [
            {"name": "nitrogen", "kind": "output_pin", "value": None},
            {"name": "fan", "kind": "fan_generic", "value": 0.5},
        ]

    def test_trigger_sets_a_fan(
        self, kiosk_client: TestClient, live_control_plane: LiveControlPlane
    ) -> None:
        _with_outputs(live_control_plane)

        response = kiosk_client.post("/trigger", json={"name": "fan", "state": "0.3"})

        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "message": "Trigger 'fan' 0.3",
            "data": None,
        }

    def test_trigger_during_a_run_is_refused(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        _with_outputs(live_control_plane)
        live_control_plane.service._current = RunStatus(
            status="running", filename="a.pipette"
        )

        response = kiosk_client_with_moonraker.post(
            "/trigger", json={"name": "nitrogen", "state": "on"}
        )

        assert response.status_code == 409

    def test_ws_status_carries_live_output_state(
        self,
        kiosk_client_with_moonraker: TestClient,
        live_control_plane: LiveControlPlane,
    ) -> None:
        client = live_control_plane.service.client
        assert isinstance(client, FakeWebSocketClient)

        with kiosk_client_with_moonraker.websocket_connect("/ws/status") as ws:
            assert ws.receive_json()["outputs"] == {}

            client.trigger_notification(
                "notify_status_update",
                [
                    {
                        "output_pin nitrogen": {"value": 1.0},
                        "fan_generic fan": {"speed": 0.25},
                    },
                    1.0,
                ],
            )

            assert ws.receive_json()["outputs"] == {"nitrogen": 1.0, "fan": 0.25}
