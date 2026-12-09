"""No immediate command may start a print while a protocol run is active.

Outside a batch a command uploads its own G-code and starts it as a print.
Klipper accepts that while a run is paused, and drops the paused file, so
tapd refuses first, before the command changes any state (issue #263). A run
must also end when Klipper can no longer continue it, or the refusal would
lock Home forever.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from fakes.fake_moonraker_state import FakeMoonrakerState
from fakes.fake_websocket_client import FakeWebSocketClient

from tricca_autopipette.commands.tap_cmd_parsers import HomeArgs
from tricca_autopipette.core.pipette_constants import DefaultPaths
from tricca_autopipette.daemon import service as service_module
from tricca_autopipette.daemon.service import (
    AutoPipetteService,
    RunAlreadyActiveError,
    RunStatus,
)


def _machine(service: AutoPipetteService) -> FakeMoonrakerState:
    return cast("FakeMoonrakerState", service.moonraker_state)


@pytest.fixture
def client(service: AutoPipetteService) -> FakeWebSocketClient:
    fake = FakeWebSocketClient()
    service.client = fake  # type: ignore[assignment]
    _machine(service).set_homed(True)
    return fake


def _running(service: AutoPipetteService, *, paused: bool = False) -> None:
    service._current = RunStatus(
        status="running",
        message="Running a.pipette",
        run_id="r1",
        filename="a.pipette",
        started=True,
        paused=paused,
    )
    service._handed_off = True


COMMANDS: dict[str, Callable[[AutoPipetteService], object]] = {
    "init": lambda s: s.init(),
    "home": lambda s: s.home(HomeArgs(motors="x")),
    "next_tip": lambda s: s.next_tip(),
}


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("name", COMMANDS)
def test_an_immediate_command_is_refused_during_a_run(
    service_with_plates: AutoPipetteService,
    client: FakeWebSocketClient,
    name: str,
    paused: bool,
) -> None:
    service = service_with_plates
    _running(service, paused=paused)
    tips = service._autopipette.location_manager.tipbox_manager.snapshot()

    with pytest.raises(RunAlreadyActiveError, match=r"a\.pipette"):
        COMMANDS[name](service)

    assert client.uploaded_files == []
    assert client.sent_requests == []
    assert not service._autopipette.get_gcode()
    assert service._autopipette.location_manager.tipbox_manager.snapshot() == tips


@pytest.mark.parametrize("status", ["idle", "done", "error"])
def test_commands_work_outside_a_run(
    service: AutoPipetteService, client: FakeWebSocketClient, status: str
) -> None:
    service._current = RunStatus(status=status)  # type: ignore[arg-type]

    service.init()

    assert [name for name, _ in client.uploaded_files] == ["home_all.gcode"]


def test_protocol_lines_are_not_refused(
    service: AutoPipetteService,
    client: FakeWebSocketClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
    (tmp_path / "a.pipette").write_text("home x\n")
    service._current = RunStatus(status="running", filename="a.pipette")

    service._run_protocol_sync("a.pipette")

    assert [name for name, _ in client.uploaded_files] == ["a.gcode"]


def test_validation_works_during_a_run(
    service: AutoPipetteService,
    client: FakeWebSocketClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
    (tmp_path / "a.pipette").write_text("home x\n")
    _running(service)

    result = service.validate_protocol("a.pipette")

    assert result.data is not None
    assert [f for f in result.data["findings"] if f["severity"] == "error"] == []
    assert client.uploaded_files == []


def test_every_command_that_emits_gcode_is_gated() -> None:
    # `_dispatch_protocol_line` emits only `break`'s pause, inside a batch.
    ungated_by_design = {"output_gcode", "_dispatch_protocol_line"}
    tree = ast.parse(inspect.getsource(service_module))
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AutoPipetteService"
    )
    ungated = {
        func.name
        for func in cls.body
        if isinstance(func, ast.FunctionDef)
        and any(
            isinstance(call, ast.Attribute) and call.attr == "output_gcode"
            for call in ast.walk(func)
        )
        and not any(
            "refuse_print_during_run" in ast.unparse(d)
            or "refuse_while_running" in ast.unparse(d)
            for d in func.decorator_list
        )
    }
    assert ungated <= ungated_by_design


# ── a run ends when Klipper can't continue it ───────────────────────────────


@pytest.mark.parametrize("state", ["shutdown", "disconnected", "error", "startup"])
def test_a_run_ends_when_klipper_goes_down(
    service: AutoPipetteService, state: str
) -> None:
    _running(service, paused=True)

    service._apply_klippy_state_change(state)

    assert service.get_status().status == "error"
    assert state in service.get_status().message
    assert service.get_status().config_locked is False


def test_klipper_ready_leaves_a_run_alone(service: AutoPipetteService) -> None:
    _running(service)

    service._apply_klippy_state_change("ready")

    assert service.get_status().status == "running"


def test_klipper_down_leaves_a_run_still_compiling_to_its_own_upload(
    service: AutoPipetteService,
) -> None:
    _running(service)
    service._handed_off = False

    service._apply_klippy_state_change("shutdown")

    assert service.get_status().status == "running"


def test_a_started_run_ends_when_the_print_is_gone(service: AutoPipetteService) -> None:
    # A Klipper restart tapd didn't see: the new snapshot says standby.
    _running(service)

    asyncio.run(service._apply_print_state_change("standby"))

    assert service.get_status().status == "error"


def test_standby_before_the_print_starts_is_ignored(
    service: AutoPipetteService,
) -> None:
    # Klipper resets print_stats to standby as it loads a new file.
    service._current = RunStatus(status="running", filename="a.pipette")

    asyncio.run(service._apply_print_state_change("standby"))

    assert service.get_status().status == "running"


@pytest.mark.parametrize("text", ["# only a comment\n", "vol_to_mm 10\n"])
def test_a_run_with_nothing_to_print_ends(
    service: AutoPipetteService,
    client: FakeWebSocketClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    monkeypatch.setattr(DefaultPaths, "DIR_PROTOCOL", tmp_path)
    (tmp_path / "a.pipette").write_text(text)
    service._current = RunStatus(status="running", run_id="r1", filename="a.pipette")

    asyncio.run(service._run_protocol("a.pipette", "r1"))

    assert client.uploaded_files == []
    assert service.get_status().status == "done"
