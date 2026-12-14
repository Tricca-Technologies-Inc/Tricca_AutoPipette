"""Tests for discovering plate/plunger axis configuration from Klipper (issue #138).

The status dicts mirror what ``printer.objects.query`` returns for the
Tricca_Autopipette_Configs CFG-1 config (``plate-macros.cfg``'s
``_PLATE_CFG``/``_PIPETTE_CFG``, ``octopus-plates.cfg``'s
``[manual_stepper plateN]``, CFG-3's stage-2 plunger limits).
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    MoonrakerStateTracker,
    Output,
    PipetteAxis,
    PlateAxis,
    live_output_values,
    merge_live_outputs,
    parse_axis_config,
)
from tricca_autopipette.daemon.service import AutoPipetteService
from tricca_autopipette.moonraker.moonraker_requests import MoonrakerRequests


def klipper_status() -> dict[str, Any]:
    # A two-plate, stage-2 machine's ``printer.objects.query`` status.
    return {
        "gcode_macro _PLATE_CFG": {
            "axes": {"plate1": "U", "plate2": "V"},
            "z_safe": 0.0,
            "park_tol": 0.1,
            "safe_stops": {"plate1": [0, 350], "plate2": [0, 120, 350]},
            "limit_velocity": 50,
            "limit_accel": 500,
        },
        "gcode_macro _PIPETTE_CFG": {
            "axis": "P",
            "stage": 2,
            "limit_velocity": 50,
            "limit_accel": 200,
            "max_travel": 60,
        },
        "configfile": {
            "settings": {
                "manual_stepper plate1": {"position_min": 0.0, "position_max": 350.0},
                "manual_stepper plate2": {"position_min": 0.0, "position_max": 350.0},
                "manual_stepper pipette_stepper": {
                    "position_min": -60.0,
                    "position_max": 0.0,
                },
            }
        },
    }


class TestParseAxisConfig:
    def test_full_status_produces_description_with_safe_list(self) -> None:
        assert parse_axis_config(klipper_status()) == AxisConfig(
            plates=(
                PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),
                PlateAxis("plate2", "V", 0.0, 350.0, (0.0, 120.0, 350.0)),
            ),
            z_safe=0.0,
            park_tol=0.1,
            pipette=PipetteAxis("P", 2, -60.0, 0.0),
            limit_velocity=50.0,
            limit_accel=500.0,
        )

    def test_plate_shake_is_available_only_with_klippers_macro(self) -> None:
        # Issue #379: configfile.settings lists every section, lowercased.
        status = klipper_status()
        assert parse_axis_config(status).plate_shake is False

        status["configfile"]["settings"]["gcode_macro plate_shake"] = {}
        assert parse_axis_config(status).plate_shake is True

    def test_stage_one_plunger_has_no_limits(self) -> None:
        status = klipper_status()
        status["gcode_macro _PIPETTE_CFG"]["stage"] = 1
        del status["configfile"]["settings"]["manual_stepper pipette_stepper"]

        assert parse_axis_config(status).pipette == PipetteAxis("P", 1, None, None)

    def test_absent_objects_mean_not_configured(self) -> None:
        status = {"configfile": {"settings": {"printer": {"kinematics": "corexy"}}}}

        assert parse_axis_config(status) == AxisConfig()


def _tracker(client: FakeWebSocketClient) -> MoonrakerStateTracker:
    return MoonrakerStateTracker(
        client,  # type: ignore[arg-type]
        MoonrakerRequests(),
        spawn=lambda work: work(),
    )


class TestTrackerAxisConfig:
    def test_queries_the_axis_objects_after_start(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({"result": {"status": {}}})
        fake_websocket_client.queue_response({"result": {"status": klipper_status()}})
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        description = tracker.axis_config

        query = fake_websocket_client.sent_requests[-1]
        assert query["method"] == "printer.objects.query"
        assert set(query["params"]["objects"]) == {
            "gcode_macro _PLATE_CFG",
            "gcode_macro _PIPETTE_CFG",
            "configfile",
        }
        assert description == parse_axis_config(klipper_status())

    def test_klipper_restart_refreshes_the_description(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({"result": {"status": {}}})
        fake_websocket_client.queue_response({"result": {"status": {}}})
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        assert tracker.axis_config == AxisConfig()  # old config: no plate objects

        fake_websocket_client.queue_response({"result": {"status": {}}})  # resubscribe
        fake_websocket_client.queue_response({"result": {"status": klipper_status()}})
        fake_websocket_client.trigger_notification("notify_klippy_ready", None)

        assert tracker.axis_config == parse_axis_config(klipper_status())

    def test_failed_query_reads_as_not_configured(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({"result": {"status": {}}})
        fake_websocket_client.queue_response({
            "error": {"message": "Klippy Host not connected"}
        })
        tracker = _tracker(fake_websocket_client)

        tracker.start()

        assert tracker.axis_config == AxisConfig()


class TestSystemSummary:
    def test_reports_discovered_axes(self, service: AutoPipetteService) -> None:
        discovered = parse_axis_config(klipper_status())
        service.moonraker_state.axis_config = discovered  # type: ignore[union-attr]

        data = service.system_summary().data or {}

        assert data["extra_axes"] == asdict(discovered)
        assert data["extra_axes"]["plates"][1]["safe_stops"] == (0.0, 120.0, 350.0)

    def test_unupgraded_machine_reports_not_configured(
        self, service: AutoPipetteService
    ) -> None:
        data = service.system_summary().data or {}

        assert data["extra_axes"] == asdict(AxisConfig())
        assert data["pipette_model"] == "P100_Vertical"  # existing fields intact

    def test_no_moonraker_connection_reports_not_configured(
        self, service: AutoPipetteService
    ) -> None:
        service.moonraker_state = None

        assert service.system_summary().data["extra_axes"] == asdict(AxisConfig())  # type: ignore[index]


def _outputs_status() -> dict[str, Any]:
    return {
        "configfile": {
            "settings": {
                "output_pin nitrogen": {"pin": "PF7", "shutdown_value": 0.0},
                "output_pin _hidden": {"pin": "PA1"},
                "fan_generic fan": {"pin": "PF9"},
                "fan_generic _klipper_own": {"pin": "PB1"},
                "printer": {"kinematics": "corexy"},
            }
        }
    }


class TestOutputs:
    """Named outputs discovered from Klipper's configfile (issue #348)."""

    def test_output_pins_and_generic_fans_are_discovered_hidden_ones_skipped(
        self,
    ) -> None:
        assert parse_axis_config(_outputs_status()).outputs == (
            Output("nitrogen", "output_pin"),
            Output("fan", "fan_generic"),
        )

    def test_discovered_outputs_are_subscribed_and_tracked_live(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({"result": {"status": {}}})
        fake_websocket_client.queue_response({"result": {"status": _outputs_status()}})
        fake_websocket_client.queue_response({
            "result": {
                "status": {
                    "webhooks": {"state": "ready"},
                    "output_pin nitrogen": {"value": 1.0},
                    "fan_generic fan": {"speed": 0.25},
                }
            }
        })
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        assert tracker.axis_config.outputs  # discovery re-subscribes

        subscribe = fake_websocket_client.sent_requests[-1]
        assert subscribe["method"] == "printer.objects.subscribe"
        objects = subscribe["params"]["objects"]
        assert objects["output_pin nitrogen"] == ["value"]
        assert objects["fan_generic fan"] == ["speed"]
        assert (tracker.output_value("nitrogen"), tracker.output_value("fan")) == (
            1.0,
            0.25,
        )

        fake_websocket_client.trigger_notification(
            "notify_status_update", [{"fan_generic fan": {"speed": 0.0}}, 1.0]
        )
        assert (tracker.output_value("nitrogen"), tracker.output_value("fan")) == (
            1.0,
            0.0,
        )

    def test_live_values_are_keyed_by_name(self) -> None:
        live: dict[str, dict[str, Any]] = {}

        assert merge_live_outputs(
            live,
            {"output_pin nitrogen": {"value": 1.0}, "toolhead": {}},
        )
        assert not merge_live_outputs(live, {"toolhead": {}})
        assert live_output_values(live) == {"nitrogen": 1.0}
