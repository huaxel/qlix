"""Explicit, same-origin page evaluation through a local terminal-browser instance.

This is a low-level adapter, not broker lifecycle or an authorization boundary.
Only use a browser and target exclusively owned by the caller. Navigation or
concurrent page manipulation can invalidate in-flight operations.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def canonical_origin(url: str) -> str | None:
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port not in (None, 443) else host
    return f"https://{netloc}"


def match_qlik_tab_url(tab_url: str, base_url: str) -> int | None:
    """Return match priority (0=hub, 1=sense) if tab_url belongs to base_url's proxy."""
    expected_origin = canonical_origin(base_url)
    tab_origin = canonical_origin(tab_url)
    if expected_origin is None or tab_origin != expected_origin:
        return None
    vproxy = urlsplit(base_url).path.rstrip("/")
    path = urlsplit(tab_url).path
    hub_prefix = f"{vproxy}/hub"
    if path == hub_prefix or path.startswith(f"{hub_prefix}/"):
        return 0
    sense_prefix = f"{vproxy}/sense"
    if path == sense_prefix or path.startswith(f"{sense_prefix}/"):
        return 1
    return None


def discover_terminal_browser_target(
    executable: Path,
    base_url: str,
    *,
    timeout_seconds: float = 5.0,
) -> tuple[str, str] | None:
    """Find an open terminal-browser tab matching base_url, preferring active Hub tabs."""
    if not executable.is_absolute():
        return None
    try:
        completed = subprocess.run(
            [str(executable), "ls", "--all", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        return None
    browsers = payload.get("browsers") if isinstance(payload, dict) else None
    if not isinstance(browsers, list):
        return None
    candidates: list[tuple[tuple[int, int, int], str, str]] = []
    for entry in browsers:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        tabs = entry.get("tabs")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[0-9]+-[0-9]+", key)
            or not isinstance(tabs, list)
        ):
            continue
        in_current = 0 if entry.get("inCurrentTab") is True else 1
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            tab_url = tab.get("url")
            target_id = tab.get("targetId")
            if (
                not isinstance(tab_url, str)
                or not isinstance(target_id, str)
                or not re.fullmatch(r"[A-Fa-f0-9]{32}", target_id)
            ):
                continue
            rank = match_qlik_tab_url(tab_url, base_url)
            if rank is None:
                continue
            active = 0 if tab.get("active") is True else 1
            candidates.append(((rank, in_current, active), key, target_id))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        raise ValueError("Multiple matching terminal-browser tabs; select one with qlix connect.")
    _, browser_key, target_id = candidates[0]
    return browser_key, target_id


class TerminalPageError(RuntimeError):
    """The selected page could not be safely evaluated."""


class TerminalPageUnavailableError(TerminalPageError):
    """The terminal-browser target or CLI could not be reached."""


class TerminalPage:
    """Playwright-compatible evaluate subset for a specifically selected target."""

    def __init__(
        self,
        executable: Path,
        browser: str,
        target: str,
        base_url: str,
        *,
        timeout_seconds: float = 150,
    ) -> None:
        parsed = urlsplit(base_url)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError(
                "An HTTPS Qlik endpoint without credentials or query is required."
            ) from None
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or any(char.isspace() or ord(char) < 32 for char in base_url)
            or (port is not None and not 1 <= port <= 65535)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("An HTTPS Qlik endpoint without credentials or query is required.")
        if not executable.is_absolute():
            raise ValueError("terminal-browser executable must be an absolute path.")
        if not re.fullmatch(r"[0-9]+-[0-9]+", browser):
            raise ValueError("An explicit terminal-browser key is required.")
        if not re.fullmatch(r"[A-Fa-f0-9]{32}", target):
            raise ValueError("An explicit browser target ID is required.")
        if not 0 < timeout_seconds <= 600:
            raise ValueError("Evaluation timeout must be between zero and 600 seconds.")
        self.executable = executable
        self.browser = browser
        self.target = target
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{port}" if port not in (None, 443) else host
        self.origin = f"https://{netloc}"
        self.timeout_seconds = timeout_seconds

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        # Inputs go through stdin, not argv, and the origin is checked in the
        # same evaluation as the operation, before any user expression executes.
        expression = expression.strip().removesuffix(";")
        script = (
            "(async () => { "
            "try { "
            f"if (location.origin !== {json.dumps(self.origin)}) "
            "throw new Error('Qlik target origin changed'); "
            f"const value = ({expression}); "
            f"return {{ __qlikCtlOk: true, value: typeof value === 'function' ? await value({json.dumps(arg)}) : await value }}; "
            "} catch (error) { "
            "const message = error && typeof error === 'object' && 'message' in error "
            "? String(error.message) : String(error); "
            "return { __qlikCtlOk: false, error: message }; "
            "} "
            "})()"
        )
        process = await asyncio.create_subprocess_exec(
            str(self.executable),
            "action",
            "--browser",
            self.browser,
            "--target",
            self.target,
            "--",
            "eval",
            "--json",
            "--stdin",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(script.encode()), timeout=self.timeout_seconds
            )
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            if isinstance(error, TimeoutError):
                raise TerminalPageUnavailableError(
                    "terminal-browser evaluation timed out."
                ) from error
            raise
        if process.returncode != 0:
            # stderr may contain browser URLs or expression literals.
            raise TerminalPageUnavailableError(
                "terminal-browser evaluation failed; inspect page state safely."
            )
        try:
            reply = json.loads(stdout)
            if not isinstance(reply, dict) or reply.get("success") is not True:
                raise ValueError
            data = reply["data"]
            if not isinstance(data, dict) or "result" not in data:
                raise ValueError
            result = data["result"]
            if not isinstance(result, dict) or not isinstance(result.get("__qlikCtlOk"), bool):
                raise ValueError
        except (ValueError, KeyError, TypeError) as error:
            raise TerminalPageUnavailableError(
                "terminal-browser returned an invalid response."
            ) from error
        if result["__qlikCtlOk"] is not True:
            message = result.get("error")
            raise TerminalPageError(
                message if isinstance(message, str) and message else "In-page evaluation failed."
            )
        return result.get("value")
