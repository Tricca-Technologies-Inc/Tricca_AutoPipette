"""Unit tests for ``daemon/moonraker_state.py``'s ``MoonrakerStateTracker``.

Uses `FakeWebSocketClient` (the same fake `AutoPipetteService`-layer tests
build against) plus a real `MoonrakerRequests`, since the tracker's whole
job is translating between the two -- there is no Moonraker-boundary fake
specific to this module to build, just canned `send_jsonrpc` responses.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.daemon.moonraker_state import (
    DB_KEY_CURRENT_LIQUID,
    DB_KEY_HAS_LIQUID,
    DB_KEY_TIP_LIQUID_STATE,
    DB_KEY_TIP_PRESENCE,
    DB_KEY_TIP_STATE,
    DB_NAMESPACE,
    MoonrakerStateTracker,
)
from tricca_autopipette.moonraker.moonraker_requests import MoonrakerRequests


def _tracker(
    client: FakeWebSocketClient, *, klippy_ready: bool = True
) -> MoonrakerStateTracker:
    # By default Klippy has already reported `ready`: a fresh tracker reads
    # it `unknown` until Moonraker says otherwise (issue #303), which would
    # fail every homed gate closed.
    tracker = MoonrakerStateTracker(
        client,  # type: ignore[arg-type]
        MoonrakerRequests(),
        spawn=lambda work: work(),
    )
    if klippy_ready:
        tracker._apply_status({"webhooks": {"state": "ready"}})
    return tracker


class TestStart:
    def test_registers_status_update_handler(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker.start()

        assert "notify_status_update" in fake_websocket_client.handlers

    def test_subscribes_to_gantry_job_and_extra_axis_state(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker.start()

        assert len(fake_websocket_client.sent_requests) == 1
        request = fake_websocket_client.sent_requests[0]
        assert request["method"] == "printer.objects.subscribe"
        assert set(request["params"]["objects"]) == {
            "webhooks",
            "toolhead",
            "print_stats",
            "display_status",
            "virtual_sdcard",
            "gcode_macro _PLATE_STATE",
            "gcode_macro _PIPETTE_STATE",
            "gcode_macro _SAFETY",
            "stepper_enable",
            "gcode_move",
        }
        assert request["params"]["objects"]["gcode_macro _SAFETY"] == [
            "descent_check",
            "plate_z_check",
        ]

    def test_applies_initial_status_from_subscribe_response(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({
            "result": {
                "status": {
                    "toolhead": {"homed_axes": "xyz"},
                    "print_stats": {"state": "printing"},
                }
            }
        })
        tracker = _tracker(fake_websocket_client)

        tracker.start()

        assert tracker.is_homed() is True
        assert tracker.print_state == "printing"

    def test_tolerates_a_response_with_no_result(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({})
        tracker = _tracker(fake_websocket_client)

        tracker.start()  # must not raise

        assert tracker.is_homed() is False
        assert tracker.print_state == "standby"


class TestIsHomed:
    def test_false_before_any_status_is_applied(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        assert tracker.is_homed() is False

    def test_true_once_x_y_z_all_reported_homed(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker._apply_status({"toolhead": {"homed_axes": ["x", "y", "z"]}})

        assert tracker.is_homed() is True

    def test_false_when_an_axis_is_missing(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker._apply_status({"toolhead": {"homed_axes": "xy"}})

        assert tracker.is_homed() is False

    def test_extra_axes_beyond_xyz_still_count_as_homed(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker._apply_status({"toolhead": {"homed_axes": "xyze"}})

        assert tracker.is_homed() is True

    def test_a_later_status_can_clear_homed_state(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({"toolhead": {"homed_axes": "xyz"}})
        assert tracker.is_homed() is True

        tracker._apply_status({"toolhead": {"homed_axes": ""}})

        assert tracker.is_homed() is False


def _push(client: FakeWebSocketClient, status: dict[str, object]) -> None:
    client.trigger_notification("notify_status_update", [status, 0.0])


def _enabled(plate2: bool, pipette: bool) -> dict[str, object]:
    return {
        "steppers": {
            "manual_stepper plate1": False,
            "manual_stepper plate2": plate2,
            "manual_stepper pipette_stepper": pipette,
        }
    }


class TestExtraAxisHomedState:
    """Issue #140: plate/plunger "homed" = Klipper's macro flag AND the
    stepper still enabled, both read live from Moonraker pushes.
    """

    def test_homed_flags_follow_home_m84_reenable_rehome(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        _push(
            fake_websocket_client,
            {
                "gcode_macro _PLATE_STATE": {"plate1": 0, "plate2": 0},
                "gcode_macro _PIPETTE_STATE": {"homed": 0},
                "stepper_enable": _enabled(plate2=False, pipette=False),
            },
        )
        assert tracker.is_plate_homed("plate2") is False
        assert tracker.is_plunger_homed() is False

        # Home plate2 and the plunger.
        _push(
            fake_websocket_client,
            {
                "gcode_macro _PLATE_STATE": {"plate2": 1},
                "gcode_macro _PIPETTE_STATE": {"homed": 1},
                "stepper_enable": _enabled(plate2=True, pipette=True),
            },
        )
        assert tracker.is_plate_homed("plate2") is True
        assert tracker.is_plate_homed("plate1") is False
        assert tracker.is_plunger_homed() is True

        # M84: Klipper clears the flags and disables the steppers.
        _push(
            fake_websocket_client,
            {
                "gcode_macro _PLATE_STATE": {"plate2": 0},
                "gcode_macro _PIPETTE_STATE": {"homed": 0},
                "stepper_enable": _enabled(plate2=False, pipette=False),
            },
        )
        assert tracker.is_plate_homed("plate2") is False
        assert tracker.is_plunger_homed() is False

        # Re-enabling the steppers alone doesn't restore homed state.
        _push(fake_websocket_client, {"stepper_enable": _enabled(True, True)})
        assert tracker.is_plate_homed("plate2") is False
        assert tracker.is_plunger_homed() is False

        # Re-home.
        _push(
            fake_websocket_client,
            {
                "gcode_macro _PLATE_STATE": {"plate2": 1},
                "gcode_macro _PIPETTE_STATE": {"homed": 1},
            },
        )
        assert tracker.is_plate_homed("plate2") is True
        assert tracker.is_plunger_homed() is True

    def test_flag_set_but_stepper_disabled_is_not_homed(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # Klipper's own motors-off (e.g. a failed G28) disables the stepper
        # without going through M84, so the flag can be stale.
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({
            "gcode_macro _PLATE_STATE": {"plate2": 1},
            "gcode_macro _PIPETTE_STATE": {"homed": 1},
            "stepper_enable": _enabled(plate2=False, pipette=False),
        })

        assert tracker.is_plate_homed("plate2") is False
        assert tracker.is_plunger_homed() is False

    def test_machine_without_extra_axes_reads_unhomed_and_gantry_unchanged(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # Klipper omits objects it doesn't have from the subscribe response.
        fake_websocket_client.queue_response({
            "result": {
                "status": {
                    "toolhead": {"homed_axes": "xyz"},
                    "stepper_enable": {"steppers": {"stepper_x": True}},
                }
            }
        })
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        assert tracker.is_homed() is True
        assert tracker.homed_axes == frozenset("xyz")
        assert tracker.is_plate_homed("plate1") is False
        assert tracker.is_plunger_homed() is False

    def test_axis_position_reads_gcode_move_via_axis_map(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({
            "gcode_move": {
                "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "V": 4},
                "position": [10.0, 20.0, 0.0, 0.0, 120.0],
            }
        })
        # A later push carrying only the position keeps the axis map.
        tracker._apply_status({
            "gcode_move": {"position": [10.0, 20.0, 0.0, 0.0, 350.0]}
        })

        assert tracker.axis_position("V") == pytest.approx(350.0)
        assert tracker.axis_position("U") is None


@pytest.mark.parametrize("var", ["descent_check", "plate_z_check"])
class TestSafetyVariables:
    """Klipper's ``_SAFETY`` switches, read live.

    ``descent_check`` is I2 (issue #309); ``plate_z_check`` I1/I4 (#388).
    """

    def test_unknown_until_klipper_reports_it(
        self, fake_websocket_client: FakeWebSocketClient, var: str
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        assert tracker.safety_variable(var) is None

    def test_follows_pushes_and_calls_back_on_each_change(
        self, fake_websocket_client: FakeWebSocketClient, var: str
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        seen: list[bool | None] = []
        tracker.on_safety_change(lambda: seen.append(tracker.safety_variable(var)))

        _push(fake_websocket_client, {SAFETY: {var: True}})
        _push(fake_websocket_client, {SAFETY: {var: False}})
        _push(fake_websocket_client, {"toolhead": {"homed_axes": "xyz"}})

        assert tracker.safety_variable(var) is False
        assert seen == [True, False]

    def test_off_stays_off_while_klippy_is_shut_down(
        self, fake_websocket_client: FakeWebSocketClient, var: str
    ) -> None:
        # A shutdown keeps Klipper's macro variables; only a restart resets
        # them, so "off" must not read as anything else in between.
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        _push(fake_websocket_client, {SAFETY: {var: False}})

        fake_websocket_client.trigger_notification("notify_klippy_shutdown", None)

        assert tracker.safety_variable(var) is False

    def test_a_klipper_restart_reads_the_fresh_value(
        self, fake_websocket_client: FakeWebSocketClient, var: str
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        _push(fake_websocket_client, {SAFETY: {var: False}})
        seen: list[bool | None] = []
        tracker.on_safety_change(lambda: seen.append(tracker.safety_variable(var)))
        fake_websocket_client.queue_response({
            "result": {"status": {SAFETY: {var: True}}}
        })

        fake_websocket_client.trigger_notification("notify_klippy_ready", None)

        assert tracker.safety_variable(var) is True
        assert seen == [None, True]


SAFETY = "gcode_macro _SAFETY"


class TestStatusUpdateNotifications:
    def test_notification_updates_homed_axes(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        fake_websocket_client.trigger_notification(
            "notify_status_update",
            [{"toolhead": {"homed_axes": "xyz"}}, 123.0],
        )

        assert tracker.is_homed() is True

    def test_notification_params_as_bare_dict_also_works(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        fake_websocket_client.trigger_notification(
            "notify_status_update", {"toolhead": {"homed_axes": "xyz"}}
        )

        assert tracker.is_homed() is True

    def test_empty_params_are_ignored(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        fake_websocket_client.trigger_notification("notify_status_update", [])
        fake_websocket_client.trigger_notification("notify_status_update", None)

        assert tracker.is_homed() is False
        assert tracker.print_state == "standby"

    def test_non_dict_candidate_is_ignored(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()

        fake_websocket_client.trigger_notification("notify_status_update", [None])

        assert tracker.is_homed() is False


class TestPrintStateCallbacks:
    def test_callback_invoked_on_state_change(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[str] = []
        tracker.on_print_state_change(seen.append)

        tracker._apply_status({"print_stats": {"state": "printing"}})

        assert seen == ["printing"]
        assert tracker.print_state == "printing"

    def test_callback_not_invoked_when_state_is_unchanged(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({"print_stats": {"state": "printing"}})
        seen: list[str] = []
        tracker.on_print_state_change(seen.append)

        tracker._apply_status({"print_stats": {"state": "printing"}})

        assert seen == []

    def test_multiple_callbacks_all_invoked_in_registration_order(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[str] = []
        tracker.on_print_state_change(lambda state: seen.append(f"a:{state}"))
        tracker.on_print_state_change(lambda state: seen.append(f"b:{state}"))

        tracker._apply_status({"print_stats": {"state": "complete"}})

        assert seen == ["a:complete", "b:complete"]


class TestKlipperRestart:
    """A Klipper restart drops Moonraker's status subscription."""

    def test_resubscribes_and_applies_the_fresh_status(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({
            "result": {"status": {"toolhead": {"homed_axes": "xyz"}}}
        })
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        fake_websocket_client.queue_response({
            "result": {"status": {"toolhead": {"homed_axes": ""}}}
        })

        sent_before = len(fake_websocket_client.sent_requests)

        fake_websocket_client.trigger_notification("notify_klippy_ready", None)

        # Then the config query, which re-discovers outputs (issue #348).
        assert fake_websocket_client.sent_requests[sent_before]["method"] == (
            "printer.objects.subscribe"
        )
        assert not tracker.is_homed()


class TestReconnect:
    """A new Moonraker connection carries no subscription (issue #258)."""

    def test_reconnect_resubscribes_and_applies_the_fresh_status(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({
            "result": {"status": {"toolhead": {"homed_axes": "xyz"}}}
        })
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        fake_websocket_client.queue_response({
            "result": {"status": {"toolhead": {"homed_axes": ""}}}
        })

        fake_websocket_client.trigger_connect()

        assert fake_websocket_client.sent_requests[-1]["method"] == (
            "printer.objects.subscribe"
        )
        assert not tracker.is_homed()

    def test_a_failed_subscribe_is_logged_not_raised(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # Moonraker up, Klippy not: tapd must start and wait for klippy_ready.
        fake_websocket_client.queue_response({
            "error": {"message": "Klippy Host not connected"}
        })
        tracker = _tracker(fake_websocket_client)

        tracker.start()

        assert "notify_klippy_ready" in fake_websocket_client.handlers


class TestSnapshotAsPush:
    """The subscribe snapshot reaches a relay wrapping the handler (#258).

    Pushes are diffs against that snapshot, so a client mirroring them
    (the kiosk, over ``ws.subscribe``) needs the snapshot too.
    """

    def test_refresh_feeds_the_snapshot_through_the_registered_handler(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        own = fake_websocket_client.handlers["notify_status_update"]
        relayed: list[Any] = []

        def relay(params: Any) -> None:
            own(params)
            relayed.append(params)

        fake_websocket_client.register_handler("notify_status_update", relay)
        fake_websocket_client.queue_response({
            "result": {"status": {"toolhead": {"homed_axes": "xyz"}}}
        })

        tracker.refresh()

        assert relayed == [[{"toolhead": {"homed_axes": "xyz"}}]]
        assert tracker.is_homed()


class TestKlippyState:
    """Live state is unknown while Klippy isn't ready (issue #258)."""

    def _homed(self, client: FakeWebSocketClient) -> MoonrakerStateTracker:
        client.queue_response({
            "result": {
                "status": {
                    "webhooks": {"state": "ready", "state_message": "Printer is ready"},
                    "toolhead": {"homed_axes": "xyz"},
                    "gcode_macro _PLATE_STATE": {"plate1": 1},
                    "stepper_enable": {"steppers": {"manual_stepper plate1": True}},
                    "gcode_move": {
                        "position": [0.0, 0.0, 0.0, 0.0, 12.0],
                        "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "U": 4},
                    },
                }
            }
        })
        tracker = _tracker(client)
        tracker.start()
        assert tracker.is_homed()
        return tracker

    def test_unknown_until_moonraker_reports_fails_gates_closed(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # Issue #303: a snapshot without webhooks says nothing about Klippy.
        fake_websocket_client.queue_response({
            "result": {
                "status": {
                    "toolhead": {"homed_axes": "xyz"},
                    "gcode_macro _PLATE_STATE": {"plate1": 1},
                    "stepper_enable": {"steppers": {"manual_stepper plate1": True}},
                    "gcode_move": {
                        "position": [0.0, 0.0, 0.0, 0.0, 12.0],
                        "axis_map": {"X": 0, "Y": 1, "Z": 2, "E": 3, "U": 4},
                    },
                }
            }
        })
        tracker = _tracker(fake_websocket_client, klippy_ready=False)
        assert tracker.klippy_state == "unknown"

        tracker.start()

        assert tracker.klippy_state == "unknown"
        assert not tracker.klippy_ready
        assert not tracker.is_homed()
        assert tracker.homed_axes == frozenset()
        assert not tracker.is_plate_homed("plate1")
        assert tracker.axis_position("U") is None

    def test_subscribes_to_webhooks(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = self._homed(fake_websocket_client)

        subscribe = fake_websocket_client.sent_requests[0]
        assert "webhooks" in subscribe["params"]["objects"]
        assert tracker.klippy_state == "ready"

    def test_shutdown_reads_unhomed_with_klippers_reason(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = self._homed(fake_websocket_client)
        seen: list[str] = []
        tracker.on_klippy_state_change(seen.append)

        fake_websocket_client.trigger_notification("notify_klippy_shutdown", None)
        tracker._apply_status({
            "webhooks": {"state": "shutdown", "state_message": "MCU 'mcu' shutdown"}
        })

        assert tracker.klippy_state == "shutdown"
        assert tracker.klippy_message == "MCU 'mcu' shutdown"
        assert seen == ["shutdown"]
        assert not tracker.is_homed()
        assert tracker.homed_axes == frozenset()
        assert not tracker.is_plate_homed("plate1")
        assert tracker.axis_position("U") is None

    def test_disconnect_reads_unhomed(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = self._homed(fake_websocket_client)

        fake_websocket_client.trigger_notification("notify_klippy_disconnected", None)

        assert tracker.klippy_state == "disconnected"
        assert not tracker.is_homed()

    def test_ready_reads_unhomed_until_the_new_snapshot_says_otherwise(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # A restarted Klippy has homed nothing; the old state must not
        # leak through before the fresh subscription answers.
        tracker = self._homed(fake_websocket_client)
        fake_websocket_client.queue_response({"error": {"message": "busy"}})

        fake_websocket_client.trigger_notification("notify_klippy_ready", None)

        assert tracker.klippy_state == "ready"
        assert not tracker.is_homed()
        assert not tracker.is_plate_homed("plate1")
        assert tracker.axis_position("U") is None

    def test_ready_again_restores_the_fresh_status(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = self._homed(fake_websocket_client)
        fake_websocket_client.trigger_notification("notify_klippy_disconnected", None)
        fake_websocket_client.queue_response({
            "result": {
                "status": {
                    "webhooks": {"state": "ready", "state_message": ""},
                    "toolhead": {"homed_axes": "xyz"},
                }
            }
        })

        fake_websocket_client.trigger_notification("notify_klippy_ready", None)

        assert tracker.klippy_state == "ready"
        assert tracker.is_homed()


class TestPrintMessage:
    """``print_stats.message`` carries Klipper's error text (issue #150)."""

    def test_message_is_known_when_the_state_callback_fires(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[str] = []
        tracker.on_print_state_change(lambda _state: seen.append(tracker.print_message))

        tracker._apply_status({
            "print_stats": {
                "state": "error",
                "message": "Move refused by interlock: plate1 not homed",
            }
        })

        assert seen == ["Move refused by interlock: plate1 not homed"]

    def test_message_survives_a_push_that_omits_it(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({"print_stats": {"message": "boom"}})

        tracker._apply_status({"print_stats": {"state": "error"}})

        assert tracker.print_message == "boom"

    def test_falls_back_to_the_last_gcode_error(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # Mainsail's on_error_gcode CANCEL_PRINT resets the print before
        # Klipper can note the error, so print_stats.message stays empty;
        # the error only reaches clients as a "!! " gcode response (#187).
        tracker = _tracker(fake_websocket_client)
        tracker.start()
        respond = fake_websocket_client.handlers["notify_gcode_response"]
        tracker._apply_status({"print_stats": {"state": "printing", "message": ""}})

        respond(["!! Endstop z3 still triggered after retract"])
        respond(['// Unknown command:"TURN_OFF_HEATERS"'])
        tracker._apply_status({"print_stats": {"state": "cancelled"}})

        assert tracker.print_message == "Endstop z3 still triggered after retract"

    def test_print_stats_message_wins_over_the_gcode_error(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._on_gcode_response(["!! first"])

        tracker._apply_status({"print_stats": {"state": "error", "message": "boom"}})

        assert tracker.print_message == "boom"

    def test_a_new_print_clears_the_gcode_error(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._on_gcode_response(["!! old failure"])

        tracker._apply_status({"print_stats": {"state": "printing", "message": ""}})

        assert tracker.print_message == ""

    def test_clear_gcode_error_forgets_it(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._on_gcode_response(["!! old failure"])
        assert tracker.gcode_error == "old failure"

        tracker.clear_gcode_error()

        assert tracker.gcode_error == ""


class TestDisplayMessage:
    """``display_status.message`` is the reason shown before a ``PAUSE``."""

    def test_message_is_known_when_the_pause_fires(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[str] = []
        tracker.on_print_state_change(
            lambda _state: seen.append(tracker.display_message)
        )

        tracker._apply_status({
            "display_status": {"message": "Out of tips"},
            "print_stats": {"state": "paused"},
        })

        assert seen == ["Out of tips"]

    def test_a_cleared_message_reads_empty(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        tracker._apply_status({"display_status": {"message": "x"}})

        tracker._apply_status({"display_status": {"message": None}})

        assert tracker.display_message == ""


class TestProgress:
    """``virtual_sdcard.progress`` is how far through its G-code file a job is."""

    def test_a_progress_change_calls_back_with_the_new_value(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[float] = []
        tracker.on_progress_change(seen.append)

        tracker._apply_status({"virtual_sdcard": {"progress": 0.25}})
        tracker._apply_status({"virtual_sdcard": {"progress": 0.25}})
        tracker._apply_status({"virtual_sdcard": {"progress": 0.5}})

        assert seen == [0.25, 0.5]
        assert tracker.progress == pytest.approx(0.5)

    def test_a_push_without_progress_changes_nothing(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)
        seen: list[float] = []
        tracker.on_progress_change(seen.append)

        tracker._apply_status({"virtual_sdcard": {"is_active": True}})

        assert seen == []
        assert tracker.progress is None


class TestLoadTipLiquidState:
    def test_returns_all_three_keys_when_stored(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({
            "result": {
                "value": {
                    DB_KEY_TIP_STATE: "attached",
                    DB_KEY_HAS_LIQUID: True,
                    DB_KEY_CURRENT_LIQUID: "water",
                }
            }
        })
        tracker = _tracker(fake_websocket_client)

        result = tracker.load_tip_liquid_state()

        assert result == {
            DB_KEY_TIP_STATE: "attached",
            DB_KEY_HAS_LIQUID: True,
            DB_KEY_CURRENT_LIQUID: "water",
        }
        requests = fake_websocket_client.sent_requests
        assert [r["method"] for r in requests] == ["server.database.get_item"]
        assert requests[0]["params"]["key"] == DB_KEY_TIP_LIQUID_STATE
        assert requests[0]["params"]["namespace"] == DB_NAMESPACE

    def test_first_run_with_nothing_stored_returns_empty(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # First run: the key has never been persisted, so Moonraker's
        # `get_item` response lacks the shape `load_tip_liquid_state`
        # expects, and the lookup falls into the `except` branch.
        fake_websocket_client.queue_response({})
        tracker = _tracker(fake_websocket_client)

        result = tracker.load_tip_liquid_state()

        assert result == {}

    def test_non_mapping_value_is_ignored(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        # A stored value from before this key existed in this shape, or any
        # other malformed record, must not raise or be handed onward.
        fake_websocket_client.queue_response({"result": {"value": "not-a-dict"}})
        tracker = _tracker(fake_websocket_client)

        result = tracker.load_tip_liquid_state()

        assert result == {}


class TestSaveTipLiquidState:
    def test_sends_one_post_item_for_all_three_fields(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker.save_tip_liquid_state("attached", True, "water")

        requests = fake_websocket_client.sent_requests
        assert [r["method"] for r in requests] == ["server.database.post_item"]
        assert requests[0]["params"]["key"] == DB_KEY_TIP_LIQUID_STATE
        assert requests[0]["params"]["namespace"] == DB_NAMESPACE
        assert requests[0]["params"]["value"] == {
            DB_KEY_TIP_STATE: "attached",
            DB_KEY_HAS_LIQUID: True,
            DB_KEY_CURRENT_LIQUID: "water",
        }

    def test_current_liquid_none_is_persisted_as_none(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        tracker = _tracker(fake_websocket_client)

        tracker.save_tip_liquid_state("none", False, None)

        requests = fake_websocket_client.sent_requests
        assert requests[0]["params"]["value"][DB_KEY_CURRENT_LIQUID] is None


class TestLoadTipPresence:
    def test_returns_stored_mapping(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        snapshot = {"tipbox_a": {"consumed": ["A1"], "rows": 8, "cols": 12}}
        fake_websocket_client.queue_response({"result": {"value": snapshot}})
        tracker = _tracker(fake_websocket_client)

        result = tracker.load_tip_presence()

        assert result == snapshot
        request = fake_websocket_client.sent_requests[0]
        assert request["method"] == "server.database.get_item"
        assert request["params"] == {
            "namespace": DB_NAMESPACE,
            "key": DB_KEY_TIP_PRESENCE,
        }

    def test_returns_empty_dict_on_first_run(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({})
        tracker = _tracker(fake_websocket_client)

        assert tracker.load_tip_presence() == {}

    def test_returns_empty_dict_when_stored_value_is_not_a_mapping(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        fake_websocket_client.queue_response({
            "result": {"value": ["not", "a", "dict"]}
        })
        tracker = _tracker(fake_websocket_client)

        assert tracker.load_tip_presence() == {}


class TestSaveTipPresence:
    def test_posts_the_snapshot_under_the_tip_presence_key(
        self, fake_websocket_client: FakeWebSocketClient
    ) -> None:
        snapshot = {"tipbox_a": {"consumed": ["A1", "A2"], "rows": 8, "cols": 12}}
        tracker = _tracker(fake_websocket_client)

        tracker.save_tip_presence(snapshot)

        assert len(fake_websocket_client.sent_requests) == 1
        request = fake_websocket_client.sent_requests[0]
        assert request["method"] == "server.database.post_item"
        assert request["params"] == {
            "namespace": DB_NAMESPACE,
            "key": DB_KEY_TIP_PRESENCE,
            "value": snapshot,
        }
