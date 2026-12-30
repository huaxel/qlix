"""Attach to an existing local Chrome/Chromium browser via Chrome DevTools Protocol.

Automatic discovery reads the ``DevToolsActivePort`` file that a known browser
profile keeps once its owner turns remote debugging on (Chrome offers that toggle
at ``chrome://inspect/#remote-debugging``). A browser started with
``--remote-debugging-port`` is used only through an explicit
``QLIX_CHROME_CDP_URL`` override, and qlix does not probe 9222 or other
conventional ports on its own. Only loopback CDP endpoints are accepted.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .terminal_page import canonical_origin, match_qlik_tab_url


class CdpPageError(RuntimeError):
    """The attached Chrome CDP tab could not be evaluated safely."""


class CdpUnavailableError(CdpPageError):
    """No local Chrome remote-debugging endpoint is reachable."""


OPEN_TIMEOUT_SECONDS = 15


class CdpPageUnavailableError(CdpPageError):
    """The attached Chrome connection is gone."""


class AmbiguousChromeCdpError(ValueError):
    """Several distinct local browsers expose CDP, so no candidate can be attached."""


def _is_loopback_ws(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "ws"
        and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        and parsed.port is not None
        and 1 <= parsed.port <= 65535
        and parsed.path.startswith("/devtools/")
    )


def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _devtools_active_port_candidates() -> list[tuple[str, Path]]:
    home = Path.home()
    if sys.platform == "darwin":
        app_support = home / "Library/Application Support"
        return [
            ("Google Chrome", app_support / "Google/Chrome/DevToolsActivePort"),
            ("Google Chrome Canary", app_support / "Google/Chrome Canary/DevToolsActivePort"),
            ("Chromium", app_support / "Chromium/DevToolsActivePort"),
            (
                "Brave",
                app_support / "BraveSoftware/Brave-Browser/DevToolsActivePort",
            ),
            ("Microsoft Edge", app_support / "Microsoft Edge/DevToolsActivePort"),
        ]
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return [
        ("Google Chrome", config / "google-chrome/DevToolsActivePort"),
        ("Chromium", config / "chromium/DevToolsActivePort"),
        ("Brave", config / "BraveSoftware/Brave-Browser/DevToolsActivePort"),
        ("Microsoft Edge", config / "microsoft-edge/DevToolsActivePort"),
    ]


def _read_devtools_active_port(path: Path) -> str | None:
    try:
        lines = [
            line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    except OSError:
        return None
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0])
    except ValueError:
        return None
    ws_path = lines[1]
    if not (1 <= port <= 65535) or not ws_path.startswith("/devtools/"):
        return None
    if not _port_open("127.0.0.1", port):
        return None
    url = f"ws://127.0.0.1:{port}{ws_path}"
    return url if _is_loopback_ws(url) else None


def _probe_http_cdp(port: int, timeout: float = 0.4) -> str | None:
    if not _port_open("127.0.0.1", port, timeout=timeout):
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/json/version")
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        payload = json.loads(resp.read(65536))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    ws_url = payload.get("webSocketDebuggerUrl") if isinstance(payload, dict) else None
    if isinstance(ws_url, str) and _is_loopback_ws(ws_url):
        return ws_url
    return None


def discover_chrome_cdp() -> tuple[str, str] | None:
    """Return a local browser's ``(loopback CDP WebSocket URL, label)``, or ``None``.

    Automatic discovery reads only the ``DevToolsActivePort`` files of known
    browser profile directories, so the endpoint comes from a profile whose owner
    turned remote debugging on. The label names that candidate; it does not prove
    which browser holds the Qlik session. Without an override qlix probes no port:
    another local process may listen on a conventional one and answer as Chrome.
    """
    override = os.environ.get("QLIX_CHROME_CDP_URL", "").strip()
    if override:
        if _is_loopback_ws(override):
            return override, "QLIX_CHROME_CDP_URL"
        parsed = urlsplit(override)
        if (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.port is not None
        ):
            found = _probe_http_cdp(parsed.port)
            return None if found is None else (found, "QLIX_CHROME_CDP_URL")
        raise ValueError("QLIX_CHROME_CDP_URL must be a loopback ws:// or http:// URL.")
    running: list[tuple[str, str]] = []
    for label, path in _devtools_active_port_candidates():
        found = _read_devtools_active_port(path)
        if found is not None:
            running.append((label, found))
    if not running:
        return None
    if len({url for _label, url in running}) > 1:
        # A label names a candidate for the next attachment; it is not proof of
        # which browser holds the Qlik session, so never pick one here.
        labels = ", ".join(label for label, _url in running)
        raise AmbiguousChromeCdpError(
            f"Several local browsers expose Chrome remote debugging ({labels}). "
            "Open chrome://inspect/#remote-debugging in the browser you want and set "
            "QLIX_CHROME_CDP_URL to its ws:// endpoint, or close the other browsers."
        )
    label, url = running[0]
    return url, label


def discover_chrome_cdp_url() -> str | None:
    """Return a local loopback CDP WebSocket URL for a running Chrome, or None."""
    found = discover_chrome_cdp()
    return None if found is None else found[0]


class CdpPage:
    """Playwright-compatible ``evaluate`` adapter over a local Chrome CDP session."""

    def __init__(
        self,
        cdp_url: str,
        base_url: str,
        *,
        timeout_seconds: float = 150,
        sso_timeout_seconds: float = 180,
        open_if_missing: bool = True,
        hub_url: str | None = None,
    ) -> None:
        if not _is_loopback_ws(cdp_url):
            raise ValueError("Chrome CDP endpoint must be a loopback ws:// URL.")
        origin = canonical_origin(base_url)
        parsed = urlsplit(base_url)
        if (
            origin is None
            or any(char.isspace() or ord(char) < 32 for char in base_url)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("An HTTPS Qlik endpoint without credentials or query is required.")
        self.cdp_url = cdp_url
        self.base_url = base_url.rstrip("/")
        self.origin = origin
        self.timeout_seconds = timeout_seconds
        self.sso_timeout_seconds = sso_timeout_seconds
        if hub_url is not None:
            hint = urlsplit(hub_url)
            if (
                match_qlik_tab_url(hub_url, self.base_url) != 0
                or hint.username is not None
                or hint.password is not None
                or hint.query
                or hint.fragment
                or any(char.isspace() or ord(char) < 32 for char in hub_url)
            ):
                raise ValueError("Chrome Hub URL must belong to the configured Qlik endpoint.")
        self.hub_url = hub_url
        self.open_if_missing = open_if_missing
        self._socket: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._next_id = 0
        self._send_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._read_error: CdpPageUnavailableError | None = None
        self._session_id: str | None = None
        self._target_id: str | None = None

    async def connect(self) -> None:
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidHandshake
        except ImportError as exc:
            raise CdpUnavailableError(
                "Install qlix[direct] (websockets) to attach via Chrome remote debugging."
            ) from exc

        class LocalConnect(connect):  # type: ignore[misc]
            def process_redirect(self, exc: Exception) -> Exception:
                return exc

        try:
            self._socket = await LocalConnect(
                self.cdp_url,
                open_timeout=OPEN_TIMEOUT_SECONDS,
                close_timeout=3,
                max_size=32 * 1024 * 1024,
                proxy=None,
            )
        except TimeoutError as exc:
            raise CdpUnavailableError(
                f"Opening the Chrome DevTools connection timed out after {OPEN_TIMEOUT_SECONDS} s. "
                "Approve the attachment in Chrome if prompted, then retry."
            ) from exc
        except (InvalidHandshake, OSError) as exc:
            problem = (
                "The Chrome DevTools WebSocket handshake failed."
                if isinstance(exc, InvalidHandshake)
                else "Could not reach the Chrome DevTools endpoint."
            )
            raise CdpUnavailableError(
                f"{problem} Check chrome://inspect/#remote-debugging in the intended browser. "
                "If using QLIX_CHROME_CDP_URL, verify it points to that browser."
            ) from exc

        self._reader = asyncio.create_task(self._read_loop())
        try:
            target_id = await self._select_or_open_target()
            attached = await self._send(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
                timeout=15,
            )
            session_id = attached.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise CdpPageError("Chrome CDP did not return a session ID for the Qlik tab.")
            self._target_id = target_id
            self._session_id = session_id
            await self._wait_for_qlik_document()
            await self.evaluate("() => location.origin")
        except BaseException:  # cancellation must release the socket too
            await self.close()
            raise

    async def _wait_for_qlik_document(self) -> None:
        """Wait until the attached tab's document, not just its listed URL, is on Qlik.

        ``Target.getTargets`` reports a tab's pending URL, so a freshly opened Hub tab
        matches while its document is still ``about:blank`` or an identity-provider
        redirect. Evaluating then would fail the origin guard.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.sso_timeout_seconds
        while True:
            href: object = None
            try:
                reply = await self._send(
                    "Runtime.evaluate",
                    {"expression": "location.href", "returnByValue": True},
                    session_id=self._session_id,
                    timeout=15,
                )
                remote = reply.get("result")
                href = remote.get("value") if isinstance(remote, dict) else None
            except CdpPageUnavailableError:
                raise
            except CdpPageError:
                pass  # navigation in progress destroys the execution context
            if isinstance(href, str) and match_qlik_tab_url(href, self.base_url) is not None:
                return
            if loop.time() >= deadline:
                raise CdpPageError(
                    "Timed out waiting for the Chrome tab to reach the Qlik Hub; "
                    "finish sign-in in that tab and retry."
                )
            await asyncio.sleep(0.5)

    async def _select_or_open_target(self) -> str:
        target_id = await self._find_matching_target()
        if target_id is not None:
            return target_id
        if not self.open_if_missing:
            raise CdpPageError("No signed-in Chrome tab matches this Qlik URL.")
        hub_url = self.hub_url or f"{self.base_url}/hub/"
        created = await self._send("Target.createTarget", {"url": hub_url}, timeout=15)
        created_id = created.get("targetId")
        if not isinstance(created_id, str) or not created_id:
            raise CdpPageError("Chrome CDP could not open a Hub tab.")
        # Only attach to the tab we created, even if other tabs navigate to the
        # same Hub while this one is still signing in.
        return created_id

    async def _find_matching_target(self) -> str | None:
        result = await self._send("Target.getTargets", {}, timeout=10)
        infos = result.get("targetInfos")
        if not isinstance(infos, list):
            return None
        exact: list[str] = []
        candidates: list[tuple[int, str]] = []
        hub_path = urlsplit(self.hub_url).path.rstrip("/") if self.hub_url else None
        for info in infos:
            if not isinstance(info, dict) or info.get("type") != "page":
                continue
            target_id = info.get("targetId")
            tab_url = info.get("url")
            if not isinstance(target_id, str) or not isinstance(tab_url, str):
                continue
            rank = match_qlik_tab_url(tab_url, self.base_url)
            if rank is None:
                continue
            candidates.append((rank, target_id))
            if hub_path is not None and rank == 0:
                tab = urlsplit(tab_url)
                if tab.path.rstrip("/") == hub_path and not (tab.query or tab.fragment):
                    exact.append(target_id)
        if not candidates:
            return None
        if self.hub_url is not None:
            if len(exact) == 1:
                return exact[0]
            if len(candidates) > 1 and self.open_if_missing:
                return None
        candidates.sort()
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            raise CdpPageError("Multiple matching Chrome tabs; keep one intended Hub tab open.")
        return candidates[0][1]

    def _fail_pending(self, error: CdpPageUnavailableError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CdpPageUnavailableError(str(error)))

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._socket.recv()
                message = json.loads(raw)
                if not isinstance(message, dict):
                    continue
                msg_id = message.get("id")
                if type(msg_id) is int:
                    future = self._pending.get(msg_id)
                    if future is not None and not future.done():
                        future.set_result(message)
        except Exception:
            error = CdpPageUnavailableError("Chrome CDP connection closed.")
            self._read_error = error
            self._fail_pending(error)

    async def _send(
        self,
        method: str,
        params: dict[str, Any],
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self._next_id += 1
        msg_id = self._next_id
        payload: dict[str, Any] = {"id": msg_id, "method": method, "params": params}
        if session_id is not None:
            payload["sessionId"] = session_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout or self.timeout_seconds):
                async with self._send_lock:
                    if self._read_error is not None:
                        raise CdpPageUnavailableError(str(self._read_error))
                    if self._socket is None:
                        raise CdpPageUnavailableError("Chrome CDP connection is not open.")
                    self._pending[msg_id] = future
                    try:
                        await self._socket.send(json.dumps(payload))
                    except Exception as exc:
                        error = CdpPageUnavailableError("Chrome CDP connection closed.")
                        self._read_error = error
                        self._fail_pending(error)
                        raise error from exc
                reply = await future
        except TimeoutError as exc:
            raise CdpPageError(f"Chrome CDP request {method} timed out.") from exc
        finally:
            self._pending.pop(msg_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        if "error" in reply:
            err = reply["error"]
            msg = err.get("message") if isinstance(err, dict) else None
            raise CdpPageError(
                msg if isinstance(msg, str) and msg else f"Chrome CDP {method} failed."
            )
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if self._session_id is None:
            raise CdpPageError("Chrome CDP tab is not attached.")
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
        reply = await self._send(
            "Runtime.evaluate",
            {
                "expression": script,
                "awaitPromise": True,
                "returnByValue": True,
            },
            session_id=self._session_id,
            timeout=self.timeout_seconds,
        )
        if "exceptionDetails" in reply:
            raise CdpPageError("In-page evaluation threw an exception.")
        remote = reply.get("result")
        value = remote.get("value") if isinstance(remote, dict) else None
        if not isinstance(value, dict) or not isinstance(value.get("__qlikCtlOk"), bool):
            raise CdpPageError("Chrome CDP returned an invalid evaluation response.")
        if value["__qlikCtlOk"] is not True:
            message = value.get("error")
            raise CdpPageError(
                message if isinstance(message, str) and message else "In-page evaluation failed."
            )
        return value.get("value")

    async def close(self) -> None:
        session_id = self._session_id
        self._session_id = None
        if session_id is not None and self._socket is not None and self._read_error is None:
            with suppress(Exception):
                await self._send("Target.detachFromTarget", {"sessionId": session_id}, timeout=2)
        error = self._read_error
        if error is None:
            error = CdpPageUnavailableError("Chrome CDP connection closed.")
            self._read_error = error
        self._fail_pending(error)
        reader = self._reader
        self._reader = None
        if reader is not None:
            reader.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reader
        sock = self._socket
        self._socket = None
        if sock is not None:
            with suppress(Exception):
                await sock.close()
