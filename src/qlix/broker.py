#!/usr/bin/env python3
"""Manage local Qlik SSO connections and explicitly scoped, guarded frontend applies."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Timer
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID

from .broker_cli import BACKENDS
from .inventory_cli import exact_app_id, filter_apps, selected_app

if TYPE_CHECKING:
    import argparse

    from qlix.engine.client import EngineSession

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_APP_READ_REPLY_BYTES = 16 * 1024 * 1024
_BOUNDED_APP_READS = frozenset(
    {
        "export_app",
        "adopt_app",
        "check_frontend_for_plan",
        "check_script_for_target",
        "script_plan_for_target",
    }
)
# A flag beside a legacy "op" would be ignored by an already-running broker.
# No top-level op means those brokers refuse before queueing work or opening an Engine.
_SCRIPT_READBACK_V1 = "scriptReadbackV1"
_FRONTEND_APPLY_V1 = "frontendApplyV1"
_PROTOCOL_ENVELOPES = (_SCRIPT_READBACK_V1, _FRONTEND_APPLY_V1)
SESSION_LIMIT_BACKOFF_SECONDS = 300


class BrokerBusyError(ValueError):
    """The broker cannot accept this operation while another is active."""


def _terminal_browser_executable() -> Path:
    found = shutil.which("terminal-browser")
    if not found:
        raise RuntimeError("terminal-browser executable not found on PATH")
    path = Path(found).absolute()
    if not path.is_absolute():
        raise RuntimeError("terminal-browser executable must be an absolute path")
    return path


def _module_available(module: str) -> bool:
    """Whether this interpreter can import `module`, without importing it."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def require_backend_dependency(backend: str) -> None:
    """Refuse a backend whose optional dependency this install lacks.

    The browser backends import their dependency inside the broker child, so a
    missing extra used to surface as a broker stuck in `sign-in-failed` after a
    spawn. Checking here fails in the foreground, before any process or lock is
    created, and points at the extra and at a backend that needs no install.
    """
    module, extra = {
        "playwright": ("playwright", "browser"),
        "chrome-cdp": ("websockets", "direct"),
    }.get(backend, ("", ""))
    if not module or _module_available(module):
        return
    raise ValueError(
        f"backend {backend!r} needs the optional dependency {module}, which this qlix "
        f"install lacks; install it with pip install 'qlix[{extra}]' "
        f"(uv tool: uv tool install --force 'qlix[{extra}]'), or pass "
        "--backend terminal-browser to reuse a browser that is already open"
    )


def _parse_backend(
    backend: str | None, browser: str | None, target: str | None
) -> tuple[str, str | None, str | None]:
    selected = (backend or os.environ.get("QLIK_BROWSER_BACKEND") or "playwright").strip()
    if selected not in BACKENDS:
        raise ValueError(f"unsupported browser backend: {selected!r}")
    if selected in ("playwright", "chrome-cdp"):
        if browser is not None or target is not None:
            raise ValueError("--browser and --target require --backend terminal-browser")
        return (selected, None, None)
    if not browser or not target:
        raise ValueError("--browser and --target are required for --backend terminal-browser")
    if not re.fullmatch(r"[0-9]+-[0-9]+", browser):
        raise ValueError("An explicit terminal-browser key is required.")
    if not re.fullmatch(r"[A-Fa-f0-9]{32}", target):
        raise ValueError("An explicit browser target ID is required.")
    return ("terminal-browser", browser, target)


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = path.lstat()
    if stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and s.st_mode & 0o077:
        raise ValueError(
            f"not a private directory: {path}; restrict it with chmod 700 {shlex.quote(str(path))}"
        )
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid():
        raise ValueError(f"not a private directory: {path}")
    return path


def recovery_directory(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("Broker recovery directory is required.")
    directory = Path(value)
    if not directory.is_absolute() or not directory.exists():
        raise ValueError("Broker recovery directory must be absolute and already exist.")
    private_dir(directory)
    if any(directory.iterdir()):
        raise ValueError("Broker recovery directory must be empty.")
    return directory


# Leases, sockets, cooldowns, and the sign-in log must be shared by every process of
# one OS user. TMPDIR, XDG_RUNTIME_DIR, and HOME differ between agent sandboxes and
# login shells, so none of them may choose this directory implicitly.
RUNTIME_DIR_ENV = "QLIX_RUNTIME_DIR"
# macOS allows 103-byte Unix socket paths, Linux 107.
_MAX_SOCKET_PATH_BYTES = 103


def runtime_root() -> Path:
    """The per-user state directory; only QLIX_RUNTIME_DIR overrides it, explicitly."""
    configured = os.environ.get(RUNTIME_DIR_ENV)
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{RUNTIME_DIR_ENV} must be an absolute path")
        return path
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/qlix/run"


def root() -> Path:
    path = runtime_root()
    if not os.environ.get(RUNTIME_DIR_ENV):
        # mkdir(parents=True, mode=0o700) sets that mode only on the leaf.
        # This parent also holds browser profiles and must itself be private.
        private_dir(path.parent)
    return private_dir(path)


def socket_path(name: str) -> Path:
    path = root() / (checked_name(name) + ".sock")
    if len(os.fsencode(path)) > _MAX_SOCKET_PATH_BYTES:
        raise ValueError(
            f"qlix socket path {path} is too long for Unix sockets; "
            f"set {RUNTIME_DIR_ENV} to a shorter absolute path for every qlix process"
        )
    return path


def _endpoint_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def note_session_limit(url: str) -> None:
    from qlix import signin_log

    signin_log.record("session-limit", endpoint=url)
    with suppress(OSError):
        (root() / f"{_endpoint_key(url)}.session-limit").touch(mode=0o600)


def check_session_cooldown(url: str) -> None:
    marker = root() / f"{_endpoint_key(url)}.session-limit"
    try:
        elapsed = max(0.0, time.time() - marker.stat().st_mtime)
    except FileNotFoundError:
        return
    remaining = math.ceil(SESSION_LIMIT_BACKOFF_SECONDS - elapsed)
    if remaining > 0:
        raise ValueError(
            f"Engine session-limit cooldown: wait {remaining}s before another sign-in."
        )


def lock_endpoint(url: str) -> int:
    """Prevent a second local proxy login while this endpoint is leased."""
    fd = lock(root() / f"{_endpoint_key(url)}.endpoint-lock")
    try:
        check_session_cooldown(url)
    except BaseException:
        os.close(fd)
        raise
    return fd


def checked_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", name):
        raise ValueError("invalid connection name")
    return name


def endpoint(url: str) -> str:
    p = urlsplit(url)
    try:
        port = p.port
    except ValueError:
        raise ValueError(
            "use an HTTPS server/virtual-proxy URL without credentials or parameters"
        ) from None
    if (
        p.scheme != "https"
        or not p.hostname
        or any(char.isspace() or ord(char) < 32 for char in url)
        or (port is not None and not 1 <= port <= 65535)
        or p.username is not None
        or p.password is not None
        or p.query
        or p.fragment
        or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", p.path)
    ):
        raise ValueError("use an HTTPS server/virtual-proxy URL without credentials or parameters")
    path = p.path.rstrip("/")
    segments = [s.lower() for s in path.split("/") if s]
    if segments and (segments[-1] == "hub" or "sense" in segments or "app" in segments):
        raise ValueError(
            "use the HTTPS server/virtual-proxy base URL, not a Hub, app, or sheet URL"
        )
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port not in (None, 443) else host
    return "https://" + netloc + path


def _first_line(text: object, limit: int = 240) -> str:
    lines = str(text).splitlines()
    line = lines[0].strip() if lines else ""
    return line[: limit - 1] + "…" if len(line) > limit else line


def _public_error(exc: Exception) -> str:
    kind = type(exc).__name__
    if type(exc) is ValueError:
        return _first_line(exc) or kind
    if isinstance(
        exc, (RuntimeError, PermissionError, FileNotFoundError, TimeoutError)
    ) or kind in (
        "QlikEngineError",
        "QlikSessionLimitError",
        "QlikApiError",
        "TimeoutExpired",
    ):
        msg = _first_line(exc)
        return f"{kind}: {msg}" if msg else kind
    return kind


def check_preflight_endpoint(expected: object, actual: str) -> None:
    """Bind a preflight to this broker's own endpoint before any Engine call.

    The client checks ``status`` first, but a reconnect between that reply and
    the preflight request can move the connection name to another endpoint.
    Only the receiving broker can prove which endpoint serves this request.
    """
    if not isinstance(expected, str) or not expected:
        raise ValueError("preflight requires the expected endpoint")
    if expected != actual:
        raise ValueError(
            "preflight endpoint mismatch: this connection serves another endpoint; "
            "no Engine call was made"
        )


def _validate_transient_grant(anchor: UUID | None, digest: str | None) -> None:
    from qlix.transient_reload import validate_digest

    if (anchor is None) != (digest is None):
        raise ValueError("Transient reload requires both anchor and SHA-256 startup flags.")
    if digest is not None:
        validate_digest(digest)


def _prepare_transient_reload(
    request: dict[str, Any], url: str, allowed_anchor: UUID | None, digest: str | None
) -> tuple[str, str, str, tuple[str, str] | None]:
    from qlix.transient_reload import parse_expectation, require_pinned

    check_preflight_endpoint(request.get("endpoint"), url)
    if allowed_anchor is None or digest is None or request.get("anchor") != str(allowed_anchor):
        raise ValueError("Broker is not enabled for transient reloads on this route.")
    script = require_pinned(request.get("text"), digest)
    raw = request.get("expect")
    return str(allowed_anchor), script, digest, None if raw is None else parse_expectation(raw)


def _checks_syntax_on_app_route(request: dict[str, Any]) -> bool:
    op = request.get("op")
    return op in ("check_script_for_target", "script_checked_plan_basis") or (
        op == "script_plan_for_target" and "text" in request
    )


def _requires_script_readback(request: dict[str, Any]) -> bool:
    return request.get("op") in ("check_script", "apply_script") or _checks_syntax_on_app_route(
        request
    )


def _required_protocol(request: dict[str, Any]) -> tuple[str, str] | None:
    if _requires_script_readback(request):
        return _SCRIPT_READBACK_V1, "script readback"
    if request.get("op") == "apply_frontend":
        return _FRONTEND_APPLY_V1, "frontend apply"
    return None


def _unpack_request(packet: object) -> tuple[dict[str, Any], str | None]:
    if not isinstance(packet, dict):
        raise ValueError("invalid request")
    for envelope in _PROTOCOL_ENVELOPES:
        if envelope in packet:
            inner = packet[envelope]
            required = _required_protocol(inner) if isinstance(inner, dict) else None
            if (
                len(packet) != 1
                or not isinstance(inner, dict)
                or any(key in inner for key in _PROTOCOL_ENVELOPES)
                or required is None
                or required[0] != envelope
            ):
                raise ValueError(f"invalid {envelope} request")
            return inner, envelope
    if not isinstance(packet.get("op"), str):
        raise ValueError("invalid request")
    return packet, None


def ask(name: str, *, timeout: float = 75, **request: Any) -> Any:
    name = checked_name(name)
    sock = socket_path(name)
    protocol = _required_protocol(request)
    packet = {protocol[0]: request} if protocol is not None else request
    payload = json.dumps(packet, ensure_ascii=False).encode() + b"\n"
    if len(payload) > MAX_REQUEST_BYTES:
        raise ValueError("request exceeds the 4 MiB broker message limit")
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(str(sock))
            s.sendall(payload)
            with s.makefile("rb") as f:
                if request.get("op") in _BOUNDED_APP_READS:
                    raw = f.readline(MAX_APP_READ_REPLY_BYTES + 1)
                    if len(raw) > MAX_APP_READ_REPLY_BYTES:
                        raise ValueError("app read reply exceeds the 16 MiB broker limit")
                    if raw and not raw.endswith(b"\n"):
                        raise ConnectionError("incomplete app read reply")
                else:
                    raw = f.readline()
    except TimeoutError:
        raise TimeoutError(f"timed out waiting for connection {name!r}") from None
    except OSError as exc:
        # macOS can report this on send when the listener closes after connect.
        if exc.errno == errno.ENOTCONN:
            raise ConnectionError(f"connection {name!r} closed without a reply") from None
        if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)) or exc.errno in (
            errno.ENOTSOCK,
            errno.EPROTOTYPE,
        ):
            raise ConnectionError(
                f"no active connection named {name!r}; run qlix connections"
            ) from None
        raise
    if not raw:
        raise ConnectionError(f"connection {name!r} closed without a reply")
    try:
        reply = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ConnectionError(f"invalid reply from connection {name!r}") from None
    if not isinstance(reply, dict) or ("result" in reply) == ("error" in reply):
        raise ConnectionError(f"invalid reply from connection {name!r}")
    if "error" in reply:
        if reply.get("error_code") == "busy":
            raise BrokerBusyError(reply["error"])
        if protocol is not None and reply["error"] == "invalid request":
            raise ValueError(
                f"Broker rejected the required {protocol[1]} protocol; reconnect {name!r} "
                "with the updated qlix build. No fallback attempted."
            )
        raise ValueError(reply["error"])
    if protocol is not None and reply.get(protocol[0]) is not True:
        raise ConnectionError(
            f"Broker result did not acknowledge the required {protocol[1]} protocol."
        )
    return reply["result"]


def lock(path: Path) -> int:
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


# How long a silent sign-in wait may last before the terminal explains itself.
SIGN_IN_NOTICE_AFTER = 1.0


def wait_for_ready(name: str, status: dict[str, Any], timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    pid = status["pid"]
    # A sign-in waits on the operator inside a browser, so a silent terminal looks
    # hung. Announce it once after a second; Progress stays quiet unless stderr is
    # a terminal, and QLIX_PROGRESS=never turns it off. No threads: the loop below
    # already wakes every 250 ms.
    #
    # Built on demand and allowed to fail soft: this runs after the broker child is
    # spawned, so raising on a malformed QLIX_PROGRESS would report a failed connect
    # for a connection that exists and is left running. Silence is the honest
    # degradation; commands that read the setting before doing work still refuse it.
    from .progress import Progress

    notice = Progress("never")
    started = time.monotonic()
    announced = False
    while status.get("state") == "signing-in":
        if not announced and time.monotonic() - started >= SIGN_IN_NOTICE_AFTER:
            with suppress(ValueError):
                notice = Progress(None)
            notice(
                f"waiting for {name!r} to finish sign-in; complete it in the browser "
                f"(up to {timeout:g}s, Ctrl-C then `qlix connections` to check)"
            )
            announced = True
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(
                f"timed out waiting for {name!r} to finish sign-in; check qlix connections"
            )
        status = ask(name, timeout=min(5, remaining), op="status")
        if status["pid"] != pid:
            raise ValueError(f"connection {name!r} was replaced during sign-in")
    if status.get("state") != "ready":
        reason = status.get("reason")
        msg = f"connection is {status.get('state')}"
        if reason:
            msg += f" ({reason})"
        raise ValueError(msg)
    return status


DEFAULT_IDLE_TIMEOUT = 1200.0
DEFAULT_SHUTDOWN_DEADLINE = 15.0
DEFAULT_SHUTDOWN_GRACE = 5.0


def _env_seconds(name: str, default: float, *, upper: float) -> float:
    """Read a shutdown duration from the environment; tests set it, users do not.

    Not a public knob: it exists so the lifecycle tests can assert behaviour without
    waiting out production timeouts. `upper` keeps a value below the client's lease wait.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0 or value >= upper:
        raise ValueError(f"{name} must be greater than 0 and less than {upper:g}")
    return value


def _parse_idle_timeout(value: float | None) -> float:
    if value is None:
        raw = os.environ.get("QLIK_IDLE_TIMEOUT", "").strip()
        if not raw:
            return DEFAULT_IDLE_TIMEOUT
        try:
            value = float(raw)
        except ValueError:
            raise ValueError("QLIK_IDLE_TIMEOUT must be a non-negative number") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError("--idle-timeout must be finite and non-negative")
    return float(value)


def start(
    name: str,
    url: str,
    *,
    wait: bool = False,
    timeout: float = 300,
    idle_timeout: float | None = None,
    backend: str | None = None,
    browser: str | None = None,
    target: str | None = None,
    chrome_cdp_url: str | None = None,
    chrome_hub_url: str | None = None,
    frontend_write_app: UUID | None = None,
    frontend_retire_app: UUID | None = None,
    script_write_app: UUID | None = None,
    transient_reload_anchor: UUID | None = None,
    transient_reload_sha256: str | None = None,
) -> dict[str, Any]:
    _validate_transient_grant(transient_reload_anchor, transient_reload_sha256)
    path = root()
    name = checked_name(name)
    url = endpoint(url)
    idle_timeout = _parse_idle_timeout(idle_timeout)
    backend_name, browser_id, target_id = _parse_backend(backend, browser, target)
    if chrome_cdp_url is not None and backend_name != "chrome-cdp":
        raise ValueError("a Chrome CDP endpoint applies only to the chrome-cdp backend")
    if chrome_hub_url is not None and chrome_cdp_url is None:
        raise ValueError("a Chrome Hub URL requires a selected Chrome endpoint")
    if backend_name == "terminal-browser":
        _terminal_browser_executable()
    else:
        require_backend_dependency(backend_name)
    # The child validates these too, but here the refusal is in the foreground with
    # the setting named, instead of "broker exited during startup; see the log"
    # after a lock and an endpoint lease have already been taken.
    for knob, default in (
        ("QLIX_SHUTDOWN_DEADLINE", DEFAULT_SHUTDOWN_DEADLINE),
        ("QLIX_SHUTDOWN_GRACE", DEFAULT_SHUTDOWN_GRACE),
    ):
        _env_seconds(knob, default, upper=20.0)
    lock_path = path / (name + ".lock")
    fd = None
    deadline = time.monotonic() + 45
    while fd is None:
        try:
            fd = lock(lock_path)
        except BlockingIOError:
            try:
                status = ask(name, timeout=5, op="status")
            except ConnectionError:
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "connection is starting or closing; inspect connections"
                    ) from None
                time.sleep(0.1)
                continue
            if status.get("state") in ("disconnecting", "disconnected"):
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "connection is still disconnecting; inspect connections"
                    ) from None
                time.sleep(0.1)
                continue
            if status["url"] != url:
                raise ValueError("name already bound to another endpoint") from None
            if status.get("backend", "playwright") != backend_name or (
                backend_name == "terminal-browser"
                and (status.get("browser"), status.get("target")) != (browser_id, target_id)
            ):
                raise ValueError("name already bound to another browser target") from None
            if chrome_cdp_url is not None and backend_name == "chrome-cdp":
                # Connection status deliberately carries no CDP endpoint, so an
                # existing chrome-cdp broker cannot be shown to serve this
                # candidate. Reusing it could act as another Qlik identity, so
                # fail closed without disconnecting it or reporting the candidate.
                raise ValueError(
                    f"connection {name!r} is already a chrome-cdp broker whose attached "
                    "Chrome endpoint is not reported, so it cannot be shown to be the "
                    "selected candidate; retry setup without --backend to reuse it, or "
                    "disconnect it deliberately and connect the browser you want"
                ) from None
            scopes = {
                "frontend_write_app": frontend_write_app,
                "frontend_retire_app": frontend_retire_app,
                "script_write_app": script_write_app,
                "transient_reload_anchor": transient_reload_anchor,
                "transient_reload_sha256": transient_reload_sha256,
            }
            if any(status.get(key) != (str(app) if app else None) for key, app in scopes.items()):
                raise ValueError("connection already exists with a different write scope") from None
            return wait_for_ready(name, status, timeout) if wait else status
    try:
        try:
            server_fd = lock_endpoint(url)
        except BlockingIOError:
            raise ValueError(
                "endpoint already managed under another name; use connections"
            ) from None
        log_path = path / (name + ".log")
        try:
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            cmd = [
                sys.executable,
                "-m",
                "qlix.broker",
                name,
                url,
                str(idle_timeout),
            ]
            if backend_name == "terminal-browser":
                assert browser_id is not None and target_id is not None
                cmd.extend([backend_name, browser_id, target_id])
            elif backend_name == "chrome-cdp":
                cmd.append(backend_name)
            if frontend_write_app is not None:
                cmd.extend(["--frontend-write-app", str(frontend_write_app)])
            if frontend_retire_app is not None:
                cmd.extend(["--frontend-retire-app", str(frontend_retire_app)])
            if script_write_app is not None:
                cmd.extend(["--script-write-app", str(script_write_app)])
            if transient_reload_anchor is not None:
                cmd.extend(["--transient-reload-anchor", str(transient_reload_anchor)])
            if transient_reload_sha256 is not None:
                cmd.extend(["--transient-reload-sha256", transient_reload_sha256])
            # The discovered endpoint travels in the child's environment only: it
            # stays out of argv, the log, and the connection status.
            child_env: dict[str, str] | None = None
            if chrome_cdp_url is not None:
                child_env = {**os.environ, "QLIX_CHROME_CDP_URL": chrome_cdp_url}
                if chrome_hub_url is not None:
                    child_env["QLIX_CHROME_HUB_URL"] = chrome_hub_url
            with os.fdopen(log_fd, "wb") as log:
                child = subprocess.Popen(
                    cmd,
                    pass_fds=(fd, server_fd),
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    env=child_env,
                )
        finally:
            os.close(server_fd)
    finally:
        # Only the broker owns the lease after spawn, even while --wait polls.
        os.close(fd)

    deadline = time.monotonic() + 45
    while (remaining := deadline - time.monotonic()) > 0:
        if child.poll() is not None:
            raise ValueError(f"broker exited during startup; see private log {log_path}")
        try:
            status = ask(name, timeout=min(5, remaining), op="status")
        except ConnectionError:
            time.sleep(0.1)
            continue
        if status["pid"] != child.pid:
            raise ValueError(f"connection {name!r} was replaced during startup")
        return wait_for_ready(name, status, timeout) if wait else status
    raise ValueError("startup pending; check connections")


def disconnect(name: str, *, logout: bool = False) -> dict[str, Any]:
    name = checked_name(name)
    res = ask(name, timeout=25, op="logout") if logout else ask(name, timeout=10, op="disconnect")
    lock_path = root() / (name + ".lock")
    deadline = time.monotonic() + 20
    stopped = False
    while time.monotonic() < deadline:
        try:
            fd = lock(lock_path)
        except BlockingIOError:
            if "pid" in res:
                with suppress(ConnectionError, TimeoutError):
                    if ask(name, timeout=0.25, op="status")["pid"] != res["pid"]:
                        stopped = True
                        break
            time.sleep(0.05)
            continue
        os.close(fd)
        stopped = True
        break
    return {**res, "stopped": stopped}


def disconnect_all() -> dict[str, Any]:
    disconnected = []
    cleaned = []
    busy = []
    for s in sorted(root().glob("*.sock")):
        try:
            name = checked_name(s.stem)
        except ValueError:
            continue
        try:
            disconnected.append(disconnect(name))
        except BrokerBusyError:
            busy.append(name)
        except ConnectionError:
            lock_path = root() / (name + ".lock")
            try:
                fd = lock(lock_path)
            except BlockingIOError:
                continue
            try:
                s.unlink(missing_ok=True)
                cleaned.append(name)
            finally:
                os.close(fd)
    return {"disconnected": disconnected, "cleaned": cleaned, "busy": busy}


def reconnect(
    name: str,
    *,
    url: str | None = None,
    wait: bool = False,
    timeout: float = 300,
    idle_timeout: float | None = None,
    backend: str | None = None,
    browser: str | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    name = checked_name(name)
    existing = None
    try:
        existing = ask(name, timeout=5, op="status")
    except ConnectionError:
        if not url:
            raise ValueError(
                f"no active connection named {name!r}; supply --url or run qlix connect"
            ) from None
    if url is None and existing is None:
        raise ValueError("a connection URL is required")
    target_url = endpoint(url) if url else existing["url"] if existing else ""
    check_session_cooldown(target_url)
    if idle_timeout is None and existing is not None:
        prev = existing.get("idle_timeout")
        idle_timeout = 0.0 if prev is None else prev
    if backend is None and existing is not None:
        backend = existing.get("backend", "playwright")
    if backend == "terminal-browser" and existing is not None:
        if browser is None:
            browser = existing.get("browser")
        if target is None:
            target = existing.get("target")
    idle_timeout = _parse_idle_timeout(idle_timeout)
    backend, browser, target = _parse_backend(backend, browser, target)
    if backend == "terminal-browser":
        _terminal_browser_executable()
    if existing is not None:
        res = disconnect(name)
        if not res.get("stopped"):
            raise ValueError(f"connection {name!r} did not stop cleanly")
    return start(
        name,
        target_url,
        wait=wait,
        timeout=timeout,
        idle_timeout=idle_timeout,
        backend=backend,
        browser=browser,
        target=target,
    )


async def browser_environment() -> None:

    # Downloaded Playwright Chromium is not Nix-patched. Derive a coherent
    # library set (never glob arbitrary /nix/store versions or architectures).
    if Path("/etc/NIXOS").exists() and not os.getenv("LD_LIBRARY_PATH"):
        expr = """let p = import <nixpkgs> {}; in p.lib.makeLibraryPath (with p; [
          glib nss nspr at-spi2-core dbus cups expat libxcb libxkbcommon alsa-lib
          libgbm libx11 libxext cairo pango systemd libxcomposite libxdamage
          libxfixes libxrandr libglvnd sqlite ])"""
        proc = await asyncio.create_subprocess_exec(
            "nix",
            "eval",
            "--raw",
            "--impure",
            "--expr",
            expr,
            stdout=asyncio.subprocess.PIPE,
        )
        output = asyncio.create_task(proc.communicate())
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(output), 60)
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError):
                proc.kill()
            await output
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"Nix Chromium library lookup failed (exit {proc.returncode})")
        os.environ["LD_LIBRARY_PATH"] = stdout.decode().strip()


async def serve(
    name: str,
    url: str,
    idle_timeout_text: str,
    shutdown_deadline: Timer,
    *,
    backend: str = "playwright",
    browser: str | None = None,
    target: str | None = None,
    frontend_write_app: UUID | None = None,
    frontend_retire_app: UUID | None = None,
    script_write_app: UUID | None = None,
    transient_reload_anchor: UUID | None = None,
    transient_reload_sha256: str | None = None,
) -> None:
    from qlix.engine.client import QlikSessionLimitError

    _validate_transient_grant(transient_reload_anchor, transient_reload_sha256)
    backend, browser, target = _parse_backend(backend, browser, target)
    idle_timeout = _parse_idle_timeout(float(idle_timeout_text))
    sock_path = socket_path(name)
    log_path = root() / (name + ".log")
    sock_path.unlink(missing_ok=True)  # parent owns exclusive lease
    key = _endpoint_key(url)
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    os.environ["QLIK_BROWSER_PROFILE"] = str(private_dir(private_dir(state_home / "qlix") / key))
    started_at = time.time()
    last_used_at = started_at
    last_used_mono = time.monotonic()
    state: dict[str, Any] = {
        "name": name,
        "url": url,
        "pid": os.getpid(),
        "state": "signing-in",
        "backend": backend,
    }
    if frontend_write_app is not None:
        state["frontend_write_app"] = str(frontend_write_app)
    if frontend_retire_app is not None:
        state["frontend_retire_app"] = str(frontend_retire_app)
    if script_write_app is not None:
        state["script_write_app"] = str(script_write_app)
    if transient_reload_anchor is not None:
        state["transient_reload_anchor"] = str(transient_reload_anchor)
        state["transient_reload_sha256"] = transient_reload_sha256
    if backend == "terminal-browser":
        state["browser"] = browser
        state["target"] = target
    selected: dict[str, str] = {}
    stop = asyncio.Event()
    release_browser = asyncio.Event()
    serial = asyncio.Lock()
    serial_users = 0
    write_in_progress = False
    page: Any = None
    engine: Any = None
    engine_route: str | None = None
    document: Any = None
    socket_opens = 0
    active_operation: asyncio.Task[Any] | None = None
    waiting_for_stop = False

    def touch() -> None:
        nonlocal last_used_at, last_used_mono
        last_used_at = time.time()
        last_used_mono = time.monotonic()

    def request_stop() -> None:
        if stop.is_set():
            return
        if state["state"] != "disconnected":
            state["state"] = "disconnecting"
        shutdown_deadline.start()
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, request_stop)

    async def close_engine() -> None:
        nonlocal engine, engine_route, document
        previous = engine
        engine, engine_route, document = None, None, None
        if previous is not None:
            await previous.close()

    async def open_engine(route: str, *, transient: bool) -> Any:
        nonlocal engine, engine_route, socket_opens
        if transient or route != engine_route:
            await close_engine()
        if engine is None:
            from qlix.engine.client import BrowserEngineTransport, EngineSession

            ws_url = "wss://" + url[8:] + "/app/" + route
            new = EngineSession(BrowserEngineTransport(page, rpc_timeout_ms=30000), ws_url)
            await new.connect()
            engine, engine_route = new, route
            socket_opens += 1
        return engine

    @asynccontextmanager
    async def serialized() -> AsyncIterator[None]:
        nonlocal serial_users
        # Count holders and waiters, including the lock's unlocked handoff window.
        serial_users += 1
        try:
            async with serial:
                yield
        finally:
            serial_users -= 1

    @asynccontextmanager
    async def isolated_session(app: str) -> AsyncIterator[EngineSession]:
        try:
            yield await open_engine(app, transient=True)
        finally:
            await close_engine()

    async def perform(req: dict[str, Any]) -> Any:
        nonlocal document
        op = req["op"]
        ctx = req.get("context")
        if ctx is not None and not isinstance(ctx, str):
            raise ValueError("context must be a string")
        if op == "reload_transient":
            from qlix.transient_reload import reload_transient

            reload_route, script, reload_pin, expect = _prepare_transient_reload(
                req, url, transient_reload_anchor, transient_reload_sha256
            )
            async with isolated_session(reload_route) as session:
                return await reload_transient(session, script, digest=reload_pin, expect=expect)
        if op not in (
            "apps",
            "use",
            "sheets",
            "fields",
            "inspect",
            "model",
            "app_inventory",
            "script_hash",
            "script_plan_basis",
            "script_plan_for_target",
            "script_checked_plan_basis",
            "check_script_for_target",
            "functions",
            "check_script",
            "check_frontend",
            "check_frontend_for_plan",
            "preflight_app",
            "export_app",
            "adopt_app",
            "apply_frontend",
            "apply_script",
            "qrs_apps",
            "qrs_masters",
        ):
            raise ValueError("unknown operation")
        if op in {
            "check_script",
            "check_frontend",
            "check_frontend_for_plan",
            "preflight_app",
            "script_checked_plan_basis",
            "check_script_for_target",
        } and not isinstance(req.get("text"), str):
            raise ValueError("missing check input")
        if op == "script_plan_for_target" and "text" in req and not isinstance(req["text"], str):
            raise ValueError("Checked script planning requires script text.")
        if op == "qrs_apps":
            from qlix.engine.qrs import list_apps

            return await list_apps(page, url)
        needs_app = op not in {"apps", "check_script", "functions"}
        if op == "use" and not (ctx and ctx.strip()):
            raise ValueError("context is required")
        adoption_spec = None
        if op in _BOUNDED_APP_READS:
            check_preflight_endpoint(req.get("endpoint"), url)
            if not isinstance(req.get("app"), str) or not req["app"]:
                raise ValueError("app read requires an explicit app UUID")
            if op == "adopt_app":
                from qlix.app_adopt import parse_broker_adoption_spec

                adoption_spec = parse_broker_adoption_spec(req.get("spec"))
        target = req.get("app") or (selected.get(ctx) if ctx else None)
        if needs_app and not isinstance(target, str):
            raise ValueError("no app selected in this context; use --app or qlix use")
        app = str(UUID(target)) if needs_app else ""
        if op in {"apply_frontend", "apply_script"}:
            if op == "apply_frontend":
                if req.get("app") not in {
                    str(frontend_write_app),
                    str(frontend_retire_app),
                }:
                    raise ValueError("Broker is not enabled for frontend writes to this app.")
                from qlix.frontend_apply import brokered_apply, prepare_brokered_apply
                from qlix.policy import (
                    FRONTEND_APPLY,
                    FRONTEND_RETIRE,
                    frontend_plan_capabilities,
                )

                prepared = prepare_brokered_apply(req, url, app)
                capabilities = frontend_plan_capabilities(prepared.reviewed)
                if FRONTEND_APPLY in capabilities and req.get("app") != str(frontend_write_app):
                    raise ValueError("Broker is not enabled for frontend writes to this app.")
                if FRONTEND_RETIRE in capabilities and req.get("app") != str(frontend_retire_app):
                    raise ValueError("Broker is not enabled for frontend retirement to this app.")
                async with isolated_session(app) as session:
                    return await brokered_apply(await session.open_doc(app), prepared)
            scope = script_write_app
            if scope is None or req.get("app") != str(scope):
                raise ValueError("Broker is not enabled for script writes to this app.")
            from qlix.script_apply import apply_with_sessions, prepare_brokered_script

            candidate, plan, directory = prepare_brokered_script(req, url, app)
            return await apply_with_sessions(
                candidate, plan, directory, lambda: isolated_session(app)
            )
        if op == "preflight_app":
            check_preflight_endpoint(req.get("endpoint"), url)
        syntax = None
        if _checks_syntax_on_app_route(req):
            from qlix.checks import check_script

            async with isolated_session(app) as temporary_session:
                syntax = await check_script(temporary_session, req["text"])
            if op == "check_script_for_target" or not syntax["valid"]:
                return {"appId": app, "endpoint": url, "syntax": syntax}
        route = app or "engineData"
        seeds: list[str] = []
        if op == "check_script":
            anchor = req.get("anchor")
            if anchor is not None:
                if not isinstance(anchor, str):
                    raise ValueError("anchor app must be a UUID")
                route = str(UUID(anchor))
            seeds = req.get("seed_zero", [])
            if not isinstance(seeds, list) or not all(isinstance(name, str) for name in seeds):
                raise ValueError("syntax-only variable names must be an array of strings")
        session = await open_engine(route, transient=op in {"check_script", "functions"})
        try:
            if op == "check_script":
                from qlix.checks import check_script

                return await check_script(session, req["text"], seed_zero=tuple(seeds))
            if op == "functions":
                from qlix.engine.functions import read_function_catalogue

                return await read_function_catalogue(session)
            if op == "apps":
                from qlix.engine.inspection import list_apps as list_engine_apps

                return await list_engine_apps(session)
            if document is None:
                document = await session.open_doc(app)
            doc = document
            if op == "qrs_masters":
                from qlix.engine.qrs import snapshot_masters

                return await snapshot_masters(page, url, doc)
            if op in {"check_frontend", "check_frontend_for_plan"}:
                from qlix.checks import check_frontend

                return await check_frontend(doc, req["text"])
            if op == "preflight_app":
                from qlix.appcheck import broker_preflight

                return await broker_preflight(session, doc, req["text"], req.get("tracked_sha256"))
            if op == "export_app":
                from qlix.app_export import broker_export

                return await broker_export(doc, app, url)
            if op == "adopt_app":
                from qlix.app_adopt import broker_adopt

                assert adoption_spec is not None
                return await broker_adopt(doc, app, url, adoption_spec)
            if op == "use" and ctx is not None:
                selected[ctx] = app
                return {"context": ctx, "app": app}
            if op == "inspect":
                from qlix.dsl.runtime import capture_live, inspection_documents

                state = await capture_live(doc)
                snapshot, library = inspection_documents(state, app)
                return {"snapshot": snapshot, "library": library, "state": state}
            if op == "model":
                from qlix.model import read_model

                return await read_model(doc, transport="broker", connection=name)
            if op == "app_inventory":
                from qlix.app_inventory import read_inventory

                return await read_inventory(session, doc, transport="broker", connection=name)
            if op in {
                "script_hash",
                "script_plan_basis",
                "script_checked_plan_basis",
                "script_plan_for_target",
            }:
                from qlix.engine.load_script import get_script

                script = await get_script(session, doc.handle)
                digest = {"appId": app, "sha256": hashlib.sha256(script.encode()).hexdigest()}
                if op != "script_hash":
                    digest["endpoint"] = url
                if syntax is not None:
                    return {**digest, "syntax": syntax}
                return digest
            from qlix.engine.inspection import list_fields, list_sheets

            if op == "fields":
                return await list_fields(session, doc)
            return await list_sheets(session, doc)
        except BaseException:
            # Never replay failed calls; discard their handles before the next request.
            with suppress(Exception, asyncio.CancelledError):
                await close_engine()
            raise
        finally:
            if op in {"check_script", "functions"}:
                await close_engine()

    async def dispatch(req: dict[str, Any]) -> Any:
        nonlocal active_operation, write_in_progress
        op = req["op"]
        if op == "status":
            return {
                **state,
                "contexts": dict(selected),
                "engine_socket_opens": socket_opens,
                "engine_session_cached": engine is not None,
                "started_at": round(started_at, 1),
                "last_used_at": round(last_used_at, 1),
                "idle_seconds": round(max(0.0, time.monotonic() - last_used_mono), 1),
                "idle_timeout": idle_timeout or None,
            }
        if op == "logout":
            if backend != "terminal-browser":
                raise ValueError("Explicit logout requires a terminal-browser connection.")
            if serial_users:
                raise BrokerBusyError(
                    "Connection is busy; wait for its current operation before logout."
                )
            async with serialized():
                if state["state"] not in ("ready", "session-limit") or page is None:
                    raise ValueError("No attached browser available for logout.")
                from qlix.engine.client import end_proxy_session

                state["state"] = "logging-out"
                touch()
                try:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(close_engine(), timeout=7)
                    acknowledged = await end_proxy_session(page, url)
                    from qlix import signin_log

                    signin_log.record(
                        "terminal-logout", endpoint=url, logout_acknowledged=acknowledged
                    )
                finally:
                    request_stop()
                return {
                    "disconnecting": name,
                    "pid": state["pid"],
                    "proxy_logout_acknowledged": acknowledged,
                }
        if op == "disconnect":
            if write_in_progress:
                raise BrokerBusyError("A guarded write is active; wait before disconnecting.")
            if state["state"] != "logging-out":
                request_stop()
            return {"disconnecting": name, "pid": state["pid"]}
        if stop.is_set():
            raise ValueError("connection is " + state["state"])
        is_write = op in {"apply_frontend", "apply_script", "reload_transient"}
        if is_write and serial_users:
            raise BrokerBusyError("Connection is busy; no write started. Retry when idle.")
        async with serialized():
            if state["state"] != "ready":
                raise ValueError("connection is " + state["state"])
            touch()
            write_in_progress = is_write
            active_operation = asyncio.create_task(perform(req))
            try:
                return await active_operation
            except asyncio.CancelledError:
                if stop.is_set() and active_operation.cancelled():
                    raise ValueError("operation cancelled during broker shutdown") from None
                raise
            except Exception as exc:
                if isinstance(exc, QlikSessionLimitError) and not stop.is_set():
                    state["state"] = "session-limit"  # no automatic retry
                    note_session_limit(url)
                    if backend == "terminal-browser":
                        # The tab belongs to the user. Retain the binding for explicit logout.
                        with suppress(Exception):
                            await asyncio.wait_for(close_engine(), timeout=7)
                    else:
                        release_browser.set()
                elif (
                    type(exc).__name__
                    in ("TerminalPageUnavailableError", "CdpPageUnavailableError")
                    and not stop.is_set()
                ):
                    unavailable = (
                        "chrome-cdp connection closed"
                        if type(exc).__name__ == "CdpPageUnavailableError"
                        else "terminal-browser target unavailable"
                    )
                    state.update(state="disconnected", reason=unavailable)
                    request_stop()
                raise
            finally:
                active_operation = None
                write_in_progress = False
                touch()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            bound_reply = False
            try:
                raw = await asyncio.wait_for(reader.readline(), 5)
                if not raw:
                    return
                request, envelope = _unpack_request(json.loads(raw))
                bound_reply = request["op"] in _BOUNDED_APP_READS
                reply = {"result": await dispatch(request)}
                if envelope is not None:
                    reply[envelope] = True
            except BrokerBusyError as exc:
                reply = {"error": _first_line(exc), "error_code": "busy"}
            except Exception as exc:
                reply = {"error": _public_error(exc)}
            payload = json.dumps(reply).encode() + b"\n"
            if bound_reply and len(payload) > MAX_APP_READ_REPLY_BYTES:
                payload = b'{"error":"app read reply exceeds the 16 MiB broker limit"}\n'
            writer.write(payload)
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _hold_ready_session() -> None:
        nonlocal waiting_for_stop
        state["state"] = "ready"
        touch()
        waiting_for_stop = True
        stop_waiter = asyncio.create_task(stop.wait())
        release_waiter = asyncio.create_task(release_browser.wait())
        try:
            _, pending_waiters = await asyncio.wait(
                (stop_waiter, release_waiter),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for waiter in pending_waiters:
                waiter.cancel()
            await asyncio.gather(*pending_waiters, return_exceptions=True)
        finally:
            stop_waiter.cancel()
            release_waiter.cancel()
        # Let the active Engine operation close its session before proxy
        # logout. If it stalls, cancel it and give cleanup a short grace.
        if (operation := active_operation) is not None:
            grace = _env_seconds("QLIX_SHUTDOWN_GRACE", DEFAULT_SHUTDOWN_GRACE, upper=20.0)
            _, pending = await asyncio.wait((operation,), timeout=grace)
            if pending:
                operation.cancel()
                await asyncio.wait((operation,), timeout=min(2.0, grace))
        await close_engine()

    async def login() -> None:
        nonlocal page, waiting_for_stop
        try:
            if backend == "terminal-browser":
                from qlix.engine.terminal_page import TerminalPage

                assert browser is not None and target is not None
                page = TerminalPage(_terminal_browser_executable(), browser, target, url)
                await page.evaluate("() => location.origin")
                await _hold_ready_session()
            elif backend == "chrome-cdp":
                from qlix.engine.chrome_cdp import CdpPage, discover_chrome_cdp_url

                cdp_url = discover_chrome_cdp_url()
                if cdp_url is None:
                    raise RuntimeError(
                        "Chrome remote debugging is not enabled; enable "
                        "chrome://inspect/#remote-debugging in Chrome."
                    )
                cdp_page = CdpPage(
                    cdp_url, url, hub_url=os.environ.pop("QLIX_CHROME_HUB_URL", None)
                )
                await cdp_page.connect()
                try:
                    page = cdp_page
                    await _hold_ready_session()
                finally:
                    page = None
                    await cdp_page.close()
            else:
                from qlix.engine.client import _browser_page

                try:
                    import playwright.async_api  # noqa: F401
                except ModuleNotFoundError as exc:
                    if exc.name != "playwright":
                        raise
                    raise RuntimeError("install qlix[browser] for live commands") from None
                await browser_environment()
                async with _browser_page(url) as page:

                    def on_close(*_args: Any) -> None:
                        if not stop.is_set() and not release_browser.is_set():
                            state.update(state="disconnected", reason="browser closed")
                            request_stop()

                    if hasattr(page, "on"):
                        with suppress(Exception):
                            page.on("close", on_close)
                    await _hold_ready_session()
            page = None
            if not stop.is_set():
                await stop.wait()
        except Exception as exc:
            if stop.is_set():
                print(f"Qlik browser cleanup failed: {_public_error(exc)}", file=sys.stderr)
                return
            state.update(state="sign-in-failed", reason=_public_error(exc))
            waiting_for_stop = True
            await stop.wait()

    async def idle_watchdog() -> None:
        if idle_timeout <= 0:
            return
        while not stop.is_set():
            if state["state"] in ("signing-in", "logging-out") or active_operation is not None:
                step = min(1.0, idle_timeout)
            else:
                remaining = idle_timeout - (time.monotonic() - last_used_mono)
                if remaining <= 0:
                    state["reason"] = "idle timeout"
                    request_stop()
                    return
                step = min(remaining, 1.0)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=step)

    server = await asyncio.start_unix_server(
        handler, path=str(sock_path), limit=MAX_REQUEST_BYTES - 1
    )
    task = asyncio.create_task(login())
    watchdog = asyncio.create_task(idle_watchdog())
    try:
        async with server:
            await stop.wait()
            if not waiting_for_stop:
                task.cancel()
            watchdog.cancel()
            await asyncio.gather(task, watchdog, return_exceptions=True)
    finally:
        server.close()
        with suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), timeout=5)
        sock_path.unlink(missing_ok=True)
        with suppress(OSError):
            if log_path.exists() and log_path.stat().st_size == 0:
                log_path.unlink(missing_ok=True)


def connections() -> list[dict[str, Any]]:
    rows = []
    for path in sorted(root().glob("*.sock")):
        try:
            checked_name(path.stem)
        except ValueError:
            continue
        try:
            rows.append(ask(path.stem, timeout=5, op="status"))
        except ConnectionError:
            continue
        except TimeoutError:
            rows.append({"name": path.stem, "state": "unresponsive"})
    return rows


def run_command(args: argparse.Namespace) -> Any:
    op = args.op
    if op == "sign-ins":
        if not math.isfinite(args.minutes) or args.minutes <= 0:
            raise ValueError("--minutes must be finite and positive")
        from qlix import signin_log

        return signin_log.summary(args.minutes * 60)
    if op == "connect":
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("--timeout must be finite and positive")
        return start(
            args.name,
            args.url,
            wait=args.wait,
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            backend=args.backend,
            browser=args.browser,
            target=args.target,
            frontend_write_app=args.frontend_write_app,
            frontend_retire_app=args.frontend_retire_app,
            script_write_app=args.script_write_app,
            transient_reload_anchor=args.transient_reload_anchor,
            transient_reload_sha256=args.transient_reload_sha256,
        )
    if op == "reconnect":
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("--timeout must be finite and positive")
        return reconnect(
            args.name,
            url=args.url,
            wait=args.wait,
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            backend=args.backend,
            browser=args.browser,
            target=args.target,
        )
    if op == "connections":
        return connections()
    if op == "disconnect":
        if args.all and args.name:
            raise ValueError("pass either a connection name or --all, not both")
        if args.all and args.logout:
            raise ValueError(
                "--logout requires naming one connection; it cannot be used with --all"
            )
        if args.all:
            return disconnect_all()
        if not args.name:
            raise ValueError("connection name is required (or pass --all)")
        return disconnect(args.name, logout=args.logout)
    target_app = selected_app(args)
    if op == "apps":
        source = "qrs_apps" if args.source == "qrs" else "apps"
        return filter_apps(
            ask(args.connection, op=source, context=None, app=None), target_app, args.match
        )
    app_name = getattr(args, "app_name", None)
    if app_name is not None:
        target_app = exact_app_id(ask(args.connection, op="apps", context=None, app=None), app_name)
    app = str(target_app) if target_app is not None else None
    ctx = getattr(args, "context", None)
    if isinstance(ctx, str):
        ctx = ctx.strip() or None
    if not ctx and (op == "use" or not app):
        try:
            ctx = os.ttyname(sys.stdin.fileno())
        except OSError:
            if op == "use":
                raise ValueError(
                    "noninteractive: supply a unique --context (or set QLIK_CONTEXT)"
                ) from None
            raise ValueError(
                "noninteractive: supply --app or a unique --context (or set QLIK_CONTEXT)"
            ) from None
    return ask(args.connection, op=op, context=ctx, app=app)


if __name__ == "__main__":
    os.umask(0o077)
    # Refuse a malformed shutdown knob before doing any work, and as one line in the
    # private log rather than a traceback. Reading it later, inside the shutdown
    # path, would raise there and skip the graded cleanup it guards; the client
    # already reports a child that exits during startup, naming this log.
    try:
        _env_seconds("QLIX_SHUTDOWN_DEADLINE", DEFAULT_SHUTDOWN_DEADLINE, upper=20.0)
        _env_seconds("QLIX_SHUTDOWN_GRACE", DEFAULT_SHUTDOWN_GRACE, upper=20.0)
    except ValueError as exc:
        raise SystemExit(f"qlix broker: {exc}") from None
    write_scopes: dict[str, UUID] = {}
    digest = None
    while len(sys.argv) >= 6 and sys.argv[-2] in {
        "--frontend-write-app",
        "--frontend-retire-app",
        "--script-write-app",
        "--transient-reload-anchor",
        "--transient-reload-sha256",
    }:
        flag, value = sys.argv[-2:]
        if flag == "--transient-reload-sha256":
            digest = value
        else:
            write_scopes[flag] = UUID(value)
        del sys.argv[-2:]
    if len(sys.argv) in (4, 5, 7):
        # Keep the deadline armed through asyncio.run's own task cancellation.
        # It must expire before the client's 20-second lease wait.
        # No I/O in the fallback. Closing the Playwright pipe hands Chromium
        # shutdown to its driver; leave all browser profile locks untouched.
        # The value is overridable for tests and must stay below the client's
        # 20-second lease wait, which `upper=20.0` enforces.
        shutdown_deadline = Timer(
            _env_seconds("QLIX_SHUTDOWN_DEADLINE", DEFAULT_SHUTDOWN_DEADLINE, upper=20.0),
            os._exit,
            args=(1,),
        )
        shutdown_deadline.daemon = True
        try:
            name, url, timeout = sys.argv[1:4]
            backend_arg = sys.argv[4] if len(sys.argv) in (5, 7) else "playwright"
            browser_arg = sys.argv[5] if len(sys.argv) == 7 else None
            target_arg = sys.argv[6] if len(sys.argv) == 7 else None
            asyncio.run(
                serve(
                    checked_name(name),
                    endpoint(url),
                    timeout,
                    shutdown_deadline,
                    backend=backend_arg,
                    browser=browser_arg,
                    target=target_arg,
                    frontend_write_app=write_scopes.get("--frontend-write-app"),
                    frontend_retire_app=write_scopes.get("--frontend-retire-app"),
                    script_write_app=write_scopes.get("--script-write-app"),
                    transient_reload_anchor=write_scopes.get("--transient-reload-anchor"),
                    transient_reload_sha256=digest,
                )
            )
        finally:
            shutdown_deadline.cancel()
    else:
        raise SystemExit("internal broker entry point; use qlix")
