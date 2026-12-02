"""Explicit, same-origin page evaluation through a local terminal-browser instance.

This is a low-level adapter, not broker lifecycle or an authorization boundary.
Only use a browser and target exclusively owned by the caller. Navigation or
concurrent page manipulation can invalidate in-flight operations.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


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
