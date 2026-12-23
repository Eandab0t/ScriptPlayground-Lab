"""ScriptPlayground server: a local web playground for Discord bot UI code.

    python main.py [--port 8741]

Serves static/index.html, keeps sessions in memory (no persistence), and
streams timeline update nudges to the browser over a websocket. Run `python main.py --help`
for options.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import runpy
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import discord
from aiohttp import ClientError, ClientSession, ClientTimeout, web
from aiohttp.web_log import AccessLogger

import bot_runtime
import bot_worker
import bridge
import env_discovery


def _loopback_host(netloc: str) -> bool:
    """True for 127.0.0.1 / localhost / ::1, with or without a port."""
    if netloc.startswith("["):  # [::1]:8741
        host = netloc[1:netloc.index("]")]
    elif netloc.count(":") == 1:  # 127.0.0.1:8741
        host = netloc.split(":", 1)[0]
    else:
        host = netloc  # bare hostname or bare IPv6
    return host in ("127.0.0.1", "localhost", "::1")


@web.middleware
class _LocalOriginGuard:
    """Refuse browser requests that did not come from the local UI.

    The server executes Python on POST /run, so a drive-by webpage (CSRF) or a
    DNS-rebinding request must not be able to reach it. Browsers attach an
    Origin header to cross-site POSTs and to WebSocket upgrades, and DNS
    rebinding shows up as a non-loopback Host. Local tools (curl, tests, the
    launcher) send no Origin and are unaffected.
    """

    async def __call__(self, request: web.Request, handler) -> web.Response:
        protected = request.method in {"POST", "PUT", "DELETE"} or (
            request.method == "GET" and request.path.endswith("/ws")
        )
        if protected:
            if not _loopback_host(request.host):
                return web.Response(status=403, text="ScriptPlayground only accepts loopback requests")
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                return web.Response(status=403, text="Cross-origin request refused")
        return await handler(request)


from playground import (
    Session,
    _member_before_snapshot,
    dispatch_click,
    dispatch_command,
    dispatch_event,
    dispatch_message,
    dispatch_submit,
    reload_script,
    run_scenario,
    run_script,
    validate_scenario,
)
from playground import (
    state as _pg_state,
)
from project_state import validate_project


def state(session: Session) -> dict:
    """Project (worker) sessions render the worker's latest state snapshot."""
    cached = getattr(session, "_project_state", None)
    if cached is not None:
        snapshot = dict(cached)
        snapshot["sid"] = session.sid
        snapshot["revision"] = getattr(session, "_project_seq", 0)
        return snapshot
    return _pg_state(session)

log = logging.getLogger("playground")
_MODULE_DIR = Path(__file__).resolve().parent
STATIC_DIR = _MODULE_DIR / "static"
EMBEDER_DIR = _MODULE_DIR / "embeder"
DATA_DIR = _MODULE_DIR
SCRIPTS_DIR = _MODULE_DIR / "scripts"
WORKSPACES_DIR = _MODULE_DIR / "bots"
_DESIGNS_SUBDIR = "designs"
_SCENARIOS_SUBDIR = "scenarios"
_MAIN_SCRIPT = "demo"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_ -]{1,50}$")


def _write_text_atomic(path: Path, text: str) -> None:
    """Temp file + fsync + rename so a partial file is never exposed.

    os.fsync() flushes file contents to disk (Windows: _commit) before the
    rename, improving save durability. The rename itself is atomic, but
    complete power-loss durability of the filesystem rename is not guaranteed.
    """
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)

# How long a hosted project may take to boot before the worker is killed.
_PROJECT_BOOT_SECONDS = 90
_OAUTH_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
_OAUTH_TOKEN_URL = "https://discord.com/api/oauth2/token"
_OAUTH_USER_URL = "https://discord.com/api/users/@me"
_AUTH_COOKIE = "scriptplayground_auth"
_OAUTH_STATE_COOKIE = "scriptplayground_oauth_state"
_OAUTH_STATE_TTL = 600
_DESKTOP_CLOSE_GRACE = 5.0
_DESKTOP_POLL_INTERVAL = 2.0
_AUTO_SHUTDOWN = "scriptplayground_auto_shutdown"
_DATA_DIR_KEY = "scriptplayground_data_dir"
_DESKTOP_SHUTDOWN_REQUESTED = "scriptplayground_shutdown_requested"


def _server_status(host: str, port: int) -> bool | None:
    """Return True for ScriptPlayground, False for another listener, None if free."""
    import http.client
    import socket

    try:
        sock = socket.create_connection((host, port), timeout=0.4)
    except OSError:
        return None

    connection = http.client.HTTPConnection(host, port, timeout=0.4)
    connection.sock = sock
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        payload = json.loads(response.read())
        return (
            response.status == 200
            and isinstance(payload, dict)
            and payload.get("application") == "ScriptPlayground"
        )
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


_DESKTOP_CLIENT_CONNECTED = "scriptplayground_client_connected"
_DESKTOP_LAST_CLIENT_DISCONNECT = "scriptplayground_last_client_disconnect"
_DESKTOP_SHUTDOWN_WATCHER = "scriptplayground_shutdown_watcher"


def data_directory() -> Path:
    """Return writable data in dev mode or the OS user-data path when frozen."""
    override = os.getenv("SCRIPTPLAYGROUND_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if not getattr(sys, "frozen", False):
        return _MODULE_DIR
    if sys.platform == "win32":
        base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    path = base / "ScriptPlayground"
    path.mkdir(parents=True, exist_ok=True)
    return path


def configure_data_directory(path: Path | None = None) -> Path:
    """Point writable libraries at a data root and return that root."""
    global DATA_DIR, SCRIPTS_DIR, WORKSPACES_DIR
    DATA_DIR = (path if path is not None else data_directory()).expanduser().resolve()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if DATA_DIR == _MODULE_DIR:
        SCRIPTS_DIR = _MODULE_DIR / "scripts"
        WORKSPACES_DIR = _MODULE_DIR / "bots"
    else:
        SCRIPTS_DIR = DATA_DIR / "scripts"
        WORKSPACES_DIR = DATA_DIR / "bots"
    return DATA_DIR


def _scenarios_dir() -> Path:
    return SCRIPTS_DIR / _SCENARIOS_SUBDIR if DATA_DIR == _MODULE_DIR else DATA_DIR / _SCENARIOS_SUBDIR


def _designs_dir() -> Path:
    return SCRIPTS_DIR / _DESIGNS_SUBDIR if DATA_DIR == _MODULE_DIR else DATA_DIR / _DESIGNS_SUBDIR


def _script_path(name: str) -> Path:
    if not _SAFE_NAME.match(name):
        raise web.HTTPBadRequest(text="invalid script name")
    return SCRIPTS_DIR / f"{name}.py"


def _scenario_path(name: str) -> Path:
    if not _SAFE_NAME.match(name):
        raise web.HTTPBadRequest(text="invalid scenario name")
    return _scenarios_dir() / f"{name}.scenario.json"


def bootstrap_default_scripts() -> None:
    """Seed bundled scripts, scenarios, and designs on a fresh data directory."""
    bundled = _MODULE_DIR / "scripts"
    if DATA_DIR == _MODULE_DIR:
        return
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    _scenarios_dir().mkdir(parents=True, exist_ok=True)
    _designs_dir().mkdir(parents=True, exist_ok=True)
    for source in bundled.glob("*.py"):
        target = SCRIPTS_DIR / source.name
        if not target.exists():
            shutil.copy2(source, target)
    for source_dir, target_dir in (
        (bundled / _SCENARIOS_SUBDIR, _scenarios_dir()),
        (bundled / _DESIGNS_SUBDIR, _designs_dir()),
    ):
        if source_dir.is_dir():
            for source in source_dir.iterdir():
                target = target_dir / source.name
                if source.is_file() and not target.exists():
                    shutil.copy2(source, target)


SESSIONS: dict[str, Session] = {}
RUNTIMES: dict[str, bot_runtime.ProjectRuntime | bot_runtime.NodeProjectRuntime] = {}  # sid -> booted runtime
WS_CLIENTS: dict[str, set[web.WebSocketResponse]] = {}
OAUTH_STATES: dict[str, float] = {}
AUTH_SESSIONS: dict[str, dict[str, str | None]] = {}
# sid -> {"path": Path, "mtime": int} for the workspace file a session last ran
# via /run-file; the mtime poller live-reloads it when the file changes on disk.
WORKSPACE_WATCHERS: dict[str, dict] = {}
_WORKSPACE_WATCH_INTERVAL = 0.5
_WORKSPACE_WATCH_TASK: asyncio.Task | None = None


def _session_project_lock(session: Session) -> asyncio.Lock:
    lock = getattr(session, "_project_operation_lock", None)
    if lock is None:
        lock = session._project_operation_lock = asyncio.Lock()
    return lock


def _oauth_config() -> dict[str, str] | None:
    values = {name: os.getenv(name, "").strip() for name in (
        "DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "DISCORD_REDIRECT_URI"
    )}
    return values if all(values.values()) else None


def _auth_user(request: web.Request) -> dict[str, str | None] | None:
    return AUTH_SESSIONS.get(request.cookies.get(_AUTH_COOKIE))


async def _oauth_request(method: str, url: str, **kwargs) -> tuple[int, dict]:
    async with ClientSession(timeout=ClientTimeout(total=10)) as client, client.request(method, url, **kwargs) as response:
        try:
            payload = await response.json(content_type=None)
        except (TypeError, ValueError):
            payload = {}
        return response.status, payload if isinstance(payload, dict) else {}


def _oauth_state() -> str:
    now = time.monotonic()
    for value, created in list(OAUTH_STATES.items()):
        if now - created > _OAUTH_STATE_TTL:
            OAUTH_STATES.pop(value, None)
    value = secrets.token_urlsafe(32)
    OAUTH_STATES[value] = now
    return value


def _auth_error(message: str, status: int) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


class _AccessLogger(AccessLogger):
    """Keep OAuth callback credentials out of request-target access logs."""

    def __init__(self, logger, log_format=AccessLogger.LOG_FORMAT):
        super().__init__(logger, log_format)
        self._methods = [
            (key, self._format_r if key == "first_request_line" else method)
            for key, method in self._methods
        ]

    @staticmethod
    def _format_r(request, response, request_time):
        if request is not None and request.path == "/auth/discord/callback":
            return f"{request.method} {request.path} HTTP/{request.version.major}.{request.version.minor}"
        return AccessLogger._format_r(request, response, request_time)


def _get_session(request: web.Request) -> Session:
    sid = request.match_info["sid"]
    if sid not in SESSIONS:
        raise web.HTTPNotFound(text="unknown session")
    return SESSIONS[sid]


async def _sse_broadcast(sid: str, payload: dict) -> None:
    dead = []
    for ws in tuple(WS_CLIENTS.get(sid, ())):
        try:
            await ws.send_str(json.dumps(payload))
        except (ConnectionResetError, RuntimeError, web.WebSocketError):
            dead.append(ws)
    clients = WS_CLIENTS.get(sid, set())
    for ws in dead:
        clients.discard(ws)


def _bump(sid: str) -> None:
    """Nudge every open browser tab for this session (schedule on our loop)."""
    loop = getattr(_bump, "_loop", None)
    if loop is not None and loop.is_running():
        asyncio.run_coroutine_threadsafe(_sse_broadcast(sid, {"type": "update"}), loop)


_PENDING_EVENT_TASKS: set[asyncio.Task] = set()


def _notify_event(session: Session, kind: str, payload: dict) -> None:
    """Fire-and-notify: dispatch a gateway event without delaying the response.

    Management mutations (join/leave/roles/channels) return instantly; the
    handler's effects reach the browser through the normal _bump/WS channel.
    User code still runs only on the session runner via runner.gate. Tasks are
    pinned in a module set so they are not garbage-collected mid-await.
    """

    async def _run() -> None:
        await dispatch_event(session, kind, payload)
        _bump(session.sid)

    task = asyncio.create_task(_run())
    _PENDING_EVENT_TASKS.add(task)
    task.add_done_callback(_PENDING_EVENT_TASKS.discard)


async def index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"application": "ScriptPlayground", "status": "ok"})


def _app_version() -> str:
    """Packaged runs get the version from the Electron shell; dev reads package.json."""
    override = os.environ.get("SCRIPTPLAYGROUND_APP_VERSION")
    if override:
        return override
    try:
        return json.loads((_MODULE_DIR / "package.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return "0.0.0-dev"


APP_VERSION = _app_version()
_RELEASES_API = "https://api.github.com/repos/Eandab0t/ScriptPlayground-Lab/releases/latest"


def _embeder_version() -> str:
    try:
        fields = dict(line.split(": ", 1) for line in
                      (EMBEDER_DIR / "VENDORED_FROM.txt").read_text(encoding="utf-8").splitlines()
                      if ": " in line)
        return f"commit {fields.get('commit', '?')[:8]} ({fields.get('vended_at', '?')[:10]})"
    except (OSError, ValueError):
        return "unknown"


def _parse_tag_version(tag: str) -> tuple | None:
    """'v1.2.3-rc4' -> (1, 2, 3, -2, 4); a release beats its own pre-releases."""
    body = tag.lstrip("vV")
    numbers, _, suffix = body.partition("-")
    parts = numbers.split(".")
    if not all(part.isdigit() for part in parts) or not 1 <= len(parts) <= 3:
        return None
    release = tuple(int(part) for part in parts) + (0,) * (3 - len(parts))
    if not suffix:
        return release + (0, 0)
    digits = "".join(char for char in suffix if char.isdigit()) or "0"
    return release + (-1, int(digits))


def _update_available(latest_tag: str, current: str) -> bool:
    latest, current_parsed = _parse_tag_version(latest_tag), _parse_tag_version(current)
    return latest is not None and (current_parsed is None or latest > current_parsed)


async def app_updates(request: web.Request) -> web.Response:
    """Bundled-resource versions, plus an on-demand GitHub release check."""
    payload = {
        "app_version": APP_VERSION,
        "checked": False,
        "latest": None,
        "resources": [
            {"name": "discord.py (bundled in packaged app)", "version": discord.__version__,
             "updated_via": "application release"},
            {"name": "Compatibility Surface", "version": "v1 (frozen)",
             "updated_via": "application release"},
            {"name": "DiscordEmbeder (vendored)", "version": _embeder_version(),
             "updated_via": "scripts/vendor_embeder.py"},
            {"name": "Script library", "version": f"{len(list(SCRIPTS_DIR.glob('*.py')))} bundled scripts",
             "updated_via": "user data; seeded on first launch"},
        ],
    }
    if request.query.get("check") == "1":
        payload["checked"] = True
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session, session.get(
                _RELEASES_API, headers={"Accept": "application/vnd.github+json"}
            ) as response:
                release = await response.json()
            tag = str(release.get("tag_name") or "")
            payload["latest"] = {
                "tag": tag,
                "url": release.get("html_url"),
                "update_available": _update_available(tag, APP_VERSION),
            }
        except (ClientError, OSError, ValueError) as error:
            payload["latest"] = {"error": f"update check failed: {type(error).__name__}"}
    return web.json_response(payload)


async def create_session(_request: web.Request) -> web.Response:
    sid = secrets.token_hex(8)
    SESSIONS[sid] = Session(sid)
    WS_CLIENTS.setdefault(sid, set())
    main_script = SCRIPTS_DIR / f"{_MAIN_SCRIPT}.py"
    example = main_script.read_text(encoding="utf-8") if main_script.exists() else ""
    return web.json_response({"sid": sid, "example": example, "state": state(SESSIONS[sid])})


async def auth_status(request: web.Request) -> web.Response:
    user = _auth_user(request)
    return web.json_response({
        "configured": _oauth_config() is not None,
        "authenticated": user is not None,
        "user": user,
    })


async def discord_login(request: web.Request) -> web.Response:
    config = _oauth_config()
    if config is None:
        return _auth_error("Discord sign-in is not configured; continue in offline mode.", 503)
    state_value = _oauth_state()
    query = urlencode({
        "client_id": config["DISCORD_CLIENT_ID"],
        "redirect_uri": config["DISCORD_REDIRECT_URI"],
        "response_type": "code",
        "scope": "identify",
        "state": state_value,
    })
    response = web.HTTPFound(f"{_OAUTH_AUTHORIZE_URL}?{query}")
    response.set_cookie(
        _OAUTH_STATE_COOKIE, state_value, path="/", httponly=True,
        samesite="Lax", secure=request.secure, max_age=_OAUTH_STATE_TTL,
    )
    return response


async def discord_callback(request: web.Request) -> web.Response:
    config = _oauth_config()
    if config is None:
        return _auth_error("Discord sign-in is not configured; continue in offline mode.", 503)
    state_value = request.query.get("state", "")
    created = OAUTH_STATES.pop(state_value, None)
    cookie_state = request.cookies.get(_OAUTH_STATE_COOKIE, "")
    if (
        created is None
        or time.monotonic() - created > _OAUTH_STATE_TTL
        or not hmac.compare_digest(state_value.encode("utf-8"), cookie_state.encode("utf-8"))
    ):
        return _auth_error("Discord sign-in could not be verified. Please try again.", 400)
    if request.query.get("error"):
        return _auth_error("Discord authorization was not completed.", 400)
    code = request.query.get("code", "")
    if not code:
        return _auth_error("Discord did not return an authorization code.", 400)
    try:
        token_status, token = await _oauth_request(
            "POST",
            _OAUTH_TOKEN_URL,
            data={
                "client_id": config["DISCORD_CLIENT_ID"],
                "client_secret": config["DISCORD_CLIENT_SECRET"],
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config["DISCORD_REDIRECT_URI"],
            },
            headers={"Accept": "application/json"},
        )
        access_token = token.get("access_token")
        if token_status != 200 or not isinstance(access_token, str) or not access_token:
            return _auth_error("Discord sign-in could not exchange the authorization code.", 502)
        user_status, user = await _oauth_request(
            "GET", _OAUTH_USER_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
    except (ClientError, OSError, asyncio.TimeoutError):
        return _auth_error("Discord sign-in is temporarily unavailable.", 502)
    if user_status != 200 or not user.get("id") or not user.get("username"):
        return _auth_error("Discord sign-in could not retrieve your identity.", 502)
    identity = {
        "id": str(user["id"]),
        "username": str(user["username"]),
        "global_name": user.get("global_name"),
        "avatar": user.get("avatar"),
    }
    auth_id = secrets.token_urlsafe(32)
    AUTH_SESSIONS[auth_id] = identity
    response = web.HTTPFound("/")
    response.set_cookie(
        _AUTH_COOKIE, auth_id, path="/", httponly=True, samesite="Lax",
        secure=request.secure,
    )
    response.del_cookie(_OAUTH_STATE_COOKIE, path="/")
    return response


async def logout(request: web.Request) -> web.Response:
    auth_id = request.cookies.get(_AUTH_COOKIE)
    if auth_id:
        AUTH_SESSIONS.pop(auth_id, None)
    response = web.HTTPFound("/")
    response.del_cookie(_AUTH_COOKIE, path="/")
    return response


_HIDDEN_SCRIPTS = {"vendor_embeder"}


def _workspace_dir(workspace: str) -> Path:
    if not _SAFE_NAME.fullmatch(workspace):
        raise web.HTTPBadRequest(text="invalid workspace")
    workspaces_root = WORKSPACES_DIR.resolve()
    root = (workspaces_root / workspace).resolve()
    if not root.is_relative_to(workspaces_root):
        raise web.HTTPBadRequest(text="invalid workspace")
    if not root.is_dir():
        raise web.HTTPNotFound(text="workspace not found")
    return root


_WORKSPACE_TEXT_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".json", ".txt", ".md",
                            ".yaml", ".yml", ".toml", ".cfg", ".ini", ".example"}


def _workspace_file(workspace: str, filename: str = "bot.py") -> Path:
    relative = Path(filename)
    parts = filename.split("/")
    if (not filename or "\\" in filename or ":" in filename or relative.is_absolute()
            or (relative.suffix.lower() not in _WORKSPACE_TEXT_SUFFIXES
                and not relative.name.startswith(".env"))
            or any(part in {"", ".", ".."} for part in parts)):
        raise web.HTTPBadRequest(text="invalid workspace file")
    root = _workspace_dir(workspace)
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise web.HTTPBadRequest(text="invalid workspace file")
    return path


def _workspace_python_files(folder: Path) -> list[str]:
    root = folder.resolve()
    skipped = {"__pycache__", ".git", "node_modules", ".venv", "venv", "browser-profile", "backups"}
    files = []
    seen = set()
    for pattern in ("*.py", "*.js", "*.mjs", "*.cjs", "*.json"):
        for path in folder.rglob(pattern):
            relative = path.relative_to(folder)
            if (skipped.intersection(relative.parts) or any(part.startswith(".") for part in relative.parts)
                    or not path.is_file() or not path.resolve().is_relative_to(root)):
                continue
            key = relative.as_posix()
            if key not in seen:
                seen.add(key)
                files.append(key)
    return sorted(files)


def _workspace_entry(folder: Path) -> Path | None:
    """The workspace's entry module: bot.py when it exists, else None.

    A folder without bot.py keeps its current behavior (hosted project boot
    from Run; run-file stays available for main.py-style entries).
    """
    entry = folder / "bot.py"
    return entry if entry.is_file() else None


class _ProjectBootDeadline(Exception):
    """The server's boot deadline expired (distinct from a script TimeoutError)."""


class _ProjectShutdownPending(Exception):
    """A prior in-process project ignored cancellation and still owns the session."""


_BOT_MODE_PATTERNS = (
    re.compile(r"\b(?:commands\.Bot|discord\.Client)\s*\("),
    re.compile(r"\bclass\s+\w+\s*\(\s*(?:commands\.Bot|discord\.Client)\s*\)"),
    re.compile(r"\b(?:bot|client)\.run\s*\("),
)


def _looks_like_discord_bot(source: str) -> bool:
    """Discord Bot Mode: real discord.py construction/run, not playground helpers."""
    if "discord" not in source:
        return False
    return any(pattern.search(source) for pattern in _BOT_MODE_PATTERNS)


async def _boot_editor_bot(session: Session, code: str) -> dict:
    """Run editor buffer bot code in an ephemeral worker sandbox (Bot Mode)."""
    await _shutdown_runtime(session)
    session.restart()
    staging = Path(bot_runtime._SANDBOX_ROOT) / f"editor-{session.sid}-{secrets.token_hex(4)}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "bot.py").write_text(code, encoding="utf-8")
    try:
        return await _boot_workspace_project(session, staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def _shutdown_runtime(session: Session) -> None:
    old = RUNTIMES.pop(session.sid, None)
    if old is not None:
        await old.shutdown()
    session._project_state = None
    if bot_runtime.project_shutdown_pending(session):
        raise _ProjectShutdownPending("previous hosted project is still shutting down")


async def _boot_workspace_project(session: Session, folder: Path) -> dict:
    """Run the saved workspace entry point, never the editor buffer."""
    await _shutdown_runtime(session)
    session.restart()
    boot = asyncio.create_task(
        (bot_runtime.run_project if bot_runtime._is_node_project(folder)
         else bot_worker.run_worker_project)(session, folder,
                                             on_exception=lambda: _bump(session.sid))
    )

    async def cancel_boot() -> None:
        boot.cancel()
        done, _ = await asyncio.wait({boot}, timeout=0.75)
        if done:
            try:
                runtime = boot.result()
            except BaseException:  # noqa: BLE001 - cancellation/failure is already reported
                return
            await runtime.shutdown()

    deadline = asyncio.get_running_loop().time() + _PROJECT_BOOT_SECONDS
    try:
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                await cancel_boot()
                raise _ProjectBootDeadline
            done, _ = await asyncio.wait({boot}, timeout=remaining)
            if not done and not boot.done():
                await cancel_boot()
                raise _ProjectBootDeadline
            runtime = boot.result()
            break
    except asyncio.CancelledError:
        await cancel_boot()
        raise
    RUNTIMES[session.sid] = runtime
    _bump(session.sid)
    return {"ok": True, "mode": "project", "status": runtime.status(), "last_run": session.last_run}


async def workspace_environment(request: web.Request) -> web.Response:
    """Configuration discovery for a workspace's dotenv files (values redacted)."""
    folder = _workspace_dir(request.match_info["workspace"])
    return web.json_response(env_discovery.discover(folder))


async def list_workspaces(_request: web.Request) -> web.Response:
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    root = WORKSPACES_DIR.resolve()
    workspaces = []
    for folder in sorted(WORKSPACES_DIR.iterdir()):
        if (not _SAFE_NAME.fullmatch(folder.name) or not folder.is_dir()
                or folder.name.startswith(".") or not folder.resolve().is_relative_to(root)):
            continue
        workspaces.append({"name": folder.name, "files": _workspace_python_files(folder)})
    return web.json_response({"workspaces": workspaces})


async def get_workspace_file(request: web.Request) -> web.Response:
    filename = request.match_info["filename"]
    path = _workspace_file(request.match_info["workspace"], filename)
    if not path.is_file():
        raise web.HTTPNotFound(text="workspace file not found")
    return web.json_response({"name": filename, "code": path.read_text(encoding="utf-8")})


async def save_workspace_file(request: web.Request) -> web.Response:
    filename = request.match_info["filename"]
    path = _workspace_file(request.match_info["workspace"], filename)
    body = await request.json()
    code = body.get("code") or ""
    if not code.strip():
        return web.json_response({"ok": False, "error": "Refusing to save empty code."}, status=400)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, code)
    return web.json_response({"ok": True, "name": filename})


async def list_scripts(_request: web.Request) -> web.Response:
    files = sorted(f for f in SCRIPTS_DIR.glob("*.py") if f.stem not in _HIDDEN_SCRIPTS) \
        if SCRIPTS_DIR.exists() else []
    scripts = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        description = first.strip('"\'')[:100] if first.startswith('"') else ""
        scripts.append({"name": f.stem, "description": description, "main": f.stem == _MAIN_SCRIPT})
    return web.json_response({"scripts": scripts})


async def get_script(request: web.Request) -> web.Response:
    path = _script_path(request.match_info["name"])
    if not path.exists():
        raise web.HTTPNotFound(text="no such script")
    return web.json_response({"name": path.stem, "code": path.read_text(encoding="utf-8")})


async def test_scripts(_request: web.Request) -> web.Response:
    files = sorted(f for f in SCRIPTS_DIR.glob("*.py") if f.stem not in _HIDDEN_SCRIPTS) \
        if SCRIPTS_DIR.exists() else []
    async def run_file(path: Path) -> dict:
        session = Session(path.stem)
        try:
            result = await run_script(session, path.read_text(encoding="utf-8"), script_file=path)
            return {"name": path.stem, "ok": result["ok"], "ms": result["ms"],
                    "messages": len(session.order),
                    "error": next((event["text"] for event in reversed(session.events)
                                   if event.get("cls") == "error"), None)}
        finally:
            session.close()
    return web.json_response({"reports": await asyncio.gather(*(run_file(path) for path in files))})


async def save_script(request: web.Request) -> web.Response:
    body = await request.json()
    name = (body.get("name") or "").strip()
    code = body.get("code") or ""
    if not _SAFE_NAME.match(name):
        return web.json_response(
            {"ok": False, "error": "Name: letters, numbers, spaces, dashes, underscores (max 50)."},
            status=400,
        )
    if not code.strip():
        return web.json_response({"ok": False, "error": "Refusing to save an empty script."}, status=400)
    path = SCRIPTS_DIR / f"{name}.py"
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, code)
    return web.json_response({"ok": True, "name": name, "existed": existed})


async def delete_script(request: web.Request) -> web.Response:
    path = _script_path(request.match_info["name"])
    if path.exists():
        path.unlink()
    return web.json_response({"ok": True})


async def list_scenarios(_request: web.Request) -> web.Response:
    directory = _scenarios_dir()
    directory.mkdir(parents=True, exist_ok=True)
    scenarios = []
    for path in sorted(directory.glob("*.scenario.json")):
        try:
            scenario = validate_scenario(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            continue
        scenarios.append({"name": scenario["name"], "steps": len(scenario["steps"])})
    return web.json_response({"scenarios": scenarios})


async def get_scenario(request: web.Request) -> web.Response:
    path = _scenario_path(request.match_info["name"])
    if not path.is_file():
        raise web.HTTPNotFound(text="no such scenario")
    try:
        scenario = validate_scenario(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise web.HTTPBadRequest(text=f"invalid scenario: {error}") from error
    return web.json_response(scenario)


async def save_scenario(request: web.Request) -> web.Response:
    body = await request.json()
    try:
        scenario = validate_scenario(body.get("scenario", body))
    except (TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    path = _scenario_path(scenario["name"])
    existed = path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(path, json.dumps(scenario, indent=2) + "\n")
    return web.json_response({"ok": True, "name": scenario["name"], "existed": existed})


async def run_scenario_route(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    try:
        result = await run_scenario(session, body.get("scenario", body), runtime=_runtime(session))
    except (TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _bump(session.sid)
    return web.json_response({**result, "state": state(session)})


def _design_path(name: str) -> Path:
    if not _SAFE_NAME.match(name):
        raise web.HTTPBadRequest(text="invalid design name")
    return _designs_dir() / f"{name}.discordv2proj.json"


_FLOW_TYPES = {"slash_command", "button_interaction", "send_message", "send_design",
               "check_condition", "reply", "log"}
_FLOW_TRIGGERS = {"slash_command", "button_interaction"}


def _flows_dir() -> Path:
    path = DATA_DIR / "flows" if DATA_DIR != _MODULE_DIR else SCRIPTS_DIR / "flows"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _flow_path(name: str) -> Path:
    if not _SAFE_NAME.fullmatch(name):
        raise web.HTTPBadRequest(text="invalid flow name")
    return _flows_dir() / f"{name}.flow.json"


def _validate_flow(flow: object) -> dict:
    if not isinstance(flow, dict) or flow.get("version") != 1:
        raise ValueError("flow version must be 1")
    nodes = flow.get("nodes")
    edges = flow.get("edges")
    if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
        raise ValueError("flow needs nodes and edges arrays")
    ids = set()
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            raise TypeError("every node needs a string id")
        if node["id"] in ids:
            raise ValueError(f"duplicate node id: {node['id']}")
        if node.get("type") not in _FLOW_TYPES:
            raise ValueError(f"unsupported node type: {node.get('type')}")
        if not isinstance(node.get("config", {}), dict):
            raise TypeError(f"{node['id']}.config must be an object")
        ids.add(node["id"])
    triggers = [node for node in nodes if node["type"] in _FLOW_TRIGGERS]
    if len(triggers) != 1:
        raise ValueError("flow needs exactly one trigger node")
    if triggers[0]["type"] != "button_interaction" and any(
            node["type"] == "check_condition" for node in nodes):
        raise ValueError("check_condition needs a button_interaction trigger")
    for node in nodes:
        if (node["type"] == "send_design"
                and not str(node.get("config", {}).get("design") or "").strip()):
            raise ValueError(f"{node['id']}: send_design needs a design")
    for edge in edges:
        if (not isinstance(edge, dict) or edge.get("source") not in ids
                or edge.get("target") not in ids):
            raise ValueError("flow edge references an unknown node")
        if edge.get("when") not in (None, "", "true", "false"):
            raise ValueError("flow edge when must be true or false")
    if any(edge.get("source") == edge.get("target") for edge in edges):
        raise ValueError("flow cannot connect a node to itself")
    if len({(edge.get("source"), edge.get("target"), edge.get("when", "")) for edge in edges}) != len(edges):
        raise ValueError("flow contains duplicate connections")
    return {"version": 1, "name": str(flow.get("name") or "flow"),
            "nodes": nodes, "edges": edges}


def _flow_python(flow: dict) -> str:
    trigger = next(node for node in flow["nodes"] if node["type"] in _FLOW_TRIGGERS)
    outgoing = {}
    for edge in flow["edges"]:
        outgoing.setdefault(edge["source"], []).append(edge)
    node_by_id = {node["id"]: node for node in flow["nodes"]}
    design_functions: dict[str, str] = {}
    design_blocks: list[str] = []
    for node in flow["nodes"]:
        if node["type"] != "send_design":
            continue
        design_name = str(node["config"].get("design") or "").strip()
        if not design_name:
            raise ValueError(f"{node['id']}: send_design needs a design")
        if design_name in design_functions:
            continue
        design_path = _design_path(design_name)
        if not design_path.is_file():
            raise ValueError(f"missing design reference: {design_name}")
        design = validate_project(json.loads(design_path.read_text(encoding="utf-8")))
        design_source = bridge.design_to_code(design)
        block = design_source[design_source.index("def build_view()"):design_source.index("\n\nasync def main():")]
        func_name = "build_view" if not design_blocks else f"build_view_{len(design_blocks) + 1}"
        if func_name != "build_view":
            block = block.replace("def build_view(", f"def {func_name}(", 1)
        design_functions[design_name] = func_name
        design_blocks.append(block)
    lines = ["import discord", "from discord import app_commands"]
    if design_blocks:
        lines.append("from discord import ui")
    else:
        lines.append("from discord.ext import commands")
    lines.extend(["", ""])
    for block in design_blocks:
        lines.extend([block, ""])

    def emit_message(indent: str, args: str) -> None:
        # One initial response per interaction; later actions use followups.
        lines.append(f"{indent}if not responded:")
        lines.append(f"{indent}    await interaction.response.send_message({args})")
        lines.append(f"{indent}    responded = True")
        lines.append(f"{indent}else:")
        lines.append(f"{indent}    await interaction.followup.send({args})")

    def emit_path(node_id: str, indent: str, visited: set[str]) -> None:
        if node_id in visited:
            lines.append(f"{indent}# skipped repeated node: {node_id}")
            lines.append(f"{indent}pass")
            return
        node = node_by_id[node_id]
        next_visited = visited | {node_id}
        config = node["config"]
        if node["type"] in _FLOW_TRIGGERS:
            for edge in outgoing.get(node_id, []):
                emit_path(edge["target"], indent, next_visited)
            return
        if node["type"] in {"send_message", "reply"}:
            emit_message(indent, repr(str(config.get("content") or "Reply from flow")))
        elif node["type"] == "send_design":
            design_name = str(config.get("design") or "").strip()
            lines.append(f"{indent}# design: {design_name}")
            emit_message(indent, f"view={design_functions[design_name]}()")
        elif node["type"] == "log":
            lines.append(f"{indent}print({str(config.get('message') or node_id)!r})")
        elif node["type"] == "check_condition":
            condition = json.dumps(str(config.get("equals") or ""))
            lines.append(f"{indent}if custom_id == {condition}:")
            true_edges = [edge for edge in outgoing.get(node_id, []) if edge.get("when", "true") == "true"]
            false_edges = [edge for edge in outgoing.get(node_id, []) if edge.get("when", "false") == "false"]
            if not true_edges:
                lines.append(f"{indent}    pass")
            for edge in true_edges:
                emit_path(edge["target"], indent + "    ", next_visited)
            if false_edges:
                lines.append(f"{indent}else:")
                for edge in false_edges:
                    emit_path(edge["target"], indent + "    ", next_visited)
            return
        for edge in outgoing.get(node_id, []):
            emit_path(edge["target"], indent, next_visited)

    if trigger["type"] == "slash_command":
        name = str(trigger["config"].get("name") or "flow").strip().lower().replace(" ", "-")
        description = str(trigger["config"].get("description") or "Generated flow")
        lines.extend(["from discord.ext import commands",
                      "intents = discord.Intents.default()",
                      "bot = commands.Bot(command_prefix='!', intents=intents)",
                      f"@bot.tree.command(name={name!r}, description={description!r})",
                      "async def flow_command(interaction: discord.Interaction):",
                      "    responded = False"])
        emit_path(trigger["id"], "    ", set())
        if not any("await interaction" in line for line in lines):
            lines.append("    await interaction.response.send_message('Flow has no actions yet.')")
        lines.extend(["", "async def main():",
                      "    async with bot:",
                      "        await bot.start('offline-simulated-token')"])
    else:
        custom_id = str(trigger["config"].get("custom_id") or "ticket:create")
        lines.extend(["async def on_click(interaction, custom_id, values):",
                      f"    if custom_id != {custom_id!r}:",
                      "        return",
                      "    responded = False"])
        emit_path(trigger["id"], "    ", set())
        if not any("await interaction" in line for line in lines):
            lines.append("    await interaction.response.send_message('Flow has no actions yet.')")
    return "\n".join(lines)


async def embeder_page(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(EMBEDER_DIR / "index.html")


async def embeder_info(_request: web.Request) -> web.Response:
    marker = EMBEDER_DIR / "VENDORED_FROM.txt"
    if not marker.exists():
        return web.json_response({"ok": False, "error": "vendor provenance is unavailable"}, status=404)
    return web.json_response({"ok": True, "provenance": marker.read_text(encoding="utf-8")})


async def bridge_design_to_code(request: web.Request) -> web.Response:
    body = await request.json()
    try:
        code = bridge.design_to_code(body.get("design"))
    except (TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    name = (body.get("save") or "").strip()
    if name:
        if not _SAFE_NAME.match(name):
            return web.json_response({"ok": False, "error": "invalid save name"}, status=400)
        _write_text_atomic(_design_path(name), json.dumps(body["design"], indent=2))
    return web.json_response({"ok": True, "code": code})


async def save_design(request: web.Request) -> web.Response:
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        return web.json_response({"ok": False, "error": "design name is required"}, status=400)
    try:
        design = validate_project(body.get("design"))
        _write_text_atomic(_design_path(name), json.dumps(design, indent=2))
    except (TypeError, ValueError, web.HTTPBadRequest) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    return web.json_response({"ok": True, "name": name})


async def list_designs(_request: web.Request) -> web.Response:
    designs = []
    for path in sorted(_designs_dir().glob("*.discordv2proj.json")):
        try:
            data = validate_project(json.loads(path.read_text(encoding="utf-8")))
            meta = data.get("metadata") or {}
            name = path.name.removesuffix(".discordv2proj.json")
            designs.append({"name": name, "project": meta.get("name") or name,
                            "updatedAt": meta.get("updatedAt") or ""})
        except (OSError, TypeError, ValueError):
            continue
    return web.json_response({"designs": designs})


async def get_design(request: web.Request) -> web.Response:
    path = _design_path(request.match_info["name"])
    if not path.is_file():
        raise web.HTTPNotFound(text="no such design")
    try:
        design = validate_project(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, TypeError, ValueError) as error:
        raise web.HTTPBadRequest(text=f"invalid project: {error}") from error
    return web.json_response(design)


async def list_flows(_request: web.Request) -> web.Response:
    flows = []
    for path in sorted(_flows_dir().glob("*.flow.json")):
        try:
            flow = _validate_flow(json.loads(path.read_text(encoding="utf-8")))
            flows.append({"name": path.name.removesuffix(".flow.json"),
                          "nodes": len(flow["nodes"])})
        except (OSError, TypeError, ValueError):
            continue
    return web.json_response({"flows": flows})


async def get_flow(request: web.Request) -> web.Response:
    path = _flow_path(request.match_info["name"])
    if not path.is_file():
        raise web.HTTPNotFound(text="no such flow")
    try:
        return web.json_response(_validate_flow(json.loads(path.read_text(encoding="utf-8"))))
    except (OSError, TypeError, ValueError) as error:
        raise web.HTTPBadRequest(text=f"invalid flow: {error}") from error


async def save_flow(request: web.Request) -> web.Response:
    body = await request.json()
    name = str(body.get("name") or "").strip()
    try:
        flow = _validate_flow(body.get("flow"))
        _write_text_atomic(_flow_path(name), json.dumps({**flow, "name": name}, indent=2))
    except (TypeError, ValueError, web.HTTPBadRequest) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    return web.json_response({"ok": True, "name": name})


async def generate_flow(request: web.Request) -> web.Response:
    try:
        return web.json_response({"ok": True, "code": _flow_python(_validate_flow((await request.json()).get("flow")))})
    except (TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)


async def get_state(request: web.Request) -> web.Response:
    return web.json_response(state(_get_session(request)))


async def set_user(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(request, "set_user", args=[int(body.get("user_id"))])
    if early is not None:
        return early
    try:
        session.set_user(int(body.get("user_id")))
    except (AttributeError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "unknown simulated user"}, status=400)
    _bump(session.sid)
    return web.json_response(state(session))


async def add_member(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "add_member", args=[body.get("username")],
        kwargs={key: body[key] for key in
                ("display_name", "bio", "avatar_url", "banner_url",
                 "accent_color", "status") if key in body},
        event="member_join")
    if early is not None:
        return early
    try:
        profile = {key: body[key] for key in ("display_name", "bio", "avatar_url", "banner_url",
                                               "accent_color", "status") if key in body}
        member = session.add_member(body.get("username"), profile)
        session.set_user(member.id)
    except (AttributeError, TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "member_join", {"user_id": member.id})
    _bump(session.sid)
    return web.json_response(state(session))


async def update_member_profile(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    target_id = int(request.match_info["user_id"])
    early = await _project_session_op(
        request, "update_member_profile", args=[target_id, body],
        kwargs={"event_user_id": target_id}, event="member_update")
    if early is not None:
        return early
    try:
        user_id = int(request.match_info["user_id"])
        before = _member_before_snapshot(session.guild.get_member(user_id)
                                         or session.guild.me)
        session.update_member_profile(user_id, body)
    except (AttributeError, TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    if before.display_name != session.guild.get_member(user_id).display_name:
        _notify_event(session, "member_update", {"user_id": user_id, "_before": before})
    _bump(session.sid)
    return web.json_response(state(session))


async def run_code(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    async with _session_project_lock(session):
        return await _run_code(session, body)


async def _run_code(session: Session, body: dict) -> web.Response:
    if bot_runtime.project_shutdown_pending(session):
        return web.json_response({"ok": False, "error": "previous hosted project is still shutting down"},
                                 status=503)
    workspace = (body.get("workspace") or "").strip()
    if workspace:
        # Run always boots the saved workspace entry point; editor text is intentionally ignored.
        try:
            folder = _workspace_dir(workspace)
        except (web.HTTPBadRequest, web.HTTPNotFound):
            return web.json_response({"ok": False, "error": f"unknown workspace {workspace!r}"}, status=404)
        entry = _workspace_entry(folder)
        if entry is not None and not _looks_like_discord_bot(
                entry.read_text(encoding="utf-8", errors="replace")):
            # Script Mode: playground-helper bot.py workspaces keep the mock
            # runtime; real discord.py bots fall through to the hosted boot.
            # A bot.py workspace runs through the playground runtime (imports,
            # cogs, cog slash commands); folders with a different entry
            # (main.py) keep the hosted-project boot below.
            _disarm_workspace_watch(session)  # editor-driven Run owns the runtime again
            code = body.get("code") or ""
            result = await run_script(session, code, workspace=workspace, workspace_root=folder,
                                      workspace_file=None)
            _bump(session.sid)
            payload = {**result, "mode": "workspace", "commands": session.commands}
            if not result.get("ok"):
                # Same failure contract as the two boot paths below: the caller
                # gets the exception summary and the diagnostics, not a bare
                # 200 with ok=false. Success keeps its 200 and full result.
                exception = (session.last_run or {}).get("exception") or {}
                summary = (f"{exception.get('type')}: {exception.get('message')}"
                           if exception.get("type") else str(result.get("error") or "run failed"))
                payload["error"] = summary
                payload["last_run"] = session.last_run or None
                return web.json_response(payload, status=500)
            return web.json_response(payload)
        try:
            return web.json_response(await _boot_workspace_project(session, folder))
        except _ProjectBootDeadline:
            _bump(session.sid)
            return web.json_response(
                {"ok": False, "error": f"project boot exceeded {_PROJECT_BOOT_SECONDS:g}s"},
                status=504)
        except _ProjectShutdownPending as error:
            return web.json_response({"ok": False, "error": str(error)}, status=503)
        except Exception as error:  # noqa: BLE001 - details were logged to the timeline
            last_run = session.last_run or {}
            exception = last_run.get("exception") or {}
            # worker boots report the ORIGINAL exception type (TimeoutError, SyntaxError, ...)
            summary = (f"{exception.get('type')}: {exception.get('message')}"
                       if exception.get("type") else f"{type(error).__name__}: {error}")
            return web.json_response({
                "ok": False, "error": summary, "last_run": last_run or None,
            }, status=500)
        finally:
            _disarm_workspace_watch(session)  # hosted projects dispatch through the runtime
    code = body.get("code") or ""
    if not code.strip():
        return web.json_response({"ok": False, "error": "Nothing to run — the editor is empty."}, status=400)
    if _looks_like_discord_bot(code):
        # Discord Bot Mode: run the editor buffer as a real bot in a worker.
        _disarm_workspace_watch(session)
        try:
            return web.json_response(await _boot_editor_bot(session, code))
        except _ProjectBootDeadline:
            _bump(session.sid)
            return web.json_response(
                {"ok": False, "error": f"project boot exceeded {_PROJECT_BOOT_SECONDS:g}s"},
                status=504)
        except _ProjectShutdownPending as error:
            return web.json_response({"ok": False, "error": str(error)}, status=503)
        except Exception as error:  # noqa: BLE001 - details were logged to the timeline
            last_run = session.last_run or {}
            exception = last_run.get("exception") or {}
            # worker boots report the ORIGINAL exception type (TimeoutError, SyntaxError, ...)
            summary = (f"{exception.get('type')}: {exception.get('message')}"
                       if exception.get("type") else f"{type(error).__name__}: {error}")
            return web.json_response({
                "ok": False, "error": summary, "last_run": last_run or None,
            }, status=500)
    _disarm_workspace_watch(session)  # editor-driven Run owns the runtime again
    # A standalone Run replaces whatever this session hosted: stop the bot and
    # drop its cached snapshot, or state() keeps serving the old bot's world.
    if session.sid in RUNTIMES or getattr(session, "_project_state", None) is not None:
        was_hosted = session.sid in RUNTIMES
        try:
            await _shutdown_runtime(session)
        except _ProjectShutdownPending as error:
            return web.json_response({"ok": False, "error": str(error)}, status=503)
        if was_hosted:
            session.log("🛑", "stopped the hosted bot — this Run uses the editor buffer instead")
    name = (body.get("name") or "").strip()
    script_file = _script_path(name) if name and _script_path(name).is_file() else None
    result = await run_script(session, code, script_file=script_file)
    _bump(session.sid)
    return web.json_response(result)


async def run_workspace_file(request: web.Request) -> web.Response:
    """Run the active editor buffer without saving or booting the whole project."""
    session = _get_session(request)
    body = await request.json()
    async with _session_project_lock(session):
        return await _run_workspace_file(session, body)


async def _run_workspace_file(session: Session, body: dict) -> web.Response:
    if bot_runtime.project_shutdown_pending(session):
        return web.json_response({"ok": False, "error": "previous hosted project is still shutting down"},
                                 status=503)
    workspace = str(body.get("workspace") or "").strip()
    filename = str(body.get("filename") or "")
    code = body.get("code") or ""
    try:
        _workspace_file(workspace, filename)
        if not code.strip():
            return web.json_response({"ok": False, "error": "Nothing to run — the active file is empty."}, status=400)
        if _looks_like_discord_bot(code):
            return web.json_response(
                {"ok": False, "error": "This file is a real discord.py bot — press Run to boot it in Discord Bot Mode."},
                status=409)
        await _shutdown_runtime(session)
        session.restart()
        folder = _workspace_dir(workspace)
        result = await run_script(session, code, workspace=workspace, workspace_root=folder,
                                  workspace_file=filename)
        _arm_workspace_watch(session, _workspace_file(workspace, filename))
        _bump(session.sid)
        result = {**result, "mode": "file", "file": filename}
        return web.json_response(result)
    except web.HTTPBadRequest as error:
        return web.json_response({"ok": False, "error": error.text}, status=400)
    except web.HTTPNotFound as error:
        return web.json_response({"ok": False, "error": error.text}, status=404)
    except _ProjectShutdownPending as error:
        return web.json_response({"ok": False, "error": str(error)}, status=503)
    except Exception as error:  # noqa: BLE001 - script failures remain visible in session state
        return web.json_response({"ok": False, "error": f"{type(error).__name__}: {error}"}, status=500)


async def _watch_workspace_files(_app: web.Application) -> None:
    """Poll armed workspace files; reload the session when one changes on disk."""
    while True:
        await asyncio.sleep(_WORKSPACE_WATCH_INTERVAL)
        for sid, watch in list(WORKSPACE_WATCHERS.items()):
            session = SESSIONS.get(sid)
            if session is None:
                WORKSPACE_WATCHERS.pop(sid, None)
                continue
            path: Path = watch["path"]
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                continue  # file briefly missing (editor mid-save); keep watching
            if mtime == watch["mtime"]:
                continue
            watch["mtime"] = mtime
            try:
                code = path.read_text(encoding="utf-8")
            except OSError:
                continue
            try:
                await reload_script(session, code)
                _bump(sid)
            except Exception:  # the poller must survive bad edits
                log.exception("workspace auto-reload failed for %s", sid)


def _arm_workspace_watch(session: Session, path: Path) -> None:
    """Watch exactly this one file (no recursive folder watching)."""
    try:
        WORKSPACE_WATCHERS[session.sid] = {"path": path, "mtime": path.stat().st_mtime_ns}
    except OSError:
        WORKSPACE_WATCHERS.pop(session.sid, None)


def _disarm_workspace_watch(session: Session) -> None:
    WORKSPACE_WATCHERS.pop(session.sid, None)


async def reload_code(request: web.Request) -> web.Response:
    """Live-reload the editor buffer into the session without clearing the timeline."""
    session = _get_session(request)
    if _runtime(session) is not None:
        return web.json_response(
            {"ok": False, "error": "This session is running a hosted project — press Run to boot the saved files."},
            status=409)
    body = await request.json()
    code = body.get("code") or ""
    if not code.strip():
        return web.json_response({"ok": False, "error": "Nothing to reload — the editor is empty."}, status=400)
    if _looks_like_discord_bot(code):
        return web.json_response(
            {"ok": False, "error": "This script is a real discord.py bot — press Run to boot it in Discord Bot Mode."},
            status=409)
    result = await reload_script(session, code, run_main=bool(body.get("run_main")))
    _bump(session.sid)
    return web.json_response({**result, "state": state(session)})


def _runtime(session: Session) -> bot_runtime.ProjectRuntime | bot_runtime.NodeProjectRuntime | None:
    return RUNTIMES.get(session.sid)


async def _project_session_op(request: web.Request, method: str,
                              args: list | None = None,
                              kwargs: dict | None = None,
                              event: str | None = None) -> web.Response | None:
    """Forward a UI-side Session mutation into the bot worker; None = no worker.

    `event` names the gateway event the mutation implies ("reaction",
    "member_join", ...). The worker applies the mutation and then feeds the
    matching fake gateway payload to the real bot, in that order.
    """
    session = _get_session(request)
    runtime = _runtime(session)
    if runtime is None:
        return None
    try:
        await runtime.session_op(method, args, kwargs, event)
    except bot_worker.WorkerTimeout:
        return web.json_response(
            {"ok": False, "error": "bot stopped responding — worker terminated"}, status=504)
    except Exception as error:  # noqa: BLE001 - mirrors handler-specific errors
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def react(request: web.Request) -> web.Response:
    """Toggle the active simulated user's reaction on a timeline message."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "toggle_reaction",
        args=[str(body.get("message_id") or ""), str(body.get("emoji") or "")],
        kwargs={"user_id": session.user_id, "actor": "user"}, event="reaction")
    if early is not None:
        return early
    try:
        added = session.toggle_reaction(str(body.get("message_id") or ""),
                                        str(body.get("emoji") or ""),
                                        user_id=session.user_id, actor="user")
    except KeyError:
        return web.json_response({"ok": False, "error": "message not found"}, status=404)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    except discord.Forbidden as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    # Reactions are interaction-class: await the handler so the response is
    # deterministic, exactly like the click/command routes. Both the raw and
    # the constructed (Reaction, member) events fire, in Discord's order:
    # raw first, then on_reaction_add/remove (component-style handlers, in
    # registration order).
    reaction_payload = {"message_id": str(body.get("message_id") or ""),
                        "user_id": session.user_id, "emoji": str(body.get("emoji") or "")}
    await dispatch_event(session, "raw_reaction_add" if added else "raw_reaction_remove",
                         reaction_payload)
    await dispatch_event(session, "reaction_add" if added else "reaction_remove",
                         reaction_payload)
    _bump(session.sid)
    return web.json_response({"ok": True, "added": added, "state": state(session)})


async def voice(request: web.Request) -> web.Response:
    """Simulated voice state change (join/leave/mute/deafen) for the active user."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "voice_action",
        kwargs={"action": str(body.get("action") or ""), "channel_id": body.get("channel_id")},
        event="voice_state")
    if early is not None:
        return early
    try:
        result = session.voice_action(str(body.get("action") or ""),
                                      channel_id=body.get("channel_id"))
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _bump(session.sid)
    return web.json_response({"ok": True, **result, "state": state(session)})


async def upload(request: web.Request) -> web.Response:
    """Register a browser-side file upload (data URI; nothing leaves the machine)."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "add_upload",
        args=[str(body.get("name") or "file"), int(body.get("size") or 0),
              str(body.get("content_type") or ""), body.get("data_uri")])
    if early is not None:
        return early
    entry = session.add_upload(str(body.get("name") or "file"),
                               int(body.get("size") or 0),
                               str(body.get("content_type") or ""),
                               body.get("data_uri"))
    _bump(session.sid)
    return web.json_response({"ok": True, "upload": {k: v for k, v in entry.items() if k != "data_uri"},
                              "state": state(session)})


async def delete_upload(request: web.Request) -> web.Response:
    session = _get_session(request)
    early = await _project_session_op(request, "delete_upload",
                                      args=[int(request.match_info["index"])])
    if early is not None:
        return early
    try:
        session.delete_upload(int(request.match_info["index"]))
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "upload not found"}, status=404)
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def create_channel(request: web.Request) -> web.Response:
    """User-driven channel creation (same model path bots use)."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "create_text_channel_ui",
        args=[str(body.get("name") or ""), str(body.get("topic") or "")],
        event="guild_channel_create")
    if early is not None:
        return early
    try:
        channel = session.create_text_channel_ui(str(body.get("name") or ""),
                                                  str(body.get("topic") or ""))
    except discord.Forbidden as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "guild_channel_create", {"channel_id": channel.id})
    _bump(session.sid)
    return web.json_response({"ok": True, "channel": {"id": str(channel.id), "name": channel.name},
                              "state": state(session)})


async def _thread_body(request: web.Request) -> dict:
    """JSON body, tolerating an empty POST - `request.json()` raises on one."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - an empty body is a valid "no options" POST
        return {}
    return body if isinstance(body, dict) else {}


async def start_typing(request: web.Request) -> web.Response:
    """A simulated user starts typing (the action that emits TYPING_START).

    The gateway event is dispatched through the real worker so a bot's
    ``on_typing`` fires from discord.py's own ``parse_typing_start``; this
    route only records the transient indicator in the simulated world.
    """
    session = _get_session(request)
    body = await _thread_body(request)
    channel_id = str(body.get("channel_id") or session.channel.id)
    user_id = int(body.get("user_id") or session.user_id)
    member = session.guild.get_member(user_id)
    if member is None:
        return web.json_response({"ok": False, "error": "member no longer exists"}, status=404)
    session.start_typing(user_id, int(channel_id))
    early = await _project_session_op(
        request, "start_typing",
        args=[user_id, channel_id],
        event="typing_start")
    if early is not None:
        return early
    _notify_event(session, "typing_start", {"user_id": user_id, "channel_id": channel_id})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def create_thread(request: web.Request) -> web.Response:
    """A simulated user opens a thread (the action that emits THREAD_CREATE)."""
    session = _get_session(request)
    body = await _thread_body(request)
    channel_id = str(body.get("channel_id") or session.channel.id)
    early = await _project_session_op(
        request, "make_thread",
        args=[channel_id, str(body.get("name") or "thread")],
        event="thread_create")
    if early is not None:
        return early
    try:
        thread = session.make_thread(int(channel_id), str(body.get("name") or "thread"))
    except KeyError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=404)
    except discord.Forbidden as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    _notify_event(session, "thread_create", {"thread_id": thread.id})
    _bump(session.sid)
    return web.json_response({"ok": True,
                              "thread": {"id": str(thread.id), "name": thread.name,
                                         "parent_id": str(thread.parent_id)},
                              "state": state(session)})


async def archive_thread(request: web.Request) -> web.Response:
    """Archiving a thread emits THREAD_UPDATE, which discord.py turns into
    on_thread_update with a real before/after pair."""
    session = _get_session(request)
    thread_id = request.match_info["thread_id"]
    body = await _thread_body(request)
    archived = bool(body.get("archived", True))
    early = await _project_session_op(
        request, "set_thread_archived",
        args=[thread_id, archived], event="thread_update")
    if early is not None:
        return early
    try:
        session.set_thread_archived(thread_id, archived)
    except KeyError:
        return web.json_response({"ok": False, "error": "thread not found"}, status=404)
    _notify_event(session, "thread_update", {"thread_id": thread_id})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def delete_thread(request: web.Request) -> web.Response:
    """Deleting a thread emits THREAD_DELETE."""
    session = _get_session(request)
    thread_id = request.match_info["thread_id"]
    early = await _project_session_op(
        request, "delete_thread", args=[thread_id], event="thread_delete")
    if early is not None:
        return early
    try:
        session.delete_thread(thread_id)
    except KeyError:
        return web.json_response({"ok": False, "error": "thread not found"}, status=404)
    _notify_event(session, "thread_delete", {"thread_id": thread_id})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def thread_members(request: web.Request) -> web.Response:
    """Adding a member to a thread emits THREAD_MEMBERS_UPDATE."""
    session = _get_session(request)
    thread_id = request.match_info["thread_id"]
    body = await _thread_body(request)
    user_id = str(body.get("user_id") or session.user_id)
    added = [] if user_id == str(session.guild.me.id) else [user_id]
    early = await _project_session_op(
        request, "thread_members",
        args=[thread_id, added], event="thread_members_update")
    if early is not None:
        return early
    thread = session.channels.get(str(thread_id))
    if thread is None or not getattr(thread, "is_thread", False):
        return web.json_response({"ok": False, "error": "thread not found"}, status=404)
    _notify_event(session, "thread_members_update",
                  {"thread_id": thread_id, "added": added})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def moderate(request: web.Request) -> web.Response:
    """Kick / ban / unban / timeout a simulated member with permission checks."""
    session = _get_session(request)
    action = request.match_info["action"]
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - unban may post an empty body
        body = {}
    user_id = str(body.get("user_id") or "")
    if not user_id.isdigit():
        return web.json_response({"ok": False, "error": "user_id required"}, status=400)
    op_args = [int(user_id)]
    if action == "timeout":
        op_args.append(int(body.get("minutes") or 10))
    method = {"kick": "kick_member", "leave": "remove_member", "ban": "ban_member",
              "unban": "unban_member", "timeout": "timeout_member"}.get(action, "")
    # the simulator recreates an unbanned user, so the world change is a join
    event = {"kick_member": "member_remove", "remove_member": "member_remove",
             "ban_member": "member_remove", "unban_member": "member_join",
             "timeout_member": "member_update"}.get(method)
    early = await _project_session_op(request, method, args=op_args,
                                      kwargs={"event_user_id": int(user_id)}, event=event)
    if early is not None:
        return early
    member_before = session.guild.get_member(int(user_id))
    try:
        if action == "kick":
            session.kick_member(int(user_id))
            _notify_event(session, "member_remove", {"_member": member_before, "via": "kick"})
        elif action == "leave":
            session.remove_member(int(user_id))
            _notify_event(session, "member_remove", {"_member": member_before})
        elif action == "ban":
            session.ban_member(int(user_id))
        elif action == "unban":
            session.unban_member(int(user_id))
        elif action == "timeout":
            session.timeout_member(int(user_id), int(body.get("minutes") or 10))
        else:
            return web.json_response({"ok": False, "error": "unknown moderation action"}, status=404)
    except discord.Forbidden as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def leave(request: web.Request) -> web.Response:
    """A simulated member leaves voluntarily (fires on_member_remove)."""
    session = _get_session(request)
    body = await request.json()
    user_id = str(body.get("user_id") or "")
    if not user_id.isdigit():
        return web.json_response({"ok": False, "error": "user_id required"}, status=400)
    early = await _project_session_op(request, "remove_member", args=[int(user_id)],
                                      event="member_remove")
    if early is not None:
        return early
    try:
        member = session.remove_member(int(user_id))
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "member_remove", {"_member": member})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def member_roles(request: web.Request) -> web.Response:
    """Grant/revoke a role on a simulated member (fires on_member_update)."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(
        request, "revoke_role" if body.get("op") == "revoke" else "grant_role",
        args=[int(body.get("user_id") or 0), int(body.get("role_id") or 0)],
        kwargs={"event_user_id": int(body.get("user_id") or 0)}, event="member_update")
    if early is not None:
        return early
    try:
        user_id = int(body.get("user_id"))
        role_id = int(body.get("role_id"))
        before = _member_before_snapshot(session.guild.get_member(user_id)
                                         or session.guild.me)
        if body.get("op") == "revoke":
            session.revoke_role(user_id, role_id)
        else:
            session.grant_role(user_id, role_id)
    except (AttributeError, TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "member_update", {"user_id": user_id, "_before": before})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def guild_roles(request: web.Request) -> web.Response:
    """Create/delete a guild role (fires on_guild_role_create/delete)."""
    session = _get_session(request)
    body = await request.json()
    action = str(body.get("op") or "create")
    early = await _project_session_op(
        request, "delete_role" if action == "delete" else "create_role",
        args=[int(body.get("role_id") or 0)] if action == "delete" else [str(body.get("name") or "")],
        event="guild_role_delete" if action == "delete" else "guild_role_create")
    if early is not None:
        return early
    try:
        if action == "delete":
            role = session.delete_role(int(body.get("role_id")))
            _notify_event(session, "guild_role_delete", {"_role": role})
        else:
            role = session.create_role(str(body.get("name") or ""))
            _notify_event(session, "guild_role_create", {"_role": role})
    except (AttributeError, TypeError, ValueError) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _bump(session.sid)
    return web.json_response({"ok": True, "role": {"id": str(role.id), "name": role.name},
                              "state": state(session)})


async def delete_message(request: web.Request) -> web.Response:
    """User-initiated message delete: world mutation *and* a real MESSAGE_DELETE."""
    session = _get_session(request)
    body = await request.json()
    message_id = str(body.get("message_id") or "")
    early = await _project_session_op(request, "delete_message", args=[message_id],
                                      event="message_delete")
    if early is not None:
        return early
    try:
        session.delete_message(message_id, actor_id=session.user_id)
    except (KeyError, ValueError, discord.Forbidden) as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "message_delete", {"message_id": message_id})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def delete_channel(request: web.Request) -> web.Response:
    """User-driven channel deletion (fires on_guild_channel_delete)."""
    session = _get_session(request)
    body = await request.json()
    early = await _project_session_op(request, "delete_channel_ui",
                                      args=[str(body.get("channel_id") or "")],
                                      event="guild_channel_delete")
    if early is not None:
        return early
    try:
        channel = session.delete_channel_ui(str(body.get("channel_id") or ""))
    except discord.Forbidden as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    _notify_event(session, "guild_channel_delete", {"_channel": channel})
    _bump(session.sid)
    return web.json_response({"ok": True, "state": state(session)})


async def simulate_event(request: web.Request) -> web.Response:
    """Generic gateway-event entry (tests/scenarios): awaited, deterministic."""
    session = _get_session(request)
    body = await request.json()
    kind = str(body.get("kind") or "")
    if not kind:
        return web.json_response({"ok": False, "error": "kind required"}, status=400)
    payload = body.get("payload") or {}
    if not isinstance(payload, dict):
        return web.json_response({"ok": False, "error": "payload must be an object"}, status=400)
    runtime = _runtime(session)
    if runtime is not None:
        # Discord Bot Mode: hand the payload to the fake gateway, which feeds
        # the real discord.py ConnectionState parser.
        try:
            delivered = await runtime.dispatch_event(kind, payload)
        except bot_worker.WorkerTimeout:
            return web.json_response(
                {"ok": False, "error": "bot stopped responding — worker terminated"}, status=504)
        except Exception as error:  # noqa: BLE001 - mirrors handler-specific errors
            return web.json_response({"ok": False, "error": str(error)}, status=400)
        _bump(session.sid)
        return web.json_response({"ok": True, "delivered": delivered, "kind": kind,
                                  "state": state(session)})
    result = await dispatch_event(session, kind, payload)
    _bump(session.sid)
    return web.json_response(result)


async def click(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    runtime = _runtime(session)
    if runtime is not None:
        try:
            await runtime.dispatch_click(body["message_id"], body["custom_id"], body.get("values") or [])
        except Exception as error:  # noqa: BLE001
            session.log("💥", f"{type(error).__name__}: {error}", "error",
                        details={"operation": "project.callback", "status": "script_error"})
    else:
        await dispatch_click(session, body["message_id"], body["custom_id"], body.get("values") or [])
    _bump(session.sid)
    return web.json_response(state(session))


async def submit_modal(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    runtime = _runtime(session)
    values = body.get("values") or {}
    if runtime is not None:
        handled = False
        try:
            handled = await runtime.dispatch_pending_modal(values, body.get("modal_id"))
        except Exception as error:  # noqa: BLE001
            session.log("💥", f"{type(error).__name__}: {error}", "error",
                        details={"operation": "project.callback", "status": "script_error"})
        if not handled:
            session.log("⚠️", "no modal is open in the running bot", "warn", kind="event",
                        details={"operation": "interaction.modal_submit", "status": "missing_modal"})
    else:
        await dispatch_submit(session, body["modal_id"], values)
    _bump(session.sid)
    return web.json_response(state(session))


async def dismiss_modal(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    modal_id = body.get("modal_id")
    if not isinstance(modal_id, str) or not modal_id:
        return web.json_response({"ok": False, "error": "modal_id is required"}, status=400)
    runtime = _runtime(session)
    try:
        if runtime is not None:
            runtime.dismiss_modal(modal_id)
        else:
            session.dismiss_modal(modal_id, session.active_user.id)
    except ValueError as error:
        return web.json_response({"ok": False, "error": str(error)}, status=403)
    _bump(session.sid)
    return web.json_response(state(session))


async def send_message(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    content = (body.get("content") or "").strip()
    files = body.get("files") if isinstance(body.get("files"), list) else None
    if not content and not files:
        return web.json_response({"ok": False, "error": "empty message"}, status=400)
    runtime = _runtime(session)
    if runtime is not None:
        try:
            await runtime.dispatch_message(content, channel_id=body.get("channel_id"))
        except Exception as error:  # noqa: BLE001
            session.log("💥", f"{type(error).__name__}: {error}", "error",
                        details={"operation": "project.callback", "status": "script_error"})
    else:
        await dispatch_message(session, content, channel_id=body.get("channel_id"), files=files)
    _bump(session.sid)
    return web.json_response(state(session))


async def run_command(request: web.Request) -> web.Response:
    session = _get_session(request)
    body = await request.json()
    name = body.get("name") or ""
    channel_id = body.get("channel_id")
    runtime = _runtime(session)
    if runtime is not None:
        commands = runtime.commands_payload()
        if name not in commands:
            return web.json_response({"ok": False, "error": f"unknown command /{name}"}, status=400)
        try:
            await runtime.dispatch_command(name, body.get("args") or {}, channel_id=channel_id)
        except Exception as error:  # noqa: BLE001
            session.log("💥", f"{type(error).__name__}: {error}", "error",
                        details={"operation": "project.callback", "status": "script_error"})
    else:
        if name not in session.cmd_objects:
            return web.json_response({"ok": False, "error": f"unknown command /{name}"}, status=400)
        await dispatch_command(session, name, body.get("args") or {}, channel_id=channel_id)
    _bump(session.sid)
    return web.json_response(state(session))


async def restart(request: web.Request) -> web.Response:
    session = _get_session(request)
    async with _session_project_lock(session):
        try:
            await _shutdown_runtime(session)
        except _ProjectShutdownPending as error:
            return web.json_response({"ok": False, "error": str(error)}, status=503)
        connected = session.workspace  # Restart keeps the folder connected for the next Run
        session.restart()
        if connected:
            _hold_workspace(session, connected)
        _disarm_workspace_watch(session)
        _bump(session.sid)
        return web.json_response(state(session))


def _hold_workspace(session: Session, workspace: str) -> None:
    """Re-arm the active workspace on a session after Restart.

    Restart deliberately clears workspace import state; this re-attaches the
    folder so the next Run boots that same bot ("restart, rerun" keeps the
    workspace selected). Import isolation (sys.modules/cogs) is reset — Run
    re-imports everything fresh.
    """
    try:
        folder = _workspace_dir(workspace)
    except (web.HTTPBadRequest, web.HTTPNotFound):
        return
    session.workspace = workspace
    session.workspace_root = folder


async def websocket(request: web.Request) -> web.WebSocketResponse:
    sid = request.match_info["sid"]
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    WS_CLIENTS.setdefault(sid, set()).add(ws)
    app = request.app
    if app.get(_AUTO_SHUTDOWN):
        app[_DESKTOP_CLIENT_CONNECTED] = True
        app[_DESKTOP_LAST_CLIENT_DISCONNECT] = None
    try:
        async for _ in ws:
            pass
    finally:
        WS_CLIENTS.get(sid, set()).discard(ws)
        if not WS_CLIENTS.get(sid) and app.get(_AUTO_SHUTDOWN) and app.get(_DESKTOP_CLIENT_CONNECTED):
            app[_DESKTOP_LAST_CLIENT_DISCONNECT] = asyncio.get_running_loop().time()
    return ws


async def _watch_desktop_clients(app: web.Application) -> None:
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(_DESKTOP_POLL_INTERVAL)
        if not app[_DESKTOP_CLIENT_CONNECTED]:
            continue
        if not any(WS_CLIENTS.values()):
            if app[_DESKTOP_LAST_CLIENT_DISCONNECT] is None:
                app[_DESKTOP_LAST_CLIENT_DISCONNECT] = loop.time()
            elif loop.time() - app[_DESKTOP_LAST_CLIENT_DISCONNECT] >= _DESKTOP_CLOSE_GRACE:
                app[_DESKTOP_SHUTDOWN_REQUESTED].set()
                return
        else:
            app[_DESKTOP_LAST_CLIENT_DISCONNECT] = None


def enable_auto_shutdown(app: web.Application) -> None:
    app[_AUTO_SHUTDOWN] = True
    app[_DESKTOP_CLIENT_CONNECTED] = False
    app[_DESKTOP_LAST_CLIENT_DISCONNECT] = None
    app[_DESKTOP_SHUTDOWN_REQUESTED] = asyncio.Event()
    app[_DESKTOP_SHUTDOWN_WATCHER] = asyncio.create_task(_watch_desktop_clients(app))


async def on_startup(app: web.Application) -> None:
    global _WORKSPACE_WATCH_TASK

    # Sandboxes whose worker process is provably gone (server was killed,
    # machine rebooted). Metadata-free directories are never touched, so a
    # second server cannot delete a live session's files.
    swept = bot_worker.sweep_orphan_sandboxes()
    if swept["removed"] or swept["kept"]:
        log.info("sandbox sweep: %d orphaned removed, %d active kept, %d without metadata",
                 len(swept["removed"]), len(swept["kept"]), len(swept["unknown"]))
    _bump._loop = asyncio.get_running_loop()
    if _WORKSPACE_WATCH_TASK is None or _WORKSPACE_WATCH_TASK.done():
        _WORKSPACE_WATCH_TASK = asyncio.create_task(_watch_workspace_files(app))
    if app.get(_AUTO_SHUTDOWN) and _DESKTOP_SHUTDOWN_WATCHER not in app:
        enable_auto_shutdown(app)


async def shutdown_sessions(_app: web.Application) -> None:
    for task in list(_PENDING_EVENT_TASKS):
        task.cancel()
    _PENDING_EVENT_TASKS.clear()
    for runtime in list(RUNTIMES.values()):
        try:
            await runtime.shutdown()
        except Exception:
            log.exception("Error shutting down project runtime")
    RUNTIMES.clear()
    WORKSPACE_WATCHERS.clear()
    for session in tuple(SESSIONS.values()):
        try:
            session.close()
        except Exception:
            log.exception("Error closing ScriptPlayground session %s", session.sid)
    SESSIONS.clear()


async def on_cleanup(app: web.Application) -> None:
    global _WORKSPACE_WATCH_TASK
    watcher = app.get(_DESKTOP_SHUTDOWN_WATCHER)
    if watcher is not None:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    if _WORKSPACE_WATCH_TASK is not None:
        _WORKSPACE_WATCH_TASK.cancel()
        await asyncio.gather(_WORKSPACE_WATCH_TASK, return_exceptions=True)
        _WORKSPACE_WATCH_TASK = None
    WS_CLIENTS.clear()
    log.info("ScriptPlayground stopped")


def build_app(*, auto_shutdown: bool = False, data_dir: Path | None = None) -> web.Application:
    app = web.Application(middlewares=[_LocalOriginGuard()])
    app[_AUTO_SHUTDOWN] = auto_shutdown
    if data_dir is not None:
        configure_data_directory(data_dir)
        bootstrap_default_scripts()
    app[_DATA_DIR_KEY] = DATA_DIR
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.on_shutdown.append(shutdown_sessions)
    app.router.add_get("/", index)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/app/updates", app_updates)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_get("/auth/discord/login", discord_login)
    app.router.add_get("/auth/discord/callback", discord_callback)
    app.router.add_get("/auth/logout", logout)
    app.router.add_get("/embeder", embeder_page)
    app.router.add_get("/api/embeder/info", embeder_info)
    app.router.add_get("/api/workspaces", list_workspaces)
    app.router.add_get("/api/workspaces/{workspace}/environment", workspace_environment)
    app.router.add_get("/api/workspaces/{workspace}/files/{filename:.*}", get_workspace_file)
    app.router.add_put("/api/workspaces/{workspace}/files/{filename:.*}", save_workspace_file)
    app.router.add_get("/api/scripts", list_scripts)
    app.router.add_get("/api/scripts/{name}", get_script)
    app.router.add_post("/api/scripts/test", test_scripts)
    app.router.add_post("/api/scripts", save_script)
    app.router.add_delete("/api/scripts/{name}", delete_script)
    app.router.add_get("/api/scenarios", list_scenarios)
    app.router.add_get("/api/scenarios/{name}", get_scenario)
    app.router.add_post("/api/scenarios", save_scenario)
    app.router.add_post("/api/session/{sid}/scenario", run_scenario_route)
    app.router.add_get("/api/designs", list_designs)
    app.router.add_get("/api/designs/{name}", get_design)
    app.router.add_post("/api/designs", save_design)
    app.router.add_get("/api/flows", list_flows)
    app.router.add_get("/api/flows/{name}", get_flow)
    app.router.add_post("/api/flows", save_flow)
    app.router.add_post("/api/flows/generate", generate_flow)
    app.router.add_post("/api/bridge/design-to-code", bridge_design_to_code)
    app.router.add_post("/api/session", create_session)
    app.router.add_get("/api/session/{sid}/state", get_state)
    app.router.add_post("/api/session/{sid}/user", set_user)
    app.router.add_post("/api/session/{sid}/members", add_member)
    app.router.add_put("/api/session/{sid}/members/{user_id}/profile", update_member_profile)
    app.router.add_post("/api/session/{sid}/run", run_code)
    app.router.add_post("/api/session/{sid}/click", click)
    app.router.add_post("/api/session/{sid}/submit", submit_modal)
    app.router.add_post("/api/session/{sid}/dismiss", dismiss_modal)
    app.router.add_post("/api/session/{sid}/message", send_message)
    app.router.add_post("/api/session/{sid}/react", react)
    app.router.add_post("/api/session/{sid}/voice", voice)
    app.router.add_post("/api/session/{sid}/upload", upload)
    app.router.add_delete("/api/session/{sid}/upload/{index}", delete_upload)
    app.router.add_post("/api/session/{sid}/channels", create_channel)
    app.router.add_post("/api/session/{sid}/moderate/{action}", moderate)
    app.router.add_post("/api/session/{sid}/command", run_command)
    app.router.add_post("/api/session/{sid}/restart", restart)
    app.router.add_post("/api/session/{sid}/reload", reload_code)
    app.router.add_post("/api/session/{sid}/project", run_code)
    app.router.add_post("/api/session/{sid}/run-file", run_workspace_file)
    app.router.add_post("/api/session/{sid}/events", simulate_event)
    app.router.add_post("/api/session/{sid}/members/leave", leave)
    app.router.add_post("/api/session/{sid}/members/roles", member_roles)
    app.router.add_post("/api/session/{sid}/roles", guild_roles)
    app.router.add_post("/api/session/{sid}/channels/delete", delete_channel)
    app.router.add_post("/api/session/{sid}/typing", start_typing)
    app.router.add_post("/api/session/{sid}/threads", create_thread)
    app.router.add_post("/api/session/{sid}/threads/{thread_id}/archive", archive_thread)
    app.router.add_post("/api/session/{sid}/threads/{thread_id}/delete", delete_thread)
    app.router.add_post("/api/session/{sid}/threads/{thread_id}/members", thread_members)
    app.router.add_post("/api/session/{sid}/messages/delete", delete_message)
    app.router.add_get("/api/session/{sid}/ws", websocket)
    if STATIC_DIR.exists():
        app.router.add_static("/static/", STATIC_DIR)
    return app


def _run_frozen_worker() -> bool:
    """Re-dispatch this packaged binary as a bot worker, if that is what it is.

    Workers are spawned with ``sys.executable`` (bot_worker.py), but inside a
    PyInstaller bundle that is the server executable rather than a Python
    interpreter. Without this branch the spawn re-enters the server, argparse
    rejects the worker argv, and every bot in the packaged desktop app dies
    during boot. The worker script ships beside the binary as data
    (ScriptPlayground-server.spec), so process isolation survives packaging.
    """
    if not getattr(sys, "frozen", False):
        return False
    argv = sys.argv[1:]
    # Exactly the spawn in bot_worker.py: `-X utf8 <script> <sandbox> <tag> <display>`.
    if argv[:1] != ["-X"] or len(argv) < 3 or not argv[2].endswith("bot_worker.py"):
        return False
    script = Path(argv[2])
    if not script.is_file():
        return False
    # bot_worker.main() reads argv[1:] as sandbox/tag/display and exits with the
    # worker's own status, which SystemExit carries out through here.
    sys.argv = [str(script), *argv[3:]]
    runpy.run_path(str(script), run_name="__main__")
    return True


def _ensure_python_floor(version_info: tuple | None = None) -> None:
    """bot_runtime.py needs asyncio.timeout(), which is 3.11+; fail loudly here."""
    if (version_info or sys.version_info) < (3, 11):
        raise SystemExit(f"Python 3.11+ is required (found {sys.version.split()[0]}). "
                         "See the README Quick start for setup.")


def main() -> None:
    if _run_frozen_worker():
        return
    _ensure_python_floor()
    parser = argparse.ArgumentParser(description="ScriptPlayground local web UI")
    parser.add_argument("--port", type=int, default=8741)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true", help="don't auto-open a browser tab")
    parser.add_argument("--auto-shutdown", action="store_true", help="stop after all UI sockets close")
    parser.add_argument("--data-dir", type=Path, help="override the persistent user data directory")
    args = parser.parse_args()

    if not _loopback_host(args.host):
        parser.error(
            f"--host {args.host!r} is not a loopback address (127.0.0.1, localhost, ::1). "
            "ScriptPlayground executes arbitrary Python and has no remote authentication, "
            "so it refuses to bind a network interface."
        )

    if args.data_dir:
        configure_data_directory(args.data_dir)
    elif getattr(sys, "frozen", False):
        # The packaged server bundle is read-only; writable scripts/workspaces
        # live in the OS user-data root instead (mirrors launcher.py's flow).
        configure_data_directory()
    if args.auto_shutdown or getattr(sys, "frozen", False):
        bootstrap_default_scripts()
    data_dir = None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    url = f"http://{args.host}:{args.port}/"
    existing = _server_status(args.host, args.port)
    if existing is True:
        log.info("ScriptPlayground is already running at %s — not starting a second instance", url)
        if not args.no_browser:
            webbrowser.open(url)
        return
    if existing is False:
        parser.exit(1, f"error: port {args.port} is in use by another service ({args.host})\n")
    if not args.no_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    log.info("ScriptPlayground listening on %s", url)
    web.run_app(build_app(auto_shutdown=args.auto_shutdown, data_dir=data_dir), host=args.host, port=args.port, print=None,
                access_log_class=_AccessLogger)


if __name__ == "__main__":
    main()
