"""AutoPipette Kiosk — FastAPI backend.

Serves the protocol list from the protocols/ directory and dispatches runs
by talking to the `tapd` control daemon's control-plane WebSocket (see
`tricca_autopipette.daemon`) instead of spawning a fresh CLI subprocess per
run. One `WebSocketClient` connection is held for the app's lifetime;
`notify_run_status` pushes from the daemon (driven by real Moonraker
`print_stats` transitions) are re-broadcast to connected browser clients.

Run with:
    uvicorn autopipette_kiosk.main:app --host 127.0.0.1 --port 8000

This app has no authentication of any kind, so bind loopback only: the
touchscreen runs a browser on the same host. Binding another interface
publishes unauthenticated control of a gantry and syringe to the network.
See systemd/README.md before exposing it.
"""

import asyncio
import ipaddress
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Scope

from tricca_autopipette.commands.tap_cmd_parsers import (
    CalibrateStartArgs,
    MoveArgs,
    MoveLocArgs,
    MoveRelArgs,
    PlateMoveArgs,
    PlateShakeArgs,
    PlungerJogArgs,
    ResetTipsArgs,
    SetTipsArgs,
    TipsArgs,
    TriggerArgs,
)
from tricca_autopipette.daemon.control_requests import ControlRequests
from tricca_autopipette.daemon.moonraker_state import (
    GCODE_MOVE_OBJECT,
    PIPETTE_STATE_OBJECT,
    PLATE_STATE_OBJECT,
    live_axis_position,
    live_output_values,
    live_plate_homed,
    live_plunger_homed,
    merge_live_axes,
    merge_live_outputs,
)
from tricca_autopipette.moonraker.websocket_client import (
    JsonRpcError,
    WebSocketClient,
    as_dict,
)

logger = logging.getLogger(__name__)

# ── paths ──────────────────────────────────────────────────────────────────────
# No protocol or config paths here: the kiosk asks tapd for everything it
# lists, so there is no second path resolution to drift from the daemon's.
STATIC_DIR = Path(__file__).parent / "static"

TAPD_CONTROL_URI = os.environ.get("TAPD_CONTROL_URI", "ws://127.0.0.1:8765/control")
TAPD_CONNECT_TIMEOUT_SECONDS = 10


# ── models ─────────────────────────────────────────────────────────────────────
class Protocol(BaseModel):
    """A protocol file available to run, as listed under `protocols/`."""

    name: str  # display name, e.g. "A1"
    filename: str  # path under protocols/, e.g. "examples/A1.pipette"


class RunRequest(BaseModel):
    """Request body for `POST /run`."""

    filename: str  # e.g. "A1.pipette"


class ValidateRequest(BaseModel):
    """Request body for `POST /validate`."""

    filename: str  # e.g. "A1.pipette"


class RunStatus(BaseModel):
    """Current (or most recent) protocol run status."""

    status: Literal["idle", "running", "done", "error"]
    message: str = ""
    # The protocol's path under protocols/, as `protocols.list` gives it, for
    # the run in progress or the last one; None before any run (issue #275).
    filename: str | None = None
    # Klipper has the print paused, at a `break` or an empty tipbox.
    paused: bool = False
    # How far through its G-code the print is, 0 to 1; None before it starts.
    progress: float | None = None
    # Klipper has reported the print started; before that only Cancel applies.
    started: bool = False
    # How the last immediate job (e.g. Home) ended, `{filename, state,
    # message}`, or None while one is pending or none has run (issue #187).
    last_job: dict[str, str] | None = None
    # Klippy's own state (`ready`, `shutdown`, `disconnected`...; `unknown`
    # until Moonraker reports it, None until tapd does; anything but `ready`
    # reads unhomed, issues #258/#303) and its message.
    klippy_state: str | None = None
    klippy_message: str = ""
    # The tapd safeties turned off (issue #309); the header warns while any is.
    safeties_off: list[str] = []
    # Those that can't be toggled: Klipper's descent_check without its variable.
    safeties_unavailable: list[str] = []


class CommandRequest(BaseModel):
    """Request body for `POST /command`: one typed command line."""

    command: str = Field(min_length=1, max_length=1024)


class TipsResetRequest(BaseModel):
    """Request body for `POST /tips/reset`."""

    name: str  # tipbox location name


class TipsSetRequest(BaseModel):
    """Request body for `POST /tips/set`.

    `ranges`/`available` mirror `SetTipsArgs` (see `tap_cmd_parsers.py`):
    `config.set_tips` *replaces* the named box's entire state, so the
    frontend always sends the box's complete new consumed (or available)
    set, never a single toggled cell.
    """

    name: str  # tipbox location name
    ranges: list[str]  # well IDs/ranges, e.g. ["A1", "B3:B6"]
    available: bool = False


class CommandResultResponse(BaseModel):
    """Response envelope for routes that just forward a `CommandResult`.

    Mirrors `CommandResult` (`ok`/`message`/`data`) rather than translating
    to an HTTP error status: unlike `/run`/`/home`, the RPCs behind these
    routes (`config.tips`/`config.reset_tips`/`config.set_tips`/
    `config.list_locations`) report failure (e.g. "no such tipbox") as
    `CommandResult(ok=False, ...)`, not as a raised exception, so there's no
    exception to translate. Shared by the `/tips*` routes and `/locations`
    (issue #87, also consumed by the Move page's location dropdown, issue
    #86).
    """

    ok: bool
    message: str = ""
    data: dict[str, Any] | None = None


class SettingSetRequest(BaseModel):
    """Request body for `POST /settings/set` (mirrors `config.set_value`)."""

    category: str
    filename: str
    key_path: str
    value: Any


class FilenameRequest(BaseModel):
    """Request body naming one config file, e.g. ``p100_vertical.json``."""

    filename: str


class SafetyRequest(BaseModel):
    """Request body for `POST /settings/safety` (issue #309)."""

    name: str
    enabled: bool


class BranchRequest(BaseModel):
    """Request body for `POST /build/switch`: a branch of this repo."""

    branch: str


class LiquidNameRequest(BaseModel):
    """Request body for `POST /settings/unload_liquid`."""

    name: str


class CalibrateStartRequest(BaseModel):
    """Request body for `POST /calibrate/start` (mirrors `CalibrateStartArgs`)."""

    source: str
    dest: str
    volumes_ul: list[float] | None = None


class CalibrateRecordRequest(BaseModel):
    """Request body for `POST /calibrate/record`."""

    mass_g: float


class MoveRequest(BaseModel):
    """Request body for `POST /move` (absolute XYZ, mirrors `MoveArgs`).

    An omitted axis stays where it is (issue #268).
    """

    x: float | None = None
    y: float | None = None
    z: float | None = None
    jog: bool = False


class MoveLocRequest(BaseModel):
    """Request body for `POST /move_loc` (mirrors `MoveLocArgs`)."""

    name_loc: str
    row: int | None = None
    col: int | None = None
    well: str | None = None
    jog: bool = False


class MoveRelRequest(BaseModel):
    """Request body for `POST /move_rel` (mirrors `MoveRelArgs`)."""

    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    jog: bool = False


class PlateMoveRequest(BaseModel):
    """Request body for `POST /plate_move` (mirrors `PlateMoveArgs`)."""

    plate: str
    target: str
    speed: float | None = None
    rel: bool = False


class PlateShakeRequest(BaseModel):
    """Request body for `POST /plate_shake` (mirrors `PlateShakeArgs`)."""

    plate: str
    freq: float
    radius: float
    seconds: float | None = None
    minutes: float | None = None


class PlungerJogRequest(BaseModel):
    """Request body for `POST /plunger_jog` (mirrors `PlungerJogArgs`)."""

    volume_ul: float


class TriggerRequest(BaseModel):
    """Request body for `POST /trigger` (mirrors `TriggerArgs`, issue #348)."""

    name: str
    state: str


class MoveResult(BaseModel):
    """Response body for `POST /move`, `/move_loc`, `/move_rel`.

    A move that fails outright (not homed, unknown location, ...) is a
    raised daemon exception translated to an HTTP error status (see
    `_translate_daemon_error`), not a field on this model -- so a 200 here
    always means the daemon accepted and ran the move (or, for
    `move_rel`'s all-zero-offset case, a soft no-op it reported instead of
    raising; `message` says which).
    """

    message: str


# ── daemon control-plane connection ────────────────────────────────────────────
_control_client: WebSocketClient | None = None
_control_requests = ControlRequests()
_main_loop: asyncio.AbstractEventLoop | None = None

# ── in-memory run state, mirrored from the daemon's notify_run_status pushes ──
_current_run: RunStatus = RunStatus(status="idle")
# Whether config writes are run-locked (issue #33), mirrored from each
# notify_run_status push, so the Settings page can disable its fields.
_config_locked: bool = False
# Mirrored from notify_run_status: tapd refuses moves after a config change
# until a full home, even though Klipper still reports the axes homed.
_homing_invalidated: bool = False
# Live toolhead state (Move page, issue #86), mirrored from notify_raw_event
# pushes carrying a raw Moonraker "notify_status_update" for the "toolhead"
# object -- see `_on_raw_event_notification`. Klipper only sends the fields
# that actually changed in each push, so these are updated field-by-field,
# never wholesale replaced, and start unset until the first real push
# arrives (there's no synchronous initial value here, unlike the daemon's
# own `MoonrakerStateTracker.start()`).
_current_toolhead: dict[str, Any] = {"position": None, "homed_axes": None}
# Live plate state (Move page plate jog, issue #215): the relayed pushes'
# gcode_move / _PLATE_STATE / stepper_enable fields, merged the same way the
# daemon's own MoonrakerStateTracker merges them.
_live_axes: dict[str, dict[str, Any]] = {}
_ws_clients: set[WebSocket] = set()


def _announce_to_tapd(client: WebSocketClient) -> None:
    """Identify this connection to tapd, subscribe, and read its run status.

    Both belong to one connection, so this runs on every connect.

    Args:
        client: The kiosk's control-plane client, just connected.
    """
    # Identity so the daemon's RPC log can attribute
    # subsequent calls on this connection to "kiosk" (issue #53) -- an
    # audit-trail label, not access control, so a failure here is
    # logged rather than treated as fatal to startup.
    try:
        client.send_jsonrpc(_control_requests.identify("kiosk"))
    except RuntimeError, TimeoutError:
        logger.warning("Failed to identify this connection to tapd.")
    # Ask the daemon to relay live toolhead (position/homed_axes)
    # updates as notify_raw_event pushes, for the Move page (issue
    # #86). Opt-in and kiosk-only -- ws.subscribe re-broadcasts to
    # *every* connected control-plane client, so subscribing
    # unconditionally would also spam a `tap` session with raw
    # per-move notifications it has no use for. Non-fatal on failure
    # (e.g. `tapd --no-connect`, or the daemon's own Moonraker
    # connection being down), same as `identify` above.
    try:
        client.send_jsonrpc(_control_requests.ws_subscribe("notify_status_update"))
    except RuntimeError, TimeoutError:
        logger.warning("Failed to subscribe to live toolhead updates.")
    # Pushes only report changes, so a kiosk (re)started mid-run, or after
    # Klipper came up, would read Idle with no Klipper state until the next
    # one (issue #269). Seed from run.status, handled as a push.
    try:
        response = client.send_jsonrpc(_control_requests.run_status())
    except RuntimeError, TimeoutError:
        logger.warning("Failed to fetch the run status from tapd.")
    else:
        _on_run_status_notification(response.get("result"))


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """Connect to the tapd control plane for the lifetime of the app.

    Args:
        _app: The FastAPI app instance (unused; required by the lifespan
            protocol).

    Yields:
        None. Control-plane connection teardown happens after the yield.
    """
    global _control_client, _main_loop
    _main_loop = asyncio.get_running_loop()

    client = WebSocketClient(TAPD_CONTROL_URI)
    client.register_handler("notify_run_status", _on_run_status_notification)
    client.register_handler("notify_raw_event", _on_raw_event_notification)
    client.start()
    connected = await asyncio.to_thread(
        client.wait_for_connection, TAPD_CONNECT_TIMEOUT_SECONDS
    )
    if not connected:
        logger.error("Failed to connect to tapd control plane at %s", TAPD_CONTROL_URI)
    else:
        await asyncio.to_thread(_announce_to_tapd, client)
    # A new tapd connection forgets both (a tapd crash-restart, #258).
    client.on_connect(lambda: _announce_to_tapd(client))
    # The browser shows the kiosk-to-tapd link from `tapd_connected` (#273).
    client.on_connect(_schedule_broadcast)
    client.on_disconnect(_schedule_broadcast)
    _control_client = client

    try:
        yield
    finally:
        _control_client = None
        await asyncio.to_thread(client.stop)


# Revalidate on every load: the files change on upgrade but keep their URLs,
# so a heuristically cached app.js could run against a newer index.html. An
# unchanged file still comes back as a cheap 304.
_NO_CACHE = {"Cache-Control": "no-cache"}


class RevalidatingStaticFiles(StaticFiles):
    """`StaticFiles` that tells the browser to revalidate before reuse."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Serve `path` with `Cache-Control: no-cache` added.

        Args:
            path: The requested path under the mount.
            scope: The ASGI request scope.

        Returns:
            The static file response (or 304) with the header set.
        """
        response = await super().get_response(path, scope)
        response.headers.update(_NO_CACHE)
        return response


app = FastAPI(title="AutoPipette Kiosk", lifespan=lifespan)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})


def allowed_hosts(configured: str | None) -> frozenset[str]:
    """Return the host names the kiosk answers to (issue #384).

    Loopback always, plus the comma-separated names a rig configures for its
    same-box proxy (cb1-autopipette sets ``AUTOPIPETTE_KIOSK_ALLOWED_HOSTS``).
    IP addresses need no listing (`_is_allowed_host`).
    Never a wildcard: this list is the DNS-rebinding guard.

    Args:
        configured: The environment variable's value, or None if unset.

    Returns:
        Loopback names plus every non-empty configured name.

    Example:
        >>> sorted(allowed_hosts("nick, nick.local"))
        ['127.0.0.1', 'localhost', 'nick', 'nick.local']
    """
    extra = {name.strip() for name in (configured or "").split(",")}
    return _LOOPBACK_HOSTS | {name for name in extra if name}


#: Host names the kiosk answers to, besides any IP address (`_is_allowed_host`).
#: It binds loopback (ADR-0002), so a request naming any other host came
#: either through the rig's own proxy, under a name the rig configured, or
#: through DNS rebinding: a web page reaching the kiosk under the page's own
#: name.
ALLOWED_HOSTS = allowed_hosts(os.environ.get("AUTOPIPETTE_KIOSK_ALLOWED_HOSTS"))


def camera_url_for_host(url: str, host: str) -> str:
    """Point a camera URL on the rig at the host the browser used (issue #384).

    tapd resolves the stream URL against the host it reaches Moonraker at,
    ``localhost`` on a rig, which only the bench browser can open. A browser
    that came through the rig's proxy gets the same URL on its own host name,
    keeping the URL's port. A camera on another machine is left alone.

    Args:
        url: The stream or snapshot URL from ``util.webcam_url``.
        host: The request's ``Host`` header (name, optionally ``:port``).

    Returns:
        The URL to hand to that browser.

    Example:
        >>> camera_url_for_host("http://localhost/webcam/", "nick.local")
        'http://nick.local/webcam/'
    """
    request_name = urlsplit(f"//{host}").hostname
    parts = urlsplit(url)
    if (
        request_name is None
        or request_name in _LOOPBACK_HOSTS
        or parts.hostname not in _LOOPBACK_HOSTS
    ):
        return url
    netloc = request_name if parts.port is None else f"{request_name}:{parts.port}"
    return urlunsplit(parts._replace(netloc=netloc))


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _is_allowed_host(hostname: str | None) -> bool:
    """Whether the kiosk answers a request naming this host.

    A name must be listed (`ALLOWED_HOSTS`). An IP address is always
    answered: DNS rebinding needs the attacker's own domain name in
    ``Host``, so an address literal means the page came from the rig itself.
    That also keeps a rig reachable when its address changes (DHCP, or
    Wi-Fi coming up after the kiosk starts).

    Args:
        hostname: The request's host name, without port or brackets.

    Returns:
        True to serve the request.
    """
    if hostname is None:
        return False
    if hostname in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


@app.middleware("http")
async def _refuse_cross_site(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Refuse a foreign host, and a state-changing request from another site.

    A form on any web page can POST to a body-less route such as ``/home``
    with no CORS preflight. Browsers always send ``Origin`` on such a POST,
    so one that isn't this page's own origin is refused. A request with no
    ``Origin`` (curl, a script) isn't from a web page and is let through.

    Args:
        request: The incoming request.
        call_next: The rest of the app.

    Returns:
        400 for a foreign host, 403 for a cross-site request, else the app's
        response.
    """
    if not _is_allowed_host(request.url.hostname):
        return JSONResponse({"detail": "Unknown host"}, status_code=400)
    origin = request.headers.get("origin")
    host = request.headers.get("host", "")
    # http or https: behind a TLS-terminating proxy the kiosk itself sees http.
    own_origins = (None, f"http://{host}", f"https://{host}")
    if request.method not in _SAFE_METHODS and origin not in own_origins:
        return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    return await call_next(request)


app.mount("/static", RevalidatingStaticFiles(directory=STATIC_DIR), name="static")


# ── routes ─────────────────────────────────────────────────────────────────────
@app.get("/")
def index() -> FileResponse:
    """Serve the kiosk's single-page frontend.

    Returns:
        The static `index.html` file.
    """
    return FileResponse(STATIC_DIR / "index.html", headers=_NO_CACHE)


# Folders the kiosk never offers. The converted Murphy protocols are
# unverified on hardware and each needs a specific Murphy system profile, so
# they stay reachable from `tap` only (see protocols/legacy/README.md).
_KIOSK_HIDDEN_FOLDERS = frozenset({"legacy"})


def _kiosk_may_offer(filename: str) -> bool:
    """Whether the kiosk lists, checks and runs this protocol path.

    The daemon already refuses a path outside the protocol roots; this
    only stops a spelling such as ``examples/../legacy/a.pipette`` from
    reaching a hidden folder.

    Args:
        filename: A protocol path relative to the protocol roots.

    Returns:
        False for an absolute or ``..`` path, or one in a hidden folder.
    """
    path = PurePosixPath(filename)
    return bool(path.parts) and not (
        path.is_absolute()
        or ".." in path.parts
        or path.parts[0] in _KIOSK_HIDDEN_FOLDERS
    )


def _require_kiosk_protocol(filename: str) -> None:
    """Refuse a protocol path the kiosk doesn't offer, as if it didn't exist.

    Args:
        filename: The requested protocol path.

    Raises:
        HTTPException: 404 if `_kiosk_may_offer` refuses it.
    """
    if not _kiosk_may_offer(filename):
        raise HTTPException(status_code=404, detail=f"Protocol not found: {filename}")


@app.get("/protocols", response_model=list[Protocol])
async def list_protocols() -> list[Protocol]:
    """List protocols via the daemon's `protocols.list`, minus hidden folders.

    The daemon lists every subfolder of the shared and local protocol roots
    by relative path, the same list `tap`'s `protocols` prints.

    Returns:
        The protocols the kiosk offers, sorted by path.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, or 500 if
            dispatch fails.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc, _control_requests.protocols_list()
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    protocols = cast(
        list[dict[str, str]], response.get("result", {}).get("protocols", [])
    )
    return [Protocol(**p) for p in protocols if _kiosk_may_offer(p["filename"])]


@app.post("/run", response_model=RunStatus)
async def run_protocol(req: RunRequest) -> RunStatus:
    """Kick off a protocol run via the tapd control daemon's `run.start`.

    Completion is reported later through `notify_run_status` pushes (see
    `_on_run_status_notification`), driven by the daemon's real Moonraker
    `print_stats` tracking rather than this call returning.

    Returns:
        The just-dispatched run's initial status (not its completion).

    Raises:
        HTTPException: 404 if `req.filename` doesn't exist or is in a folder
            the kiosk hides, 409 if a run is
            already active, 503 if the control daemon isn't connected, or
            500 for any other dispatch failure.
    """  # ruff: ignore[undocumented-raised-exception]
    _require_kiosk_protocol(req.filename)

    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc, _control_requests.run_start(req.filename)
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    # Deliberately not written to `_current_run`: the daemon's
    # `notify_run_status` push is its sole writer. That push can arrive
    # before this response does (a run that fails on its first line), and
    # overwriting it here with this now-stale "running" left the kiosk stuck
    # on "Running" (issue #102).
    result: dict[str, Any] = response.get("result", {})
    return RunStatus(
        status=result.get("status", "running"),
        message=result.get("message", ""),
        filename=result.get("filename"),
    )


@app.post("/validate", response_model=CommandResultResponse)
async def validate_protocol(req: ValidateRequest) -> CommandResultResponse:
    """Dry-run validate a protocol via the tapd control daemon's `run.validate`.

    Read-only pre-flight check for the Run tab's "Check" button (issue #88,
    following on from #36): reports per-line findings without executing
    anything, uploading G-code, or requiring the machine to be homed --
    `domain_state_snapshot(restore="always")` guarantees nothing durable
    changes, so unlike `/run` this needs no destructive-action handling.
    Routing only, matching the `/tips`/`/locations` forwarding pattern --
    `AutoPipetteService.validate_protocol` is the data source.

    Returns:
        `CommandResultResponse` with `data["findings"]`, a list of
        `{"line_number", "command", "severity", "message"}` dicts (severity
        one of "error"/"warning"/"info"). `ok` is True only if no finding
        is an "error".

    Raises:
        HTTPException: 404 if `req.filename` doesn't exist in either
            protocols root or is in a folder the kiosk hides, 503 if the
            control daemon isn't connected, or 500 for any other dispatch
            failure.
    """  # ruff: ignore[extraneous-docstring-exception]
    _require_kiosk_protocol(req.filename)

    return await _dispatch_control_request(_control_requests.run_validate(req.filename))


@app.post("/home", response_model=RunStatus)
async def home_pipette() -> RunStatus:
    """Home the pipette (`init`) via the tapd control daemon.

    Unlike `/run`, this dispatches the structured `movement.init` method
    directly rather than tracking a run: `init` itself is fire-and-forget
    (it uploads G-code and requests print-start, same as any other
    command), so this reports whether dispatch succeeded, not physical
    completion. Once Klipper actually finishes homing, the daemon's live
    `toolhead.homed_axes` tracking (see `daemon/moonraker_state.py`)
    unblocks gated commands automatically; a home Klipper fails or cancels
    reaches the header pill as `last_job` over `/ws/status` (issue #187).

    Returns:
        A status reporting dispatch success, not physical homing completion.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, 409 while a
            protocol run is active, or 500 if dispatch itself fails.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc, _control_requests.init()
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    result: dict[str, Any] = response.get("result", {})
    message = str(result.get("message", "")) or "Homing dispatched"
    return RunStatus(status="done", message=message)


_ERROR_STATUS = {
    "NotHomedError": 409,
    "RunAlreadyActiveError": 409,
    "SafetyOffError": 409,
    "TipBelowTravelHeightError": 409,
    "NotALocationError": 404,
    "FileNotFoundError": 404,
    "ValueError": 400,
}


def _translate_daemon_error(exc: RuntimeError | TimeoutError) -> HTTPException:
    """Map a failed control-plane call to an HTTP status and operator text.

    Daemon RPCs that report failure by raising (`NotHomedError`,
    `NotALocationError`, `ValueError`, `RunAlreadyActiveError`, ...) reach
    the kiosk as a `JsonRpcError`. The detail is only the daemon's message,
    never the error dict or type name (issue #283). Anything else, an
    unrecognized daemon error or a transport failure such as a timeout, is
    logged in full and shown as "Something went wrong: <message>".

    Args:
        exc: What `send_jsonrpc` raised: usually a `JsonRpcError`, else a
            transport `RuntimeError` or a `TimeoutError`.

    Returns:
        An `HTTPException`: 409 for `NotHomedError`, `RunAlreadyActiveError`,
        `SafetyOffError` or `TipBelowTravelHeightError` (a precondition the
        operator can clear, not a client mistake), 404 for
        `NotALocationError`/`FileNotFoundError`, 400 for a bad `ValueError`
        (e.g. only one of row/col given), 500 otherwise.
    """
    error_type = exc.error_type if isinstance(exc, JsonRpcError) else None
    status = _ERROR_STATUS.get(error_type or "")
    if status is not None:
        return HTTPException(status_code=status, detail=str(exc))
    detail = exc.error if isinstance(exc, JsonRpcError) else repr(exc)
    logger.error("Unexpected error from tapd: %s", detail)
    return HTTPException(status_code=500, detail=f"Something went wrong: {exc}")


@app.post("/move", response_model=MoveResult)
async def move(req: MoveRequest) -> MoveResult:
    """Move to absolute XYZ coordinates via the tapd control daemon.

    Returns:
        The completed move's message.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, 409 if
            not homed, or 500 for any other dispatch failure.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc,
            _control_requests.move(MoveArgs(x=req.x, y=req.y, z=req.z, jog=req.jog)),
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    result: dict[str, Any] = response.get("result", {})
    return MoveResult(message=str(result.get("message", "")))


@app.post("/move_loc", response_model=MoveResult)
async def move_loc(req: MoveLocRequest) -> MoveResult:
    """Move to a named location via the tapd control daemon.

    Returns:
        The completed move's message.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, 409 if
            not homed, 404 if `req.name_loc` is not a defined location, 400
            if only one of `req.row`/`req.col` is given for a plate
            location or `req.well` isn't a well of it, or 500 for any other
            dispatch failure.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc,
            _control_requests.move_loc(
                MoveLocArgs(
                    name_loc=req.name_loc,
                    row=req.row,
                    col=req.col,
                    well=req.well,
                    jog=req.jog,
                )
            ),
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    result: dict[str, Any] = response.get("result", {})
    return MoveResult(message=str(result.get("message", "")))


@app.post("/move_rel", response_model=MoveResult)
async def move_rel(req: MoveRelRequest) -> MoveResult:
    """Move relative to the current position via the tapd control daemon.

    An all-zero offset is a soft no-op the daemon reports as
    `CommandResult(ok=False, ...)` rather than raising, so unlike the other
    error cases below it's still a 200 here -- `message` explains why
    nothing moved.

    Returns:
        The completed (or no-op) move's message.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, 409 if
            not homed, or 500 for any other dispatch failure.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc,
            _control_requests.move_rel(
                MoveRelArgs(x=req.x, y=req.y, z=req.z, jog=req.jog)
            ),
        )
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc

    result: dict[str, Any] = response.get("result", {})
    return MoveResult(message=str(result.get("message", "")))


async def _send_move(request: dict[str, Any]) -> MoveResult:
    """Send a `movement.*` request that reports failure by raising.

    Args:
        request: The `ControlRequests` builder's result.

    Returns:
        The move's message.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, the
            daemon error's status (see `_translate_daemon_error`), or 500 for
            any other dispatch failure.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")
    try:
        response = await asyncio.to_thread(_control_client.send_jsonrpc, request)
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc
    result: dict[str, Any] = response.get("result", {})
    return MoveResult(message=str(result.get("message", "")))


@app.post("/plate_move", response_model=MoveResult)
async def plate_move(req: PlateMoveRequest) -> MoveResult:
    """Move a plate drawer via `movement.plate_move` (Move page, issue #215).

    The page's plate jog sends `rel` with a signed step: negative is in.
    Routing only; the daemon checks travel, homing and the tip height.

    Returns:
        The move's message.
    """
    return await _send_move(
        _control_requests.plate_move(
            PlateMoveArgs(
                plate=req.plate, target=req.target, speed=req.speed, rel=req.rel
            )
        )
    )


@app.post("/plate_shake", response_model=MoveResult)
async def plate_shake(req: PlateShakeRequest) -> MoveResult:
    """Shake a plate drawer via `movement.plate_shake` (issue #379).

    The Move page's Shake card. Routing only; the daemon checks the
    duration, range, speed and acceleration limits and homing. Its Stop is
    `POST /run/cancel`, which cancels the shake's print.

    Returns:
        The shake's message.
    """
    return await _send_move(
        _control_requests.plate_shake(PlateShakeArgs(**req.model_dump()))
    )


@app.post("/plunger_jog", response_model=MoveResult)
async def plunger_jog(req: PlungerJogRequest) -> MoveResult:
    """Move the plunger by a volume via `movement.plunger_jog` (issue #377).

    The Move page's Plunger card sends the typed μL for its up arrow and the
    negated value for its down arrow: positive aspirates. Routing only; the
    daemon checks the volume, homing and the plunger's limits.

    Returns:
        The move's message.
    """
    return await _send_move(
        _control_requests.plunger_jog(PlungerJogArgs(volume_ul=req.volume_ul))
    )


@app.post("/plates_out", response_model=MoveResult)
async def plates_out() -> MoveResult:
    """Move every plate drawer out via `movement.plates_out` (issue #215).

    Returns:
        The move's message.
    """
    return await _send_move(_control_requests.plates_out())


@app.get("/plates", response_model=CommandResultResponse)
async def plates() -> CommandResultResponse:
    """Report each plate drawer's state via `movement.plates` (issue #215).

    Routing only; `ok=False` when no plates are configured, which the Move
    page reads as "hide the plate column".

    Returns:
        `CommandResultResponse` with `data["plates"]`.
    """
    return await _dispatch_control_request(_control_requests.plates())


@app.get("/outputs", response_model=CommandResultResponse)
async def outputs() -> CommandResultResponse:
    """List Klipper's named outputs and fans via `util.outputs` (issue #348).

    Returns:
        `CommandResultResponse` with `data["outputs"]`, empty with none.
    """
    return await _dispatch_control_request(_control_requests.outputs())


@app.post("/trigger", response_model=CommandResultResponse)
async def trigger(req: TriggerRequest) -> CommandResultResponse:
    """Set one output or fan via `util.trigger` (the Outputs view, issue #348).

    Routing only; the daemon refuses it during a run (409).

    Args:
        req: The output's name and `on`/`off`/a fraction 0 to 1.

    Returns:
        The forwarded `CommandResult`.
    """
    return await _dispatch_control_request(
        _control_requests.trigger(TriggerArgs(channel=req.name, state=req.state))
    )


async def _run_control(request: dict[str, Any]) -> RunStatus:
    """Send a `run.pause`/`resume`/`cancel` request and return the run status.

    Args:
        request: The `ControlRequests` builder's result.

    Returns:
        The run status the daemon reports back.

    Raises:
        HTTPException: 503 if the control daemon isn't connected, or the
            daemon error's status (see `_translate_daemon_error`).
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")
    try:
        response = await asyncio.to_thread(_control_client.send_jsonrpc, request)
    except (RuntimeError, TimeoutError) as exc:
        raise _translate_daemon_error(exc) from exc
    result: dict[str, Any] = response.get("result", {})
    return RunStatus(
        status=result.get("status", "running"),
        message=result.get("message", ""),
        filename=result.get("filename"),
        paused=bool(result.get("paused")),
        progress=result.get("progress"),
        started=bool(result.get("started")),
    )


@app.post("/run/pause", response_model=RunStatus)
async def pause_run() -> RunStatus:
    """Pause the active run (the Run page's Pause).

    Returns:
        The run status after the pause was sent.
    """
    return await _run_control(_control_requests.run_pause())


@app.post("/run/resume", response_model=RunStatus)
async def resume_run() -> RunStatus:
    """Resume a paused run (the banner's Resume).

    Returns:
        The run status after the resume was sent.
    """
    return await _run_control(_control_requests.run_resume())


@app.post("/run/cancel", response_model=RunStatus)
async def cancel_run() -> RunStatus:
    """Cancel the active run (the banner's Cancel).

    Returns:
        The run status after the cancel was sent.
    """
    return await _run_control(_control_requests.run_cancel())


@app.post("/stop", response_model=RunStatus)
async def emergency_stop() -> RunStatus:
    """Send an emergency stop (the header's STOP, issue #267), over `run.stop`.

    Returns:
        The run status after the stop was sent.
    """
    return await _run_control(_control_requests.run_stop())


@app.post("/firmware_restart", response_model=CommandResultResponse)
async def firmware_restart() -> CommandResultResponse:
    """Restart Klipper's firmware (the fault banner's button, issue #272).

    Routing only, over `util.firmware_restart`.

    Returns:
        The forwarded `CommandResult`; `ok=False` while a run is active.
    """
    return await _dispatch_control_request(_control_requests.firmware_restart())


@app.post("/command", response_model=CommandResultResponse)
async def run_command(req: CommandRequest) -> CommandResultResponse:
    """Run one typed command (the Commands page), over `util.command`.

    The daemon allows only motion, tip and pipetting commands, and none
    while a protocol runs.

    Args:
        req: The command line.

    Returns:
        The daemon's `CommandResult`, refusals included.
    """
    return await _dispatch_control_request(_control_requests.command(req.command))


async def _dispatch_control_request(
    request: dict[str, Any], timeout: float = 5.0
) -> CommandResultResponse:
    """Send a control-plane request and forward its `CommandResult` as-is.

    Shared by the `/tips*` routes and `/locations` below -- each just builds
    the request and lets this translate the daemon's `CommandResult` shape
    (`ok`/`message`/`data`) into a `CommandResultResponse`, or the connection
    state into an `HTTPException`.

    Args:
        request: A `ControlRequests` builder's result (e.g.
            `tips`/`reset_tips`/`set_tips`/`list_locations`).
        timeout: Seconds to wait for the daemon's reply.

    Returns:
        The forwarded `CommandResult`, as a `CommandResultResponse`.

    Raises:
        HTTPException: 503 if the control daemon isn't connected; for a
            raised daemon exception, `_translate_daemon_error`'s status (409
            not homed, 404 unknown location, 400 bad value); 500 otherwise.
    """  # ruff: ignore[undocumented-raised-exception]
    if _control_client is None:
        raise HTTPException(status_code=503, detail="Control daemon not connected")

    try:
        response = await asyncio.to_thread(
            _control_client.send_jsonrpc, request, timeout
        )
    except (RuntimeError, TimeoutError) as exc:
        # A raised daemon exception, e.g. the calibration wizard's
        # NotHomedError -> 409, the same mapping the Move routes use.
        raise _translate_daemon_error(exc) from exc

    result: dict[str, Any] = response.get("result", {})
    return CommandResultResponse(
        ok=bool(result.get("ok")),
        message=str(result.get("message", "")),
        data=result.get("data"),
    )


@app.get("/tips", response_model=CommandResultResponse)
async def list_tips() -> CommandResultResponse:
    """Report tip availability for every registered tipbox.

    Routing only, per issue #17's constraint -- `TipBoxManager.describe`
    (via `AutoPipetteService.tips`) is the data source; this adds no tip
    logic of its own. `data["boxes"]` carries each box's `num_row`/
    `num_col`, `present` (one flag per flat well index), `slots` (one
    `TipSlotState` value per flat well index -- `available`/`used`/`empty`,
    `used` being a tip returned to its slot), `eligible` (flat
    indices actually usable -- a box may have masked-out positions), and
    `next_well`.

    Returns:
        `CommandResultResponse` with `data["boxes"]`/`data["total_remaining"]`/
        `data["total_capacity"]`.
    """
    return await _dispatch_control_request(_control_requests.tips(TipsArgs()))


@app.post("/tips/reset", response_model=CommandResultResponse)
async def reset_tips(req: TipsResetRequest) -> CommandResultResponse:
    """Mark one tipbox as full, after it's been physically reloaded.

    Returns:
        `CommandResultResponse` naming the box's new tip count, or
        `ok=False` if no tipbox by that name is registered.
    """
    return await _dispatch_control_request(
        _control_requests.reset_tips(ResetTipsArgs(name=req.name))
    )


@app.post("/tips/disable", response_model=CommandResultResponse)
async def disable_tipbox(req: TipsResetRequest) -> CommandResultResponse:
    """Stop drawing tips from a box (e.g. one not on the deck).

    Returns:
        `CommandResultResponse`, `ok=False` for an unknown box.
    """
    return await _dispatch_control_request(
        _control_requests.disable_tipbox(ResetTipsArgs(name=req.name))
    )


@app.post("/tips/enable", response_model=CommandResultResponse)
async def enable_tipbox(req: TipsResetRequest) -> CommandResultResponse:
    """Draw tips from a disabled box again.

    Returns:
        `CommandResultResponse`, `ok=False` for an unknown box.
    """
    return await _dispatch_control_request(
        _control_requests.enable_tipbox(ResetTipsArgs(name=req.name))
    )


@app.post("/tips/set", response_model=CommandResultResponse)
async def set_tips(req: TipsSetRequest) -> CommandResultResponse:
    """Declare exactly which positions of a tipbox hold tips.

    Replaces the named box's state rather than adding to it -- the
    frontend always sends the box's complete new consumed (or available)
    set (see `TipsSetRequest`), never a single toggled cell.

    Returns:
        `CommandResultResponse` naming the box's new tip count, or
        `ok=False` if the box is unknown or a range is invalid.
    """
    return await _dispatch_control_request(
        _control_requests.set_tips(
            SetTipsArgs(name=req.name, ranges=req.ranges, available=req.available)
        )
    )


@app.get("/locations", response_model=CommandResultResponse)
async def list_locations() -> CommandResultResponse:
    """Report every defined location.

    Populates the kiosk Deck page's spatial map (issue #87) and the Move
    page's named-location dropdown (issue #86). Routing only, matching the
    `/tips` pattern -- `AutoPipetteService.list_locations` (via
    `config.list_locations`) is the data source; this adds no deck/location
    logic of its own. `data["locations"]` carries one dict per location with
    `name`/`type`/`x`/`y`/`z`/`details` keys (`type` is a plate class name,
    e.g. `"TipBox"`, or `"Coordinate"` for a bare point).

    Returns:
        `CommandResultResponse` with `data["locations"]`.
    """
    return await _dispatch_control_request(_control_requests.list_locations())


# The Settings branch switch (issue #329) offers only branches under this
# prefix, so main, release and unfinished feature branches can't be picked
# from the panel by accident. A kiosk restriction, like hiding legacy/
# protocols: `tap`'s `branch` and the rig's `tap-branch` take any branch.
_KIOSK_BRANCH_PREFIX = "dev/"

#: Seconds to wait for the branch list: tapd runs `tap-branch --list`,
#: which gives up on the network after 30 s.
_BRANCH_LIST_TIMEOUT = 45.0


@app.get("/build", response_model=CommandResultResponse)
async def get_build() -> CommandResultResponse:
    """Report which build runs, via `build.status` (issue #329).

    Routing only. ``data`` has ``pinned_rev``, ``branch``, ``branch_rev``,
    ``available`` and ``last_result`` (the last detached switch's outcome).

    Returns:
        `CommandResultResponse` with the one-line summary in ``message``.
    """
    return await _dispatch_control_request(_control_requests.build_status())


@app.get("/build/branches", response_model=CommandResultResponse)
async def get_build_branches() -> CommandResultResponse:
    """List the branches the kiosk may switch to, via `build.branches`.

    Only ``dev/`` branches (`_KIOSK_BRANCH_PREFIX`); the daemon lists all.

    Returns:
        `CommandResultResponse` with ``data["branches"]``, or tapd's
        ``ok=False`` (e.g. the source repository can't be reached).
        403 while developer mode is off (`_developer_only`).
    """
    result = _developer_only(
        await _dispatch_control_request(
            _control_requests.build_branches(), timeout=_BRANCH_LIST_TIMEOUT
        )
    )
    if result.ok and result.data is not None:
        branches: list[dict[str, str]] = result.data.get("branches") or []
        offered = [b for b in branches if _is_kiosk_branch(b["name"])]
        result.data = {"branches": offered}
        result.message = f"{len(offered)} branches"
    return result


@app.post("/build/switch", response_model=CommandResultResponse)
async def build_switch(req: BranchRequest) -> CommandResultResponse:
    """Switch the rig to a ``dev/`` branch, via `build.switch`.

    tapd and this app restart once the switch starts; its outcome is in
    `GET /build`'s ``last_result``.

    Returns:
        `CommandResultResponse`: ``ok=True`` once the switch has started,
        else the refusal (not a ``dev/`` branch, a running protocol, ...).
        403 while developer mode is off (`_developer_only`).
    """
    if not _is_kiosk_branch(req.branch):
        return CommandResultResponse(
            ok=False, message="The kiosk switches only to dev/ branches."
        )
    return _developer_only(
        await _dispatch_control_request(_control_requests.build_switch(req.branch))
    )


@app.post("/build/pinned", response_model=CommandResultResponse)
async def build_pinned() -> CommandResultResponse:
    """Switch the rig back to the pinned build, via `build.pinned`.

    Returns:
        `CommandResultResponse`, as `POST /build/switch`.
    """
    return await _dispatch_control_request(_control_requests.build_pinned())


@app.post("/build/developer_on", response_model=CommandResultResponse)
async def developer_on() -> CommandResultResponse:
    """Turn developer mode on, via `build.developer_on` (issue #330).

    The Settings build line sends this on its seventh tap.

    Returns:
        `CommandResultResponse`: "Developer mode on", or "Already in
        developer mode".
    """
    return await _dispatch_control_request(_control_requests.developer_mode_on())


@app.post("/build/developer_off", response_model=CommandResultResponse)
async def developer_off() -> CommandResultResponse:
    """Turn developer mode off, via `build.developer_off` (issue #330).

    Returns:
        `CommandResultResponse`: "Developer mode off".
    """
    return await _dispatch_control_request(_control_requests.developer_mode_off())


def _developer_only(result: CommandResultResponse) -> CommandResultResponse:
    """Answer 403 for tapd's developer-mode refusal (issue #330).

    Consistency for a page opened before the mode went off, not security:
    anyone at the panel can turn the mode on.

    Args:
        result: A developer feature's forwarded result.

    Returns:
        ``result``, unless tapd refused it because developer mode is off.

    Raises:
        HTTPException: 403 with tapd's message when it did.
    """
    if result.data is not None and result.data.get("reason") == "developer_mode_off":
        raise HTTPException(status_code=403, detail=result.message)
    return result


def _is_kiosk_branch(name: str) -> bool:
    """Return whether the kiosk may offer ``name`` (a ``dev/`` branch).

    Args:
        name: A branch name.

    Returns:
        True for ``dev/<something>``.
    """
    return name.startswith(_KIOSK_BRANCH_PREFIX) and len(name) > len(
        _KIOSK_BRANCH_PREFIX
    )


@app.get("/webcam", response_model=CommandResultResponse)
async def get_webcam(request: Request) -> CommandResultResponse:
    """Report the deck camera's stream URL, for the Run tab (issue #242).

    Routing only -- `AutoPipetteService.webcam_url` (via `util.webcam_url`)
    looks the camera up in Moonraker. `ok=False` means no camera, and the
    Run tab hides its camera panel.

    Args:
        request: The incoming request, for its ``Host``.

    Returns:
        `CommandResultResponse` with `data["url"]`/`data["snapshot_url"]`/
        `data["name"]`, the URLs on the browser's host when it came through
        the rig's proxy (`camera_url_for_host`).
    """
    result = await _dispatch_control_request(_control_requests.webcam_url())
    host = request.headers.get("host", "")
    data = result.data or {}
    for key in ("url", "snapshot_url"):
        value = data.get(key)
        if isinstance(value, str):
            data[key] = camera_url_for_host(value, host)
    return result


@app.get("/settings", response_model=CommandResultResponse)
async def get_settings() -> CommandResultResponse:
    """Report every editable setting, for the Settings page (issue #33).

    Routing only -- `AutoPipetteService.settings` (via `config.settings`) is
    the data source, including each field's bounds and the
    ``category``/``filename``/``key_path`` that `POST /settings/set` takes.

    Returns:
        `CommandResultResponse` with the settings in `data`.
    """
    return await _dispatch_control_request(_control_requests.settings())


@app.post("/settings/set", response_model=CommandResultResponse)
async def set_setting(req: SettingSetRequest) -> CommandResultResponse:
    """Write one config value via `config.set_value`.

    Returns:
        `CommandResultResponse`; ``ok=False`` with the reason if refused
        (out of bounds, would not load, or ``data.reason == "run_active"``).
    """
    return await _dispatch_control_request(
        _control_requests.set_config_value(
            req.category, req.filename, req.key_path, req.value
        )
    )


@app.post("/settings/load_pipette", response_model=CommandResultResponse)
async def load_pipette(req: FilenameRequest) -> CommandResultResponse:
    """Swap the active pipette via `config.load_pipette` (invalidates homing).

    Returns:
        `CommandResultResponse` naming the new pipette, or ``ok=False``.
    """
    return await _dispatch_control_request(_control_requests.load_pipette(req.filename))


@app.post("/settings/switch_system", response_model=CommandResultResponse)
async def switch_system(req: FilenameRequest) -> CommandResultResponse:
    """Switch the system profile via `config.switch_system` (invalidates homing).

    Returns:
        `CommandResultResponse` naming the profile, or ``ok=False``.
    """
    return await _dispatch_control_request(
        _control_requests.switch_system(req.filename)
    )


@app.post("/settings/load_liquid", response_model=CommandResultResponse)
async def load_liquid(req: FilenameRequest) -> CommandResultResponse:
    """Load a liquid profile file via `config.load_liquid`.

    Returns:
        `CommandResultResponse` naming the loaded profile.
    """
    return await _dispatch_control_request(_control_requests.load_liquid(req.filename))


@app.post("/settings/safety", response_model=CommandResultResponse)
async def set_safety(req: SafetyRequest) -> CommandResultResponse:
    """Turn a tapd safety off or back on via `config.set_safety` (issue #309).

    Returns:
        `CommandResultResponse`; ``ok=False`` for an unknown name or while
        a run is active (``data.reason == "run_active"``).
    """
    return await _dispatch_control_request(
        _control_requests.set_safety(req.name, req.enabled)
    )


@app.post("/settings/unload_liquid", response_model=CommandResultResponse)
async def unload_liquid(req: LiquidNameRequest) -> CommandResultResponse:
    """Unload a liquid profile via `config.unload_liquid`.

    Returns:
        `CommandResultResponse`, or ``ok=False`` for the active liquid.
    """
    return await _dispatch_control_request(_control_requests.unload_liquid(req.name))


@app.get("/calibrate", response_model=CommandResultResponse)
async def calibrate_status() -> CommandResultResponse:
    """Report the calibration session in progress (issue #26).

    Lets the wizard resume after a reload: the session lives in the daemon.

    Returns:
        `CommandResultResponse` with the session (or ``{"active": false}``).
    """
    return await _dispatch_control_request(_control_requests.calibrate_status())


@app.post("/calibrate/start", response_model=CommandResultResponse)
async def calibrate_start(req: CalibrateStartRequest) -> CommandResultResponse:
    """Begin a calibration session via `calibrate.start`.

    Returns:
        `CommandResultResponse` with the session, or ``ok=False`` naming why.
    """
    return await _dispatch_control_request(
        _control_requests.calibrate_start(
            CalibrateStartArgs(
                source=req.source, dest=req.dest, volumes_ul=req.volumes_ul
            )
        )
    )


@app.post("/calibrate/dispense", response_model=CommandResultResponse)
async def calibrate_dispense() -> CommandResultResponse:
    """Dispense the session's next target volume via `calibrate.dispense`.

    Returns:
        `CommandResultResponse` with the recorded commanded travel.
    """
    return await _dispatch_control_request(_control_requests.calibrate_dispense())


@app.post("/calibrate/record", response_model=CommandResultResponse)
async def calibrate_record(req: CalibrateRecordRequest) -> CommandResultResponse:
    """Record the last dispense's weighed mass via `calibrate.record`.

    Returns:
        `CommandResultResponse` with the measured volume.
    """
    return await _dispatch_control_request(
        _control_requests.calibrate_record(req.mass_g)
    )


@app.post("/calibrate/preview", response_model=CommandResultResponse)
async def calibrate_preview() -> CommandResultResponse:
    """Fit the measured points via `calibrate.preview`.

    Returns:
        `CommandResultResponse` with ``data.fit`` and ``data.current``.
    """
    return await _dispatch_control_request(_control_requests.calibrate_preview())


@app.post("/calibrate/commit", response_model=CommandResultResponse)
async def calibrate_commit() -> CommandResultResponse:
    """Save the fitted curve via `calibrate.commit`.

    Returns:
        `CommandResultResponse` naming the written file, or ``ok=False``.
    """
    return await _dispatch_control_request(_control_requests.calibrate_commit())


@app.post("/calibrate/abort", response_model=CommandResultResponse)
async def calibrate_abort() -> CommandResultResponse:
    """Discard the calibration session via `calibrate.abort`.

    Returns:
        `CommandResultResponse`.
    """
    return await _dispatch_control_request(_control_requests.calibrate_abort())


@app.get("/status", response_model=RunStatus)
def get_status() -> RunStatus:
    """Return the current (or most recent) protocol run status."""
    return _current_run


@app.websocket("/ws/status")
async def status_ws(websocket: WebSocket) -> None:
    """Push status updates to the frontend as the daemon reports them."""
    await websocket.accept()
    _ws_clients.add(websocket)
    try:
        await websocket.send_json(_status_payload())
        while True:
            # No messages are expected from the browser; this just blocks
            # until the client disconnects, since updates are pushed via
            # _broadcast_status instead of polled here.
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(websocket)


# ── internal ───────────────────────────────────────────────────────────────────
def _on_run_status_notification(params: Any) -> None:  # ruff:ignore[any-type]
    """Handle a `notify_run_status` push from the tapd control daemon.

    Args:
        params: Notification params, `{"status", "message", "run_id",
            "filename", "config_locked", "homing_invalidated", "last_job",
            ...}` as sent by `AutoPipetteService._broadcast_status`.

    Note:
        Invoked from the control-plane WebSocketClient's background thread;
        marshals the browser-facing broadcast back onto the main event loop.
    """
    global _current_run, _config_locked, _homing_invalidated
    if not isinstance(params, dict):
        return
    notification = as_dict(params)
    _config_locked = bool(notification.get("config_locked"))
    _homing_invalidated = bool(notification.get("homing_invalidated"))
    _current_run = RunStatus(
        status=notification.get("status", "idle"),
        message=notification.get("message", ""),
        filename=notification.get("filename"),
        paused=bool(notification.get("paused")),
        progress=notification.get("progress"),
        started=bool(notification.get("started")),
        last_job=notification.get("last_job"),
        klippy_state=notification.get("klippy_state"),
        klippy_message=notification.get("klippy_message") or "",
        safeties_off=notification.get("safeties_off") or [],
        safeties_unavailable=notification.get("safeties_unavailable") or [],
    )
    if _main_loop is not None:
        asyncio.run_coroutine_threadsafe(_broadcast_status(), _main_loop)


def _schedule_broadcast() -> None:
    """Push the status to every browser from a non-event-loop thread."""
    if _main_loop is not None:
        asyncio.run_coroutine_threadsafe(_broadcast_status(), _main_loop)


def _first_status_dict(raw_params: Any) -> dict[str, Any] | None:  # ruff:ignore[any-type]
    """Extract the status dict from a Moonraker `notify_status_update`'s params.

    Moonraker's own notification carries `[status_dict, eventtime]`;
    defensively also accepts a bare status dict.

    Args:
        raw_params: The raw notification params of unknown shape.

    Returns:
        The status dict, or None if `raw_params` didn't carry one.
    """
    candidate: Any = raw_params
    if isinstance(raw_params, list):
        items = cast("list[Any]", raw_params)
        candidate = items[0] if items else None
    if isinstance(candidate, dict):
        return cast("dict[str, Any]", candidate)
    return None


def _on_raw_event_notification(params: Any) -> None:  # ruff:ignore[any-type]
    """Handle a `notify_raw_event` push from the tapd control daemon.

    Only acts on a relayed raw Moonraker `"notify_status_update"` naming
    the `"toolhead"` object (Move page, issue #86) -- the kiosk's own
    `ws.subscribe("notify_status_update")` call in `lifespan` is what makes
    this arrive at all; anything else relayed under a different method name
    is ignored.

    Args:
        params: `{"method": <relayed Moonraker method>, "params": <that
            method's own raw notification params>}`, as sent by
            `AutoPipetteService._forward_raw_notification`. For
            `"notify_status_update"`, `params["params"]` is Moonraker's own
            `[status_dict, eventtime]` shape (or, defensively, a bare
            status dict).

    Note:
        Invoked from the control-plane WebSocketClient's background thread;
        marshals the browser-facing broadcast back onto the main event loop.
    """
    if not isinstance(params, dict):
        return
    envelope = cast("dict[str, Any]", params)
    if envelope.get("method") != "notify_status_update":
        return
    status = _first_status_dict(envelope.get("params"))
    if status is None:
        return
    toolhead = status.get("toolhead")
    updated = isinstance(toolhead, dict) and _apply_toolhead_update(
        cast("dict[str, Any]", toolhead)
    )
    updated = merge_live_axes(_live_axes, status) or updated
    updated = merge_live_outputs(_live_axes, status) or updated
    if updated and _main_loop is not None:
        asyncio.run_coroutine_threadsafe(_broadcast_status(), _main_loop)


def _apply_toolhead_update(toolhead: dict[str, Any]) -> bool:
    """Merge a partial toolhead status update into `_current_toolhead`.

    Klipper only includes the fields that actually changed in each
    `notify_status_update` push (`position` changes on every move,
    `homed_axes` only at homing time), so this updates known fields
    in place rather than replacing the cached dict wholesale -- otherwise
    a position-only push would clobber a previously-known `homed_axes`
    back to unset.

    Args:
        toolhead: The `"toolhead"` sub-dict from one status update.

    Returns:
        True if anything was actually updated (worth broadcasting), False
        if `toolhead` carried neither field.
    """
    changed = False
    if "position" in toolhead:
        _current_toolhead["position"] = toolhead["position"]
        changed = True
    homed_axes = toolhead.get("homed_axes")
    if isinstance(homed_axes, str):
        _current_toolhead["homed_axes"] = homed_axes
        changed = True
    elif isinstance(homed_axes, list):
        _current_toolhead["homed_axes"] = "".join(
            str(axis) for axis in cast("list[Any]", homed_axes)
        )
        changed = True
    return changed


def _plate_axes_payload() -> dict[str, Any]:
    """Live plate positions and homed state, for the Move page (issue #215).

    Returns:
        `{"positions": {axis letter: mm}, "homed": {plate name: bool},
        "plunger_homed": bool | None}`, over every letter Klipper's
        `axis_map` binds and every plate `_PLATE_STATE` names; both empty,
        and `plunger_homed` None, until a push carries them (issue #372).
    """
    letters = _live_axes.get(GCODE_MOVE_OBJECT, {}).get("axis_map")
    plate_names = _live_axes.get(PLATE_STATE_OBJECT, {})
    return {
        "positions": {
            str(letter): live_axis_position(_live_axes, str(letter))
            for letter in (
                cast("dict[str, Any]", letters) if isinstance(letters, dict) else {}
            )
        },
        "homed": {name: live_plate_homed(_live_axes, name) for name in plate_names},
        "plunger_homed": live_plunger_homed(_live_axes)
        if PIPETTE_STATE_OBJECT in _live_axes
        else None,
    }


def _status_payload() -> dict[str, Any]:
    """Build the JSON payload pushed over `/ws/status`.

    Returns:
        The current `RunStatus` fields (`paused` included) plus
        `toolhead` (`{"position", "homed_axes"}`, either possibly still
        None if no live update has arrived yet -- see
        `_on_raw_event_notification`), `plate_axes`
        (`_plate_axes_payload`), `outputs` (name to live value, issue
        #348), `config_locked`, `homing_invalidated`
        and `tapd_connected` (whether the kiosk's own link to `tapd` is
        up, issue #273). While Klipper isn't ready, `homed_axes` is empty
        and `plate_axes` has nothing in it (issue #258).
    """
    plate_axes: dict[str, Any]
    outputs: dict[str, float] = {}
    if _current_run.klippy_state == "ready":
        toolhead, plate_axes = dict(_current_toolhead), _plate_axes_payload()
        outputs = live_output_values(_live_axes)
    else:
        # Klipper sends nothing while it isn't ready, and before it has said
        # anything nothing is known: fail closed (#258, #303).
        toolhead = {**_current_toolhead, "homed_axes": ""}
        plate_axes = {"positions": {}, "homed": {}, "plunger_homed": False}
    return {
        **_current_run.model_dump(),
        "toolhead": toolhead,
        "plate_axes": plate_axes,
        "outputs": outputs,
        "config_locked": _config_locked,
        "homing_invalidated": _homing_invalidated,
        "tapd_connected": _control_client is not None
        and _control_client.is_connected(),
    }


async def _broadcast_status() -> None:
    """Push the current run status to every connected browser."""
    payload = _status_payload()
    stale: list[WebSocket] = []
    # Snapshot: status_ws's finally-block can discard from _ws_clients
    # concurrently (e.g. a browser disconnecting mid-broadcast), which would
    # otherwise raise "Set changed size during iteration" here.
    for ws in list(_ws_clients):
        try:
            await ws.send_json(payload)
        except Exception:
            stale.append(ws)
    for ws in stale:
        _ws_clients.discard(ws)
