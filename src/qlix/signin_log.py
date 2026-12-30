"""Append-only, per-user record of qlix Qlik sign-ins and their logouts.

Each sign-in qlix creates is one Qlik proxy session, which counts against Qlik's
per-user parallel-session limit until it is logged out or reaches the
virtual-proxy inactivity timeout. A sign-in with no logout record means the
process died before cleanup (for example ``kill -9``); its slot may still be held.

The log lives in the shared runtime directory and survives reboots. It never
stores cookies, tokens, or server responses. Write failures are reported to
stderr and never block a sign-in or cleanup.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import broker

LOG_NAME = "sign-ins.jsonl"
MAX_LOG_BYTES = 1024 * 1024


def _path() -> Path:
    return broker.root() / LOG_NAME


def record(event: str, **fields: Any) -> None:
    try:
        entry = {
            "time": round(time.time(), 3),
            "event": event,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            **fields,
        }
        line = (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode()
        path = _path()
        # The lock file is never renamed, so it serializes rotation with every writer.
        lock_fd = os.open(path.with_name(LOG_NAME + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            with suppress(FileNotFoundError):
                if path.stat().st_size + len(line) > MAX_LOG_BYTES:
                    os.replace(path, path.with_name(LOG_NAME + ".1"))
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        finally:
            os.close(lock_fd)
    except (OSError, ValueError, TypeError) as exc:
        with suppress(Exception):
            print(f"qlix: could not record {event} in sign-in log: {exc}", file=sys.stderr)


def opened(endpoint: str, backend: str) -> str:
    """Record a sign-in attempt before the browser launches; return its ID."""
    entry_id = uuid.uuid4().hex
    record("sign-in", id=entry_id, endpoint=endpoint, backend=backend)
    return entry_id


def closed(entry_id: str, endpoint: str, *, signed_in: bool, logout_acknowledged: bool) -> None:
    record(
        "sign-out",
        id=entry_id,
        endpoint=endpoint,
        signed_in=signed_in,
        logout_acknowledged=logout_acknowledged,
    )


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def summary(since_seconds: float) -> dict[str, Any]:
    """Pair sign-ins with sign-outs from the last ``since_seconds`` seconds."""
    cutoff = time.time() - since_seconds
    sessions: dict[str, dict[str, Any]] = {}
    limits: list[dict[str, Any]] = []
    terminal_logouts: list[dict[str, Any]] = []
    path = _path()
    lock_fd: int | None = None
    try:
        lock_fd = os.open(path.with_name(LOG_NAME + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
    except OSError:
        if lock_fd is not None:
            os.close(lock_fd)
        lock_fd = None
    try:
        for source in (path.with_name(LOG_NAME + ".1"), path):
            try:
                text = source.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            for raw in text.splitlines():
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or not isinstance(entry.get("time"), (int, float)):
                    continue
                if entry["time"] < cutoff:
                    continue
                event = entry.get("event")
                if event == "session-limit":
                    limits.append(entry)
                elif event == "terminal-logout":
                    terminal_logouts.append(entry)
                elif event == "sign-in" and isinstance(entry.get("id"), str):
                    sessions[entry["id"]] = {**entry, "status": None}
                elif event == "sign-out" and entry.get("id") in sessions:
                    if not entry.get("signed_in"):
                        status = "sign-in failed; may hold a slot"
                    elif entry.get("logout_acknowledged"):
                        status = "logged out"
                    else:
                        status = "logout unconfirmed; may hold a slot"
                    sessions[entry["id"]].update(status=status, closed=entry["time"])
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    here = socket.gethostname()
    rows = []
    for session in sessions.values():
        if session["status"] is None:
            if session.get("host") == here and _alive(session.get("pid")):
                session["status"] = "open"
            else:
                session["status"] = "no logout recorded; may hold a slot"
        rows.append(session)
    rows.sort(key=lambda row: row["time"])
    return {
        "log": str(path),
        "since_seconds": since_seconds,
        "sign_ins": rows,
        "may_hold_slots": sum(row["status"] != "logged out" for row in rows),
        "session_limit_events": limits,
        # terminal-browser connections reuse a tab the user signed in; only logouts are known.
        "terminal_browser_logouts": terminal_logouts,
    }
