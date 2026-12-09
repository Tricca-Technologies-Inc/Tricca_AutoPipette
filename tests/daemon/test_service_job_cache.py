"""Immediate jobs are cached on Moonraker by content (issue #353).

Each upload costs Moonraker's ~1.1 s metadata scan on a CB1. An immediate
job's file is named from a hash of its G-code (``tap_cache/<hash>.gcode``),
so a repeated press finds the file already there and only starts it. On
connect, the kiosk's common buttons are built through the same service code
and uploaded in the background, so even the first press is fast.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.commands.tap_cmd_parsers import (
    HomeArgs,
    MoveArgs,
    MoveRelArgs,
    PlateMoveArgs,
    TriggerArgs,
)
from tricca_autopipette.daemon.moonraker_state import (
    AxisConfig,
    Output,
    PlateAxis,
)
from tricca_autopipette.daemon.service import KIOSK_JOG_STEPS_MM, AutoPipetteService

AXES = AxisConfig(
    plates=(PlateAxis("plate1", "U", 0.0, 350.0, (0.0, 350.0)),),
    z_safe=5.0,
    park_tol=0.5,
    outputs=(Output("nitrogen", "output_pin"),),
)
INDEX_HTML = (
    Path(__file__).parents[2] / "src" / "autopipette_kiosk" / "static" / "index.html"
)


@pytest.fixture
def svc(service: AutoPipetteService) -> Iterator[AutoPipetteService]:
    service.client = FakeWebSocketClient()  # type: ignore[assignment]
    state = cast("FakeMoonrakerState", service.moonraker_state)
    state.axis_config = AXES  # type: ignore[misc]
    state.set_homed(True)
    state.homed_plates = {"plate1"}
    state.positions = {"U": 10.0, "Z": 0.0}
    service._homing_invalidated = False
    service._loop = asyncio.new_event_loop()
    yield service
    service._loop.close()


def _client(svc: AutoPipetteService) -> FakeWebSocketClient:
    return cast("FakeWebSocketClient", svc.client)


def _started(svc: AutoPipetteService) -> list[str]:
    return [
        r["params"]["filename"]
        for r in _client(svc).sent_requests
        if r["method"] == "printer.print.start"
    ]


def _rel(
    x: float = 0.0, y: float = 0.0, z: float = 0.0, *, jog: bool = True
) -> MoveRelArgs:
    return MoveRelArgs(x=x, y=y, z=z, jog=jog)


def _jog(svc: AutoPipetteService, x: float = 0.0) -> None:
    assert svc.move_rel(_rel(x=x)).ok


def test_the_file_is_named_from_a_hash_of_its_content(
    svc: AutoPipetteService,
) -> None:
    _jog(svc, x=1.0)

    (name,) = _started(svc)
    assert re.fullmatch(r"tap_cache/[0-9a-f]{16}\.gcode", name)
    content = _client(svc).server_files[name]
    assert name == f"tap_cache/{sha256(content.encode()).hexdigest()[:16]}.gcode"
    assert "X1.0" in content


def test_the_same_press_twice_is_one_file_and_one_upload(
    svc: AutoPipetteService,
) -> None:
    _jog(svc, x=1.0)
    _jog(svc, x=1.0)

    first, second = _started(svc)
    assert first == second
    assert len(_client(svc).uploaded_files) == 1


@pytest.mark.parametrize(
    "other",
    [
        _rel(x=10.0),  # step size
        _rel(x=-1.0),  # direction
        _rel(y=1.0),  # axis
        _rel(x=1.0, jog=False),  # protocol speed, not jog speed
    ],
)
def test_a_different_button_is_a_different_file(
    svc: AutoPipetteService, other: MoveRelArgs
) -> None:
    _jog(svc, x=1.0)
    assert svc.move_rel(other).ok

    first, second = _started(svc)
    assert first != second
    assert len(_client(svc).uploaded_files) == 2


def test_a_file_deleted_from_moonraker_is_uploaded_again(
    svc: AutoPipetteService,
) -> None:
    _jog(svc, x=1.0)
    _client(svc).server_files.clear()

    _jog(svc, x=1.0)

    assert len(_client(svc).uploaded_files) == 2


def test_no_local_temp_file_is_left(svc: AutoPipetteService) -> None:
    _jog(svc, x=1.0)
    _jog(svc, x=1.0)

    temp = svc.gcode_manager.gcode_path / "temp"
    assert not temp.exists() or list(temp.iterdir()) == []


def test_no_client_still_just_logs(service: AutoPipetteService) -> None:
    cast("FakeMoonrakerState", service.moonraker_state).set_homed(True)

    assert service.move_rel(_rel(x=1.0)).ok


# ---- settling a job whose file was run before (#187) ----------------------


def _history(
    svc: AutoPipetteService, action: str, filename: str, status: str, job_id: str
) -> None:
    svc._handle_history_changed([
        {
            "action": action,
            "job": {"filename": filename, "status": status, "job_id": job_id},
        }
    ])
    assert svc._loop is not None
    svc._loop.run_until_complete(asyncio.sleep(0.01))


def test_a_late_entry_for_an_earlier_run_of_the_file_does_not_settle(
    svc: AutoPipetteService,
) -> None:
    svc._homing_invalidated = True
    svc.home(HomeArgs("all"))
    (name,) = set(_started(svc))
    _history(svc, "added", name, "in_progress", "00000A")

    # The second press starts before the first one's finished entry lands.
    svc.home(HomeArgs("all"))
    _history(svc, "finished", name, "completed", "00000A")

    assert svc._pending_job is not None
    assert svc._homing_invalidated is True

    _history(svc, "added", name, "in_progress", "00000B")
    _history(svc, "finished", name, "completed", "00000B")

    assert svc._pending_job is None
    assert svc._homing_invalidated is False


def test_reconnect_ignores_a_newest_entry_older_than_the_job(
    svc: AutoPipetteService,
) -> None:
    svc._homing_invalidated = True
    _history(svc, "finished", "tap_cache/x.gcode", "completed", "000010")
    svc.home(HomeArgs("all"))
    (name,) = _started(svc)
    client = _client(svc)
    client.queue_response({
        "result": {
            "jobs": [{"filename": name, "status": "completed", "job_id": "000010"}]
        }
    })

    svc._settle_job_from_history()
    assert svc._loop is not None
    svc._loop.run_until_complete(asyncio.sleep(0.01))

    assert svc._pending_job is not None
    assert svc._homing_invalidated is True


def test_connect_reads_the_newest_job_id_even_with_nothing_pending(
    svc: AutoPipetteService,
) -> None:
    _client(svc).queue_response({
        "result": {
            "jobs": [{"filename": "a.gcode", "status": "completed", "job_id": "0000FF"}]
        }
    })

    svc._settle_job_from_history()

    assert svc._history_job_id == 0xFF


# ---- pruning ---------------------------------------------------------------


def _set_cache_limit(svc: AutoPipetteService, limit: int) -> None:
    svc._autopipette.system_config.immediate_job_cache_files = limit


def test_the_oldest_cached_files_beyond_the_limit_are_deleted(
    svc: AutoPipetteService,
) -> None:
    _set_cache_limit(svc, 2)

    names: list[str] = []
    for x in (11.0, 12.0, 13.0, 14.0):
        svc.move(MoveArgs(x, None, None))
        names.append(_started(svc)[-1])

    assert sorted(_client(svc).server_files) == sorted(names[-2:])


def test_pruning_spares_seeded_files(svc: AutoPipetteService) -> None:
    _set_cache_limit(svc, 1)
    seeds = svc._seed_gcode()
    svc._upload_missing(seeds)

    svc.move(MoveArgs(11.0, None, None))
    svc.move(MoveArgs(12.0, None, None))

    kept = set(_client(svc).server_files)
    assert set(seeds) <= kept
    assert _started(svc)[-1] in kept
    assert len(kept) == len(seeds) + 1


def test_pruning_spares_the_pending_job(svc: AutoPipetteService) -> None:
    _set_cache_limit(svc, 1)
    svc.move(MoveArgs(11.0, None, None))
    pending = _started(svc)[-1]

    # Newer files, e.g. uploaded by another tapd.
    _client(svc).server_files["tap_cache/a.gcode"] = ""
    _client(svc).server_files["tap_cache/b.gcode"] = ""
    svc._prune_job_cache()

    assert set(_client(svc).server_files) == {pending, "tap_cache/b.gcode"}


# ---- seeding ---------------------------------------------------------------


def test_the_seed_steps_are_the_kiosk_step_selector(
    svc: AutoPipetteService,
) -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    steps = re.findall(r'class="[^"]*step-btn[^"]*" data-step="([^"]+)"', html)

    assert steps
    assert tuple(float(s) for s in steps) == KIOSK_JOG_STEPS_MM


def _press_then_count_uploads(svc: AutoPipetteService, press: Any) -> int:
    svc._upload_missing(svc._seed_gcode())
    before = len(_client(svc).uploaded_files)
    press()
    return len(_client(svc).uploaded_files) - before


@pytest.mark.parametrize("step", KIOSK_JOG_STEPS_MM)
@pytest.mark.parametrize("axis", ["x", "y", "z"])
@pytest.mark.parametrize("sign", [1, -1])
def test_every_seeded_d_pad_jog_needs_no_upload(
    svc: AutoPipetteService, step: float, axis: str, sign: int
) -> None:
    args = _rel(*(sign * step if a == axis else 0.0 for a in "xyz"))

    assert _press_then_count_uploads(svc, lambda: svc.move_rel(args)) == 0


PRESSES: list[Callable[[AutoPipetteService], object]] = [
    lambda s: s.init(),
    lambda s: s.home(HomeArgs("all")),
    lambda s: s.plates_out(),
    lambda s: s.trigger(TriggerArgs("nitrogen", "on")),
    lambda s: s.trigger(TriggerArgs("nitrogen", "off")),
    # The kiosk's plate jog sends the step as a string, e.g. "-10".
    lambda s: s.plate_move(PlateMoveArgs("plate1", "-10", None, rel=True)),
    lambda s: s.plate_move(PlateMoveArgs("plate1", "0.1", None, rel=True)),
]


@pytest.mark.parametrize("press", PRESSES)
def test_every_seeded_button_needs_no_upload(
    svc: AutoPipetteService, press: Any
) -> None:
    assert _press_then_count_uploads(svc, lambda: press(svc)) == 0


def test_seeding_moves_nothing_and_changes_no_state(
    svc: AutoPipetteService,
) -> None:
    svc._homing_invalidated = True
    drawers = dict(svc._autopipette.location_manager.drawer_positions)

    svc._upload_missing(svc._seed_gcode())

    assert _started(svc) == []
    assert svc._pending_job is None
    assert svc._homing_invalidated is True
    assert svc._autopipette.location_manager.drawer_positions == drawers
    assert svc._autopipette.gcode_buffers.peek_commands() == []


def test_seeding_uploads_only_what_is_missing(svc: AutoPipetteService) -> None:
    svc._upload_missing(svc._seed_gcode())
    count = len(_client(svc).uploaded_files)
    assert count > 0

    svc._upload_missing(svc._seed_gcode())

    assert len(_client(svc).uploaded_files) == count


def test_a_failed_seed_upload_is_logged_and_skipped(
    svc: AutoPipetteService, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(svc)
    calls = 0

    def flaky(file_name: str, file_path: str | Path) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("boom")
        return FakeWebSocketClient.upload_gcode_file(client, file_name, file_path)

    client.upload_gcode_file = flaky  # type: ignore[method-assign]
    seeds = svc._seed_gcode()

    svc._upload_missing(seeds)

    assert "boom" in caplog.text
    assert len(client.server_files) == len(seeds) - 1


def test_seeding_on_connect_runs_under_the_dispatch_lock(
    svc: AutoPipetteService,
) -> None:
    async def scenario() -> None:
        svc._loop = asyncio.get_running_loop()
        svc._connected_event.set()  # connect() is done
        await asyncio.to_thread(svc._seed_on_connect)

    loop = svc._loop
    asyncio.run(scenario())
    svc._loop = loop

    assert _client(svc).server_files
    assert _started(svc) == []


def test_seeding_waits_for_a_running_loop(svc: AutoPipetteService) -> None:
    # tapd --no-connect / a sync caller: nothing to marshal onto.
    svc._seed_on_connect()

    assert _client(svc).uploaded_files == []
