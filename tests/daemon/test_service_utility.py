"""Unit tests for ``AutoPipetteService``'s utility commands (Phase 1 of the

ports-and-adapters migration, UtilityCommands group -- see CLAUDE.md).
Unlike other groups, every command here is migrated, including the
read-only ones (webcam, vol_to_mm, mm_to_vol), since each does a real
domain computation/lookup rather than rendering a `rich.table.Table`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.commands.tap_cmd_parsers import (
    GcodePrintArgs,
    TriggerArgs,
    VolToMmArgs,
    WaitArgs,
)
from tricca_autopipette.core.gcode_commands import GCode
from tricca_autopipette.core.volume_converter import VolumeConverter
from tricca_autopipette.daemon.moonraker_state import AxisConfig, Output
from tricca_autopipette.daemon.service import AutoPipetteService


class TestWait:
    def test_non_positive_duration_is_a_noop(self, service: AutoPipetteService) -> None:
        result = service.wait(WaitArgs(ms=0.0))

        assert result.ok is False
        assert "greater than zero" in result.message

    def test_emits_a_dwell(self, service: AutoPipetteService) -> None:
        result = service.wait(WaitArgs(ms=500.0))

        assert result.ok is True
        assert "500" in result.message


def _wire_trigger_pins(service: AutoPipetteService) -> list[list[str]]:
    """Configure two trigger channels and capture every G-code file written.

    Returns:
        A list that each ``write_gcode_file`` call's G-code is appended to.
    """
    service._autopipette.system_config.trigger_pins = {
        "air": "air_valve",
        "shake": "shaker",
    }
    service.client = FakeWebSocketClient()  # type: ignore[assignment]
    written: list[list[str]] = []
    real_write = service.gcode_manager.write_gcode_file

    def spy(gcode: list[GCode], *args: Any, **kwargs: Any) -> Path:
        written.append(list(gcode))
        return real_write(gcode, *args, **kwargs)

    service.gcode_manager.write_gcode_file = spy  # type: ignore[method-assign]
    return written


class TestTrigger:
    def test_unconfigured_channel_names_the_configured_ones(
        self, service: AutoPipetteService
    ) -> None:
        written = _wire_trigger_pins(service)

        result = service.trigger(TriggerArgs(channel="lid", state="on"))

        assert result.ok is False
        assert result.message == "Invalid channel 'lid'. Valid: air, shake"
        assert written == []

    def test_no_configured_channels_rejects_everything(
        self, service: AutoPipetteService
    ) -> None:
        service._autopipette.system_config.trigger_pins = {}

        result = service.trigger(TriggerArgs(channel="air", state="on"))

        assert result.ok is False
        assert result.message == "Invalid channel 'air'. Valid: (none configured)"

    def test_invalid_state_is_a_noop(self, service: AutoPipetteService) -> None:
        written = _wire_trigger_pins(service)

        result = service.trigger(TriggerArgs(channel="air", state="high"))

        assert result.ok is False
        assert result.message == "Invalid state 'high'. Valid: off, on"
        assert written == []

    def test_valid_call_sets_the_pin_even_when_unhomed(
        self, service: AutoPipetteService
    ) -> None:
        # The `service` fixture starts unhomed: trigger drives aux hardware,
        # not the gantry, so it's deliberately not homed-gated.
        written = _wire_trigger_pins(service)

        result = service.trigger(TriggerArgs(channel="AIR", state="On"))

        assert result.ok is True
        assert written == [["M400\n", "SET_PIN PIN=air_valve VALUE=1\n"]]

    def test_protocol_line_reaches_the_pin(self, service: AutoPipetteService) -> None:
        written = _wire_trigger_pins(service)

        result = service._dispatch_protocol_line("trigger shake off")

        assert result.ok is True
        assert written == [["M400\n", "SET_PIN PIN=shaker VALUE=0\n"]]


def _discover_outputs(service: AutoPipetteService) -> FakeMoonrakerState:
    state = service.moonraker_state
    assert isinstance(state, FakeMoonrakerState)
    state.axis_config = AxisConfig(  # type: ignore[misc]
        outputs=(Output("nitrogen", "output_pin"), Output("fan", "fan_generic"))
    )
    return state


class TestNamedOutputs:
    """Outputs discovered from Klipper's config (issue #348)."""

    def test_a_discovered_pin_is_set_by_its_name(
        self, service: AutoPipetteService
    ) -> None:
        written = _wire_trigger_pins(service)
        _discover_outputs(service)

        result = service.trigger(TriggerArgs(channel="nitrogen", state="on"))

        assert result.ok is True
        assert written == [["M400\n", "SET_PIN PIN=nitrogen VALUE=1\n"]]

    def test_a_fan_takes_a_fraction_and_on_off(
        self, service: AutoPipetteService
    ) -> None:
        written = _wire_trigger_pins(service)
        _discover_outputs(service)

        assert service.trigger(TriggerArgs(channel="fan", state="0.4")).ok
        assert service.trigger(TriggerArgs(channel="fan", state="on")).ok

        assert written == [
            ["M400\n", "SET_FAN_SPEED FAN=fan SPEED=0.4\n"],
            ["M400\n", "SET_FAN_SPEED FAN=fan SPEED=1\n"],
        ]

    @pytest.mark.parametrize(
        ("channel", "state", "message"),
        [
            ("nitrogen", "0.5", "Invalid state '0.5'. Valid: off, on"),
            ("fan", "1.5", "Invalid state '1.5'. Valid: off, on, or 0 to 1"),
            ("fan", "nan", "Invalid state 'nan'. Valid: off, on, or 0 to 1"),
        ],
    )
    def test_a_fraction_is_only_for_a_fan_and_within_0_to_1(
        self, service: AutoPipetteService, channel: str, state: str, message: str
    ) -> None:
        written = _wire_trigger_pins(service)
        _discover_outputs(service)

        result = service.trigger(TriggerArgs(channel=channel, state=state))

        assert (result.ok, result.message) == (False, message)
        assert written == []

    def test_unknown_names_lists_aliases_and_discovered_outputs(
        self, service: AutoPipetteService
    ) -> None:
        _wire_trigger_pins(service)
        _discover_outputs(service)

        result = service.trigger(TriggerArgs(channel="lid", state="on"))

        assert result.message == (
            "Invalid channel 'lid'. Valid: air, fan, nitrogen, shake"
        )

    def test_hidden_names_are_refused(self, service: AutoPipetteService) -> None:
        _wire_trigger_pins(service)
        _discover_outputs(service)

        assert not service.trigger(TriggerArgs(channel="_hidden", state="on")).ok

    def test_an_alias_to_a_discovered_fan_drives_the_fan(
        self, service: AutoPipetteService
    ) -> None:
        written = _wire_trigger_pins(service)
        _discover_outputs(service)
        service._autopipette.system_config.trigger_pins["blower"] = "fan"

        assert service.trigger(TriggerArgs(channel="blower", state="0.5")).ok
        assert written == [["M400\n", "SET_FAN_SPEED FAN=fan SPEED=0.5\n"]]

    def test_outputs_lists_each_with_its_kind_and_live_state(
        self, service: AutoPipetteService
    ) -> None:
        state = _discover_outputs(service)
        state.output_values = {"nitrogen": 1.0}

        result = service.outputs()

        assert result.ok is True
        assert result.data == {
            "outputs": [
                {"name": "nitrogen", "kind": "output_pin", "value": 1.0},
                {"name": "fan", "kind": "fan_generic", "value": None},
            ]
        }

    def test_outputs_without_any_says_so(self, service: AutoPipetteService) -> None:
        result = service.outputs()

        assert (result.ok, result.message) == (True, "No outputs configured")
        assert result.data == {"outputs": []}

    def test_cancel_turns_every_output_off(self, service: AutoPipetteService) -> None:
        _wire_trigger_pins(service)
        _discover_outputs(service)

        asyncio.run(service.cancel_run())

        client = service.client
        assert isinstance(client, FakeWebSocketClient)
        assert [r["method"] for r in client.sent_requests] == [
            "printer.print.cancel",
            "printer.gcode.script",
        ]
        assert client.sent_requests[1]["params"]["script"] == (
            "SET_PIN PIN=nitrogen VALUE=0\nSET_FAN_SPEED FAN=fan SPEED=0\n"
        )

    def test_cancel_without_outputs_sends_only_the_cancel(
        self, service: AutoPipetteService
    ) -> None:
        _wire_trigger_pins(service)

        asyncio.run(service.cancel_run())

        client = service.client
        assert isinstance(client, FakeWebSocketClient)
        assert [r["method"] for r in client.sent_requests] == ["printer.print.cancel"]


class TestGcodePrint:
    def test_empty_message_is_a_noop(self, service: AutoPipetteService) -> None:
        result = service.gcode_print(GcodePrintArgs(msg="   "))

        assert result.ok is False
        assert "empty" in result.message

    def test_queues_a_display_message(self, service: AutoPipetteService) -> None:
        result = service.gcode_print(GcodePrintArgs(msg="Protocol started"))

        assert result.ok is True
        assert "Protocol started" in result.message


def _cam(**overrides: Any) -> dict[str, Any]:
    cam: dict[str, Any] = {
        "name": "deck",
        "enabled": True,
        "service": "mjpegstreamer",
        "stream_url": "/webcam/?action=stream",
        "snapshot_url": "/webcam/?action=snapshot",
    }
    cam.update(overrides)
    return cam


def _wire_webcams(
    service: AutoPipetteService, *webcams: dict[str, Any]
) -> FakeWebSocketClient:
    client = FakeWebSocketClient(connected=True)
    client.queue_response({"result": {"webcams": list(webcams)}})
    service.client = client  # type: ignore[assignment]
    return client


class TestWebcamUrl:
    def test_resolves_a_registered_webcams_urls_against_the_hostname(
        self, service: AutoPipetteService
    ) -> None:
        client = _wire_webcams(service, _cam())

        result = service.webcam_url()

        assert client.sent_requests[0]["method"] == "server.webcams.list"
        assert result.ok is True
        base = f"http://{service.hostname}"
        assert result.data == {
            "url": f"{base}/webcam/?action=stream",
            "snapshot_url": f"{base}/webcam/?action=snapshot",
            "name": "deck",
        }
        assert result.message == f"{base}/webcam/?action=stream"

    def test_resolves_against_the_host_tapd_connects_to(
        self, service: AutoPipetteService
    ) -> None:
        # --local-connect, as on every CB1: the system file's hostname is
        # never used to reach Moonraker, and may still be the placeholder.
        service.hostname = "CHANGE-ME.local"
        service.uri = "ws://localhost/websocket"
        _wire_webcams(service, _cam())

        result = service.webcam_url()

        assert result.message == "http://localhost/webcam/?action=stream"
        assert result.data is not None
        assert result.data["snapshot_url"] == (
            "http://localhost/webcam/?action=snapshot"
        )

    def test_keeps_an_absolute_url(self, service: AutoPipetteService) -> None:
        _wire_webcams(
            service,
            _cam(stream_url="http://cam.lan/s", snapshot_url="http://cam.lan/p"),
        )

        result = service.webcam_url()

        assert result.data is not None
        assert result.data["url"] == "http://cam.lan/s"
        assert result.data["snapshot_url"] == "http://cam.lan/p"

    def test_no_snapshot_url_reads_as_none(self, service: AutoPipetteService) -> None:
        _wire_webcams(service, _cam(snapshot_url=""))

        result = service.webcam_url()

        assert result.data is not None
        assert result.data["snapshot_url"] is None

    def test_skips_a_disabled_webcam(self, service: AutoPipetteService) -> None:
        _wire_webcams(service, _cam(name="off", enabled=False), _cam(name="on"))

        result = service.webcam_url()

        assert result.data is not None
        assert result.data["name"] == "on"

    def test_none_registered_is_not_ok(self, service: AutoPipetteService) -> None:
        _wire_webcams(service, _cam(enabled=False))

        result = service.webcam_url()

        assert result.ok is False
        assert result.message == "No camera configured"

    def test_a_moonraker_error_is_not_ok(self, service: AutoPipetteService) -> None:
        client = FakeWebSocketClient(connected=True)
        client.queue_response({
            "error": {"code": -32601, "message": "Method not found"}
        })
        service.client = client  # type: ignore[assignment]

        result = service.webcam_url()

        assert result.ok is False
        assert result.message == "Camera lookup failed: Method not found"

    def test_a_timeout_is_not_ok(
        self, service: AutoPipetteService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = FakeWebSocketClient(connected=True)
        service.client = client  # type: ignore[assignment]

        def timeout(payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
            raise TimeoutError("no response in 5.0s")

        monkeypatch.setattr(client, "send_jsonrpc", timeout)

        result = service.webcam_url()

        assert result.ok is False
        assert result.message == "Camera lookup failed: no response in 5.0s"

    def test_unconnected_is_not_ok(self, service: AutoPipetteService) -> None:
        result = service.webcam_url()

        assert result.ok is False
        assert result.message == "No camera configured"


class TestVolToMm:
    def test_non_positive_volume_is_a_noop(self, service: AutoPipetteService) -> None:
        result = service.vol_to_mm(VolToMmArgs(vol=0.0))

        assert result.ok is False
        assert "greater than zero" in result.message

    def test_converts_volume_to_mm(self, service: AutoPipetteService) -> None:
        result = service.vol_to_mm(VolToMmArgs(vol=100.0))

        assert result.ok is True
        assert result.data is not None
        assert result.data["travel_mm"] > 0
        assert result.data["round_trip_vol"] == pytest.approx(100.0, rel=0.05)


class TestMmToVol:
    def test_negative_travel_is_a_noop(self, service: AutoPipetteService) -> None:
        result = service.mm_to_vol(-5)

        assert result.ok is False
        assert "negative" in result.message

    def test_converts_mm_to_volume(self, service: AutoPipetteService) -> None:
        forward = service.vol_to_mm(VolToMmArgs(vol=100.0))
        assert forward.data is not None
        # Fractional mm, not rounded: the old steps_to_vol truncated to int.
        travel_mm = forward.data["travel_mm"]

        result = service.mm_to_vol(travel_mm)

        assert result.ok is True
        assert result.data is not None
        assert result.data["vol"] == pytest.approx(100.0, rel=1e-6)


class TestSeeCalibration:
    def test_unknown_liquid_raises(self, service: AutoPipetteService) -> None:
        with pytest.raises(ValueError, match="not found"):
            service.see_calibration("no_such_liquid")

    def test_defaults_to_the_active_liquid(self, service: AutoPipetteService) -> None:
        autopipette = service._autopipette

        result = service.see_calibration(None)

        assert result.ok is True
        assert result.data is not None
        assert result.data["liquid"] == autopipette.active_liquid

    def test_falls_back_to_pipette_default_when_liquid_has_no_override(
        self, service: AutoPipetteService
    ) -> None:
        # None of the default liquid profiles override calibration -- see
        # config/liquids/*.json -- so every one of them reports the
        # pipette's base curve.
        result = service.see_calibration("water")

        assert result.ok is True
        assert result.data is not None
        assert result.data["source"] == "pipette default"
        syringe = service._autopipette.syringe
        assert result.data["volumes_ul"] == syringe.calibration_volumes
        assert result.data["travel_mm"] == syringe.calibration_mm

    def test_uses_the_liquid_override_when_present(
        self, service: AutoPipetteService
    ) -> None:
        autopipette = service._autopipette
        liquid = autopipette.system_config.liquids["methanol"]
        liquid.calibration_volumes = [0.0, 100.0]
        liquid.calibration_mm = [0.0, 50.0]

        result = service.see_calibration("methanol")

        assert result.ok is True
        assert result.data is not None
        assert result.data["source"] == "liquid override"
        assert result.data["volumes_ul"] == [0.0, 100.0]
        assert result.data["travel_mm"] == [0.0, 50.0]

    def test_slope_and_intercept_match_a_fresh_fit(
        self, service: AutoPipetteService
    ) -> None:
        result = service.see_calibration("water")

        assert result.data is not None
        volumes = result.data["volumes_ul"]
        travel = result.data["travel_mm"]
        expected_slope, expected_intercept = VolumeConverter(
            volumes, travel
        ).get_fit_coefficients()

        assert result.data["slope"] == pytest.approx(expected_slope)
        assert result.data["intercept"] == pytest.approx(expected_intercept)

    def test_does_not_mutate_the_currently_active_converter(
        self, service: AutoPipetteService
    ) -> None:
        """Regression test: inspecting a non-active liquid must not swap

        out `autopipette.volume_converter`, which reflects whichever
        liquid is actually active -- a live run must keep using the
        active liquid's real converter regardless of what's been
        inspected via `see_calibration`.
        """
        autopipette = service._autopipette
        original_converter = autopipette.volume_converter
        liquid = autopipette.system_config.liquids["methanol"]
        liquid.calibration_volumes = [0.0, 100.0]
        liquid.calibration_mm = [0.0, 999.0]

        service.see_calibration("methanol")

        assert autopipette.volume_converter is original_converter
