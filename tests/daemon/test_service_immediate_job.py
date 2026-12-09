"""How an immediate job (a command run outside a protocol) ended (issue #187).

``home``/``move``/... upload their G-code and start it as a print, then
return at once. While the job is pending tapd polls Klipper's
``print_stats`` (issue #356): the outcome rides
``run.status``/``notify_run_status`` as ``last_job``, and only a completed
full home clears ``_homing_invalidated`` and models the plates in.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from itertools import islice
from typing import Any, cast

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.commands.tap_cmd_parsers import (
    HomeArgs,
    MoveArgs,
    PlateMoveArgs,
)
from tricca_autopipette.daemon.moonraker_state import AxisConfig, PlateAxis
from tricca_autopipette.daemon.service import AutoPipetteService, job_poll_delays

AXES = AxisConfig(
    plates=(PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),),
    z_safe=5.0,
    park_tol=0.5,
)


@pytest.fixture
def svc(service: AutoPipetteService) -> Iterator[AutoPipetteService]:
    service.client = FakeWebSocketClient()  # type: ignore[assignment]
    assert isinstance(service.moonraker_state, FakeMoonrakerState)
    service.moonraker_state.axis_config = AXES  # type: ignore[misc]
    service._homing_invalidated = True
    config = service._autopipette.system_config
    config.job_poll_first_ms = config.job_poll_max_ms = 1
    service._loop = asyncio.new_event_loop()
    yield service
    service._pending_job = None  # ends any poll
    service._loop.run_until_complete(asyncio.sleep(0.01))
    service._loop.close()


@pytest.fixture
def pushes(svc: AutoPipetteService) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    svc.set_broadcast_callback(
        lambda method, params: (
            seen.append(params) if method == "notify_run_status" else None
        )
    )
    return seen


def _run_loop(svc: AutoPipetteService) -> None:
    """Let the poll run a few times."""
    assert svc._loop is not None
    svc._loop.run_until_complete(asyncio.sleep(0.05))


def _klipper_says(
    svc: AutoPipetteService, filename: str, state: str, message: str = ""
) -> None:
    """Answer the next ``print_stats`` poll, then let the poll see it."""
    cast("FakeWebSocketClient", svc.client).queue_response({
        "result": {
            "status": {
                "print_stats": {
                    "state": state,
                    "filename": filename,
                    "message": message,
                }
            }
        }
    })
    _run_loop(svc)


def _polls(svc: AutoPipetteService) -> int:
    return sum(
        r["method"] == "printer.objects.query"
        for r in cast("FakeWebSocketClient", svc.client).sent_requests
    )


def _finished(
    svc: AutoPipetteService, filename: str, status: str, message: str = ""
) -> None:
    """Klipper's print_stats reports the job ended (``completed`` -> complete)."""
    _klipper_says(
        svc, filename, "complete" if status == "completed" else status, message
    )


def _drawers(svc: AutoPipetteService) -> dict[str, float]:
    return dict(svc._autopipette.location_manager.drawer_positions)


def _uploaded(svc: AutoPipetteService) -> str:
    """The pending job's file (content-named, issue #353).

    Returns:
        Its name.
    """
    assert svc._pending_job is not None
    return svc._pending_job.filename


@pytest.mark.parametrize("home", ["all", None])
def test_a_full_home_says_started_not_homed(
    svc: AutoPipetteService, home: str | None
) -> None:
    result = svc.init() if home is None else svc.home(HomeArgs(home))

    assert "started" in result.message.lower()
    assert "homed" not in result.message.lower()
    assert svc._homing_invalidated is True
    assert _drawers(svc) == {}


def test_a_job_done_before_the_first_poll_still_settles(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    # Shorter than Moonraker's status batch: the subscription never shows
    # it printing, and no history entry is needed (issue #356).
    svc.home(HomeArgs("all"))
    filename = _uploaded(svc)

    _klipper_says(svc, filename, "complete")

    assert svc._pending_job is None
    assert svc._homing_invalidated is False
    assert pushes[-1]["last_job"]["state"] == "completed"


def test_a_job_still_printing_stays_pending(svc: AutoPipetteService) -> None:
    svc.home(HomeArgs("all"))

    _klipper_says(svc, _uploaded(svc), "printing")

    assert svc._pending_job is not None
    assert svc._homing_invalidated is True


def test_polling_stops_once_settled(svc: AutoPipetteService) -> None:
    svc.home(HomeArgs("all"))
    _finished(svc, _uploaded(svc), "completed")
    polls = _polls(svc)

    _run_loop(svc)

    assert _polls(svc) == polls


def test_the_poll_backs_off_to_its_cap() -> None:
    assert list(islice(job_poll_delays(100, 1000), 7)) == [
        0.1,
        0.2,
        0.4,
        0.8,
        1.0,
        1.0,
        1.0,
    ]


def test_the_gcode_error_falls_back_when_print_stats_has_no_message(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    # Mainsail's CANCEL_PRINT resets print_stats before a failed G28's
    # error lands there.
    svc.home(HomeArgs("all"))
    state = cast("FakeMoonrakerState", svc.moonraker_state)
    state.gcode_error = "Endstop z3 still triggered after retract"

    _finished(svc, _uploaded(svc), "cancelled")

    assert pushes[-1]["last_job"]["message"] == (
        "Endstop z3 still triggered after retract"
    )


def test_a_new_job_clears_the_last_gcode_error(svc: AutoPipetteService) -> None:
    state = cast("FakeMoonrakerState", svc.moonraker_state)
    state.gcode_error = "from an earlier job"

    svc.home(HomeArgs("all"))

    assert state.gcode_error == ""


@pytest.mark.parametrize("klippy", ["shutdown", "disconnected"])
def test_klippy_leaving_ready_settles_the_job_as_failed(
    svc: AutoPipetteService, pushes: list[dict[str, Any]], klippy: str
) -> None:
    svc.connect()
    svc.home(HomeArgs("all"))
    filename = _uploaded(svc)

    cast("FakeMoonrakerState", svc.moonraker_state).set_klippy_state(
        klippy, "MCU 'mcu' shutdown"
    )
    _run_loop(svc)

    assert svc._pending_job is None
    assert svc._homing_invalidated is True
    assert pushes[-1]["last_job"] == {
        "filename": filename,
        "state": f"klippy_{klippy}",
        "message": "MCU 'mcu' shutdown",
    }


@pytest.mark.parametrize("home", ["all", None])
def test_a_completed_full_home_clears_the_flag_and_models_plates_out(
    svc: AutoPipetteService, pushes: list[dict[str, Any]], home: str | None
) -> None:
    svc.init() if home is None else svc.home(HomeArgs(home))
    filename = _uploaded(svc)

    _finished(svc, filename, "completed")

    assert svc._homing_invalidated is False
    assert _drawers(svc) == {"plate1": 0.0}
    assert pushes[-1]["last_job"] == {
        "filename": filename,
        "state": "completed",
        "message": "",
    }


@pytest.mark.parametrize("ending", ["cancelled", "error"])
def test_a_failed_full_home_leaves_the_flag_and_reports_klipper(
    svc: AutoPipetteService, pushes: list[dict[str, Any]], ending: str
) -> None:
    svc.home(HomeArgs("all"))
    filename = _uploaded(svc)

    _finished(svc, filename, ending, "Endstop z3 still triggered after retract")

    assert svc._homing_invalidated is True
    assert _drawers(svc) == {}
    expected = {
        "filename": filename,
        "state": ending,
        "message": "Endstop z3 still triggered after retract",
    }
    assert pushes[-1]["last_job"] == expected
    assert svc.status_dict()["last_job"] == expected


def test_a_completed_plate_home_models_only_those_plates_out(
    svc: AutoPipetteService,
) -> None:
    result = svc.home(HomeArgs("plate1"))
    assert "started" in result.message.lower()
    assert _drawers(svc) == {}

    _finished(svc, _uploaded(svc), "completed")

    assert _drawers(svc) == {"plate1": 0.0}
    assert svc._homing_invalidated is True


def test_a_failed_move_is_reported_too(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    assert isinstance(svc.moonraker_state, FakeMoonrakerState)
    svc.moonraker_state.set_homed(True)
    svc._homing_invalidated = False
    svc.move(MoveArgs(x=10.0, y=10.0, z=0.0))
    filename = _uploaded(svc)

    _finished(svc, filename, "error", "Move out of range")

    assert pushes[-1]["last_job"] == {
        "filename": filename,
        "state": "error",
        "message": "Move out of range",
    }


def test_back_to_back_jobs_both_settle(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    # Too short for a print_stats subscription push; the poll sees each.
    svc.home(HomeArgs("x"))
    home_x = _uploaded(svc)
    _finished(svc, home_x, "completed")
    first = pushes[-1]["last_job"]

    svc.home(HomeArgs("all"))
    home_all = _uploaded(svc)
    _finished(svc, home_all, "completed")

    assert first == {"filename": home_x, "state": "completed", "message": ""}
    assert pushes[-1]["last_job"]["filename"] == home_all
    assert svc._homing_invalidated is False


def test_a_finished_job_with_another_filename_does_not_settle(
    svc: AutoPipetteService,
) -> None:
    svc.home(HomeArgs("all"))

    _finished(svc, "someone_elses.gcode", "completed")

    assert svc._homing_invalidated is True
    assert svc.status_dict()["last_job"] is None

    _finished(svc, _uploaded(svc), "completed")  # still pending

    assert svc._homing_invalidated is False


def test_the_print_stats_subscription_does_not_settle_a_job(
    svc: AutoPipetteService,
) -> None:
    svc.home(HomeArgs("all"))

    asyncio.run(svc._apply_print_state_change("printing"))
    asyncio.run(svc._apply_print_state_change("complete"))

    assert svc._homing_invalidated is True
    assert svc.status_dict()["last_job"] is None


def test_replacing_a_still_pending_job_warns(
    svc: AutoPipetteService, caplog: pytest.LogCaptureFixture
) -> None:
    svc.home(HomeArgs("all"))
    home_all = _uploaded(svc)

    with caplog.at_level(logging.WARNING):
        svc.home(HomeArgs("x"))

    assert home_all in caplog.text
    assert "still pending" in caplog.text


def test_no_job_before_any_is_run(svc: AutoPipetteService) -> None:
    assert svc.status_dict()["last_job"] is None


def test_the_next_job_clears_the_last_outcome(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    # So a repeat of the same failure (same file, same message) still shows.
    svc.home(HomeArgs("all"))
    _finished(svc, _uploaded(svc), "cancelled", "Endstop z3 still triggered")

    svc.home(HomeArgs("all"))

    assert pushes[-1]["last_job"] is None
    assert svc.status_dict()["last_job"] is None


def test_a_protocol_run_home_still_applies_at_once(svc: AutoPipetteService) -> None:
    # Batch mode only buffers: the run's own compile-time model moves on.
    svc.gcode_manager.start_batch()
    svc.home(HomeArgs("all"))
    svc.gcode_manager.end_batch()

    assert svc._homing_invalidated is False
    assert _drawers(svc) == {"plate1": 0.0}


@pytest.fixture
def plates_ready(svc: AutoPipetteService) -> AutoPipetteService:
    # Gantry and plate1 homed, plate1 live at 10 mm (issue #241).
    state = cast("FakeMoonrakerState", svc.moonraker_state)
    state.set_homed(True)
    state.homed_plates = {"plate1"}
    state.positions = {"U": 10.0}
    svc._homing_invalidated = False
    return svc


PLATE_COMMANDS: dict[
    str, tuple[Callable[[AutoPipetteService], object], dict[str, float]]
] = {
    "plate_move": (
        lambda s: s.plate_move(PlateMoveArgs("plate1", "42", None)),
        {"plate1": 42.0},
    ),
    "plate_move --rel": (
        lambda s: s.plate_move(PlateMoveArgs("plate1", "5", None, rel=True)),
        {"plate1": 15.0},
    ),
    "plates_out": (lambda s: s.plates_out(), {"plate1": 0.0}),
}


@pytest.mark.parametrize("command", PLATE_COMMANDS)
def test_a_plate_move_models_the_drawer_only_once_completed(
    plates_ready: AutoPipetteService, command: str
) -> None:
    svc = plates_ready
    call, expected = PLATE_COMMANDS[command]
    call(svc)
    assert _drawers(svc) == {}

    _finished(svc, "someone_elses.gcode", "completed")
    assert _drawers(svc) == {}

    _finished(svc, _uploaded(svc), "completed")
    assert _drawers(svc) == expected


@pytest.mark.parametrize("ending", ["cancelled", "error"])
@pytest.mark.parametrize("command", PLATE_COMMANDS)
def test_a_failed_plate_move_leaves_the_drawer_model(
    plates_ready: AutoPipetteService,
    pushes: list[dict[str, Any]],
    command: str,
    ending: str,
) -> None:
    svc = plates_ready
    PLATE_COMMANDS[command][0](svc)
    filename = _uploaded(svc)

    _finished(svc, filename, ending, "Plate move refused")

    assert _drawers(svc) == {}
    assert pushes[-1]["last_job"] == {
        "filename": filename,
        "state": ending,
        "message": "Plate move refused",
    }


@pytest.mark.parametrize("command", PLATE_COMMANDS)
def test_a_protocol_run_plate_move_models_the_drawer_at_once(
    plates_ready: AutoPipetteService, command: str
) -> None:
    svc = plates_ready
    call, expected = PLATE_COMMANDS[command]
    if command == "plate_move --rel":
        # In a batch, --rel offsets the drawer model, not live position.
        svc._autopipette.location_manager.set_drawer_position("plate1", 10.0)
    svc.gcode_manager.start_batch()
    call(svc)
    svc.gcode_manager.end_batch()

    assert _drawers(svc) == expected


def test_a_job_that_finished_while_disconnected_settles_on_reconnect(
    svc: AutoPipetteService, pushes: list[dict[str, Any]]
) -> None:
    # A failed poll (no connection) is retried; print_stats still says how
    # the job ended once Moonraker is back (issue #269).
    svc.home(HomeArgs("all"))
    client = cast("FakeWebSocketClient", svc.client)
    client.queue_response({"error": {"code": 503, "message": "not connected"}})
    _run_loop(svc)
    assert svc._pending_job is not None

    _finished(svc, _uploaded(svc), "completed")

    assert svc._homing_invalidated is False
    assert pushes[-1]["last_job"]["state"] == "completed"
