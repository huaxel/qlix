"""Shared Qlik Sense Engine JSON API client and guarded-change scaffolding.

Every Qlik script in this directory authenticates through the persistent
browser profile (see ``_browser_auth``) and then speaks the Engine JSON-RPC
protocol from inside that browser page. Before this module existed, each
script embedded its own copy of the WebSocket/JSON-RPC machinery as an inline
JavaScript blob. Those copies drifted (retry counts, error wording, timeout
handling) and none of them could be unit-tested.

This module centralizes the machinery so a change script is a small Python
program that:

1. validates the reviewed local structure snapshot offline (``SnapshotGuard``);
2. opens one authenticated Engine session (``engine_session``);
3. re-checks the live object definitions before writing;
4. writes through ``GenericObject.set_properties`` and saves with ``DoSave``;
5. re-reads the saved properties (and layout, when useful) to verify;
6. records a pre-change backup snapshot and a patch record locally.

It also covers the QRS REST API through the same authenticated page
(``browser_page`` + ``qrs_json``), e.g. for listing accessible apps.

Contract: Engine sessions are opened sequentially. Qlik allows at most five
parallel proxy (sign-in) sessions per user, and a proxy session outlives the
browser that opened it until the virtual-proxy inactivity timeout. Therefore
``browser_page`` ends its proxy session (``DELETE <base>/qps/user``) when it
closes, and every ``browser_page``/``engine_session`` opened inside an outer
``browser_page`` reuses that sign-in through a new tab instead of signing in
again. Wrap a script that opens several sessions in one ``browser_page``.
Never run several of these scripts concurrently; a refused session raises
``QlikSessionLimitError`` and must not be retried in a loop.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import re
import secrets
import shutil
import string
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from .chrome_cdp import CdpPageUnavailableError
from .session_objects import read_session_layout
from .terminal_page import TerminalPageUnavailableError

# A cell position on a sheet grid: (col, row, colspan, rowspan).
Cell = tuple[int, int, int, int]


class QlikEngineError(RuntimeError):
    """A Qlik Engine JSON-RPC call failed.

    The printable message carries safe diagnostic context (method, engine
    error code, fixed engine text). Unsanitized server content, when
    captured, is kept on ``detail`` — a private channel that must not be
    written to terminal logs or snapshot artifacts.
    """

    detail: str | None = None


def _created_id(result: Any, properties: Mapping[str, Any], method: str) -> str:
    """Resolve the new object id from a Create* response, with a request fallback."""
    returning = result.get("qReturn", {}) if isinstance(result, dict) else {}
    generic_id = returning.get("qGenericId") or (properties.get("qInfo") or {}).get("qId", "")
    if not generic_id:
        raise QlikEngineError(f"{method} returned no object id.")
    return generic_id


class QlikSessionLimitError(QlikEngineError):
    """Qlik refused the Engine session because the user session limit was reached.

    ``qlik_session_limit`` marks the error class for callers that must not attempt
    cleanup after the session is gone: destroying anything through a refused session
    would raise again and mask the original refusal.
    """

    qlik_session_limit = True


class QlikApiError(RuntimeError):
    """A QRS REST request through the authenticated page failed.

    The printable message carries the HTTP status only; the response body
    is kept on ``detail`` — a private channel that must not be written to
    terminal logs or snapshot artifacts.
    """

    detail: str | None = None


_SESSION_LIMIT_MARKER = "code 1001"


def _translate_error(message: str) -> QlikEngineError:
    """Classify a failure surfaced by the in-page shim or page transport.

    Only the first line of the shim's rejection is printable; any further
    lines are unsanitized server content and move to the private ``detail``
    attribute instead of the exception message.
    """
    public, _, detail = message.partition("\n")
    if _SESSION_LIMIT_MARKER in message:
        error: QlikEngineError = QlikSessionLimitError(public)
    else:
        error = QlikEngineError(public)
    error.detail = detail or None
    return error


_MISSING_OBJECT_DIAGNOSTICS = frozenset(
    {
        "object not found",
        "object does not exist",
        "no such object",
        "unknown object",
        "locerr_generic_object_not_found",
    }
)


def is_not_found_error(error: Exception, *, method: str | None = None) -> bool:
    """Recognize an explicit missing-object diagnostic, not a fragment of another error."""
    if not isinstance(error, QlikEngineError) or isinstance(error, QlikSessionLimitError):
        return False
    message = str(error).strip()
    if "1001" in message:
        return False
    reported, wrapped, body = message.partition(" failed: ")
    if wrapped:
        if not re.fullmatch(r"Get[A-Za-z0-9]+", reported) or method not in (None, reported):
            return False
        method, message = reported, body
    # Only remove the wrappers emitted by EngineSession, Playwright and our browser shim.
    # Do not use a private diagnostic body or infer absence from a numeric RPC error code.
    message = message.removeprefix("Page.evaluate: ").removeprefix("Error: ")
    message = re.sub(r"^Qlik Engine RPC error \(code -?[0-9]+\): ", "", message)
    diagnostic = message.lower().removesuffix(".")
    return (
        diagnostic in _MISSING_OBJECT_DIAGNOSTICS
        or (method in (None, "GetMeasure") and diagnostic == "measure not found")
        or (method in (None, "GetDimension") and diagnostic == "dimension not found")
    )


def _is_missing_object_ref(ref: object) -> bool:
    """Qlik answers a lookup for a missing object with null qHandle and qType.

    Qlik's own client maps exactly this shape to "Object not found". A null handle
    with a type, or any other populated field, stays indeterminate.
    """
    return (
        isinstance(ref, dict)
        and ref.keys() >= {"qHandle", "qType"}
        and ref.keys() <= {"qHandle", "qType", "qGenericType", "qGenericId"}
        and ref["qHandle"] is None
        and ref["qType"] is None
        and all(ref.get(key) in (None, "") for key in ("qGenericType", "qGenericId"))
    )


def app_patch_path(base_path: Path, app_id: str) -> Path:
    """Return an app-scoped patch path: <dir>/<stem>_<app_id><suffix>."""
    require(
        bool(app_id) and all(c in string.ascii_letters + string.digits + "-_" for c in app_id),
        "App ID must contain only letters, digits, hyphens, and underscores.",
    )
    return base_path.with_name(f"{base_path.stem}_{app_id}{base_path.suffix}")


def capture_property_states(properties: Any, paths: list[list[Any]]) -> list[dict[str, Any]]:
    """Capture exact changed fields, including absent vs null, for guarded rollback."""
    states = []
    for path in paths:
        node = properties
        try:
            for step in path:
                node = node[step]
        except (KeyError, IndexError, TypeError):
            # TypeError covers None (or otherwise non-subscriptable)
            # intermediates: recorded as absent, not crashed on.
            states.append({"path": path, "present": False})
        else:
            states.append({"path": path, "present": True, "value": copy.deepcopy(node)})
    return states


def check_property_states(properties: Any, states: list[dict[str, Any]], context: str) -> None:
    """Refuse rollback after any changed-field drift; never restore stale snapshots."""
    require(
        capture_property_states(properties, [state["path"] for state in states]) == states,
        f"{context} drifted post-apply; refusing to revert.",
    )


def restore_property_states(properties: Any, states: list[dict[str, Any]]) -> None:
    """Restore captured fields only, leaving unrelated live edits intact."""
    for state in states:
        node = properties
        try:
            for step in state["path"][:-1]:
                node = node[step]
        except (KeyError, IndexError, TypeError):
            if not state["present"]:
                continue  # The absent field is already absent with its parent.
            raise
        key = state["path"][-1]
        if state["present"]:
            if not isinstance(node, dict):
                raise KeyError(key)
            node[key] = copy.deepcopy(state["value"])
        elif isinstance(node, dict):
            node.pop(key, None)
        # Otherwise the absent field is already absent with its null parent.


# Fixed JavaScript shim injected into the authenticated Qlik page. It owns the
# only WebSocket, frames JSON-RPC, and surfaces suspected session-limit refusal.
# A failed or ambiguous production handshake never opens a replacement socket.
_ENGINE_SHIM_JS = """
(() => {
  if (window.__qlikEngine) return;
  // Test overrides via window.__qlikShimConfig (used by the Node harness);
  // production defaults apply when the config is absent.
  const _config = window.__qlikShimConfig || {};
  const MAX_ATTEMPTS = _config.maxAttempts ?? 1;
  const HANDSHAKE_TIMEOUT_MS = _config.handshakeTimeoutMs ?? 120000;
  const CLOSE_TIMEOUT_MS = _config.closeTimeoutMs ?? 3000;
  const RPC_TIMEOUT_MS = _config.rpcTimeoutMs ?? 30000;
  const RETRY_BASE_MS = _config.retryBaseMs ?? 500;
  const RETRY_CAP_MS = _config.retryCapMs ?? 4000;
  let ws = null;
  let cancelHandshake = null;
  let nextId = 1;
  const pending = new Map();

  function failPending(message) {
    for (const call of pending.values()) {
      clearTimeout(call.timer);
      call.reject(new Error(message));
    }
    pending.clear();
  }

  window.__qlikEngine = {
    open(websocketUrl) {
      if (ws && ws.readyState !== WebSocket.CLOSED) {
        return Promise.reject(new Error("Previous Engine WebSocket is not closed; no new socket opened"));
      }
      return new Promise((resolve, reject) => {
        let attempt = 0;
        let connected = false;
        let handshakeDone = false;
        let retryTimer = null;
        const deadline = setTimeout(
          () => settle(new Error("Timed out connecting to the Qlik Engine API")),
          HANDSHAKE_TIMEOUT_MS
        );
        function finishHandshake() {
          handshakeDone = true;
          cancelHandshake = null;
          clearTimeout(deadline);
          if (retryTimer) clearTimeout(retryTimer);
        }
        function settle(error, closeSocket = true) {
          if (handshakeDone) return;
          finishHandshake();
          if (closeSocket) {
            try { if (ws) ws.close(); } catch (_) {}
          }
          reject(error);
        }
        // Explicit close owns the socket close handshake; only stop retries here.
        cancelHandshake = () => settle(new Error("The engine session was closed"), false);
        function connect() {
          if (handshakeDone) return;
          attempt += 1;
          try {
            ws = new WebSocket(websocketUrl);
          } catch (error) {
            settle(error);
            return;
          }
          ws.onclose = (event) => {
            if (connected) {
              failPending(`The Qlik Engine WebSocket closed mid-session (code ${event.code})`);
              return;
            }
            if (handshakeDone) return; // already rejected: never schedule zombie retries
            if (event.code === 1001) {
              // Retrying a session-limit refusal burns more sessions; stop early.
              settle(new Error(
                "Qlik refused the Engine session (close code 1001): the per-user "
                + "parallel-session limit is likely reached. Stop retrying; wait for the "
                + "virtual-proxy inactivity timeout or end another session first."
              ));
              return;
            }
            if (attempt < MAX_ATTEMPTS) {
              retryTimer = setTimeout(connect, Math.min(RETRY_BASE_MS * attempt, RETRY_CAP_MS));
              return;
            }
            settle(new Error(
              `Qlik Engine WebSocket closed before connecting `
              + `(code ${event.code}, attempts ${attempt})`
            ));
          };
          ws.onmessage = (event) => {
            if (handshakeDone && !connected) return;
            let message;
            try { message = JSON.parse(event.data); }
            catch (_) {
              if (connected) {
                failPending("The Qlik Engine sent an invalid JSON message");
                try { ws.close(); } catch (_) {}
              } else {
                settle(new Error("The Qlik Engine sent an invalid JSON message"));
              }
              return;
            }
            if (message.method === "OnConnected") {
              if (handshakeDone) return;
              connected = true;
              finishHandshake();
              resolve(true);
              return;
            }
            if (message.id !== undefined && pending.has(message.id)) {
              const call = pending.get(message.id);
              pending.delete(message.id);
              clearTimeout(call.timer);
              if (message.error) {
                // Only the code and the fixed engine message go in the printable
                // first line; the complete error object (with server-supplied
                // parameters) stays on the second line, which Python moves to
                // the private ``detail`` attribute instead of the message.
                const engineError = new Error(
                  "Qlik Engine RPC error (code " + message.error.code + "): "
                  + (message.error.message || "no engine message")
                  + "\\n" + JSON.stringify(message.error)
                );
                call.reject(engineError);
              }
              else call.resolve(message.result);
            }
          };
        }
        connect();
      });
    },
    rpc(handle, method, params = [], timeoutMs = null) {
      return new Promise((resolve, reject) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          reject(new Error("The Qlik Engine WebSocket is not open"));
          return;
        }
        const id = nextId++;
        const timer = setTimeout(() => {
          pending.delete(id);
          reject(new Error(`Qlik Engine API timeout: ${method}`));
        }, timeoutMs || RPC_TIMEOUT_MS);
        pending.set(id, {resolve, reject, timer});
        try {
          ws.send(JSON.stringify({jsonrpc: "2.0", id, handle, method, params}));
        } catch (error) {
          pending.delete(id);
          clearTimeout(timer);
          reject(error instanceof Error ? error : new Error(String(error)));
        }
      });
    },
    async close() {
      cancelHandshake?.();
      const socket = ws;
      if (
        !socket
        || (typeof socket.readyState === "number" && socket.readyState === WebSocket.CLOSED)
      ) {
        failPending("The engine session was closed");
        return;
      }
      // Complete the WebSocket close handshake before the browser context is
      // torn down. Closing the page immediately can turn this into an abrupt
      // transport loss and leave the Engine session counted until proxy expiry.
      await new Promise((resolve) => {
        let settled = false;
        const previousOnClose = socket.onclose;
        let timer;
        const finish = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (socket.onclose === onClose) socket.onclose = previousOnClose;
          resolve();
        };
        const onClose = (event) => {
          try {
            if (previousOnClose) previousOnClose(event);
          } finally {
            finish();
          }
        };
        socket.onclose = onClose;
        timer = setTimeout(finish, CLOSE_TIMEOUT_MS);
        try { socket.close(); } catch (_) { finish(); }
      });
      failPending("The engine session was closed");
    },
  };
})();
"""


class Transport(Protocol):
    """Minimal transport contract; unit tests substitute a fake."""

    async def open(self, websocket_url: str) -> Any: ...

    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> Any: ...

    async def close(self) -> None: ...


class BrowserEngineTransport:
    """Bridge Python to the fixed in-page shim via ``page.evaluate``.

    The shim is installed once per page. Every JSON-RPC call is one
    ``page.evaluate`` round-trip; the WebSocket itself never leaves the
    authenticated browser context, so no cookies or session tokens are copied
    into Python.
    """

    def __init__(self, page: Any, *, rpc_timeout_ms: int | None = None) -> None:
        if rpc_timeout_ms is not None and rpc_timeout_ms <= 0:
            raise ValueError("rpc_timeout_ms must be positive.")
        self._page = page
        self._rpc_timeout_ms = rpc_timeout_ms
        self._installed = False

    async def _ensure_shim(self) -> None:
        if not self._installed:
            if self._rpc_timeout_ms is not None:
                await self._page.evaluate(
                    "(timeoutMs) => { window.__qlikShimConfig = { "
                    "...(window.__qlikShimConfig || {}), rpcTimeoutMs: timeoutMs }; }",
                    self._rpc_timeout_ms,
                )
            await self._page.evaluate(_ENGINE_SHIM_JS)
            self._installed = True

    async def open(self, websocket_url: str) -> Any:
        await self._ensure_shim()
        try:
            return await self._page.evaluate(
                "(url) => window.__qlikEngine.open(url)", websocket_url
            )
        except TerminalPageUnavailableError:
            raise
        except CdpPageUnavailableError:
            # A lost CDP socket is a connection state, not an Engine error; the
            # broker disconnects the connection when it sees this type.
            raise
        except Exception as error:
            raise _translate_error(str(error)) from error

    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> Any:
        payload = [handle, method, params if params is not None else [], timeout_ms]
        try:
            return await self._page.evaluate(
                "([handle, method, params, timeoutMs]) =>"
                " window.__qlikEngine.rpc(handle, method, params, timeoutMs)",
                payload,
            )
        except TerminalPageUnavailableError:
            raise
        except CdpPageUnavailableError:
            raise
        except Exception as error:
            raise _translate_error(str(error)) from error

    async def close(self) -> None:
        with suppress(Exception):
            await self._page.evaluate("() => window.__qlikEngine.close()")
        # the browser context close cleans up regardless


class EngineSession:
    """One JSON-RPC session against a Qlik engine."""

    def __init__(
        self,
        transport: Transport,
        websocket_url: str,
        *,
        on_rpc_session_limit: Callable[[], None] | None = None,
    ) -> None:
        self._transport = transport
        self.websocket_url = websocket_url
        self._on_rpc_session_limit = on_rpc_session_limit
        self._connected = False

    async def connect(self) -> EngineSession:
        try:
            await self._transport.open(self.websocket_url)
        except BaseException:
            # __aexit__ never runs when __aenter__ fails. Release any partial
            # connection here, preserving the original error or cancellation.
            with suppress(Exception, asyncio.CancelledError):
                await self.close()
            raise
        self._connected = True
        return self

    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> Any:
        if not self._connected:
            raise QlikEngineError("The engine session is not connected; call connect() first.")
        try:
            return await self._transport.rpc(handle, method, params or [], timeout_ms)
        except QlikSessionLimitError as exc:
            if self._on_rpc_session_limit is not None:
                self._on_rpc_session_limit()
            wrapped: QlikEngineError = QlikSessionLimitError(f"{method} failed: {exc}")
            wrapped.detail = exc.detail
            raise wrapped from exc
        except QlikEngineError as exc:
            wrapped = QlikEngineError(f"{method} failed: {exc}")
            wrapped.detail = exc.detail
            raise wrapped from exc

    async def open_doc(self, app_id: str) -> Document:
        """Open an existing app and return its document handle."""
        opened = await self.rpc(-1, "OpenDoc", [app_id])
        handle = ((opened or {}).get("qReturn") or {}).get("qHandle")
        if handle is None:
            raise QlikEngineError(f"OpenDoc did not return a handle for app {app_id}.")
        return Document(self, handle, app_id)

    async def close(self) -> None:
        self._connected = False
        await self._transport.close()

    async def __aenter__(self) -> EngineSession:
        return await self.connect()

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()


class GenericObject:
    """Handle to one engine object (sheet, chart, KPI, master item, ...)."""

    def __init__(self, session: EngineSession, handle: int, object_id: str | None = None) -> None:
        self._session = session
        self.handle = handle
        self.id = object_id

    async def get_properties(self) -> dict[str, Any]:
        result = await self._session.rpc(self.handle, "GetProperties")
        return result.get("qProp", result)

    async def set_properties(self, properties: Mapping[str, Any]) -> None:
        await self._session.rpc(self.handle, "SetProperties", [properties])

    async def get_layout(self) -> dict[str, Any]:
        result = await self._session.rpc(self.handle, "GetLayout")
        return result["qLayout"]

    async def get_hypercube_data(
        self, path: str = "/qHyperCubeDef", pages: list[dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """Fetch hypercube data pages (resolved values incl. attribute expressions)."""
        request_pages = pages or [{"qTop": 0, "qLeft": 0, "qWidth": 10, "qHeight": 500}]
        result = await self._session.rpc(self.handle, "GetHyperCubeData", [path, request_pages])
        return result.get("qDataPages", [])

    async def resolved_id(self) -> str:
        """Read the object ID from its layout (for objects we just created)."""
        if self.id:
            return self.id
        layout = await self.get_layout()
        self.id = (layout.get("qInfo") or {}).get("qId")
        if not self.id:
            raise QlikEngineError("The engine did not report an object ID for this handle.")
        return self.id

    async def get_child_infos(self) -> list[dict[str, Any]]:
        """Enumerate direct children independently of sheet cells/list definitions."""
        result = await self._session.rpc(self.handle, "GetChildInfos")
        infos = result.get("qInfos")
        if not isinstance(infos, list):
            raise QlikEngineError("GetChildInfos did not return an inventory.")
        return infos

    async def create_child(
        self,
        properties: Mapping[str, Any],
        parent_properties: Mapping[str, Any] | None = None,
    ) -> str:
        """Create a child, optionally updating its parent in the same Engine call."""
        params = [properties]
        if parent_properties is not None:
            params.append(parent_properties)
        result = await self._session.rpc(self.handle, "CreateChild", params)
        return _created_id(result, properties, "CreateChild")


class Document:
    """Handle to one opened app document."""

    def __init__(self, session: EngineSession, handle: int, app_id: str) -> None:
        self._session = session
        self.handle = handle
        self.app_id = app_id

    async def list_objects(self) -> list[dict[str, Any]]:
        """Discover generic types, then list persistent objects of those literal types.

        GetObjects requires a non-empty type filter; it has no all-types wildcard.
        GetAllInfos supplies the complete generic type inventory, including extensions.
        """
        discovered = await self._session.rpc(self.handle, "GetAllInfos")
        infos = discovered.get("qInfos")
        if not isinstance(infos, list):
            raise QlikEngineError("GetAllInfos did not return an inventory.")
        ids: set[str] = set()
        types: set[str] = set()
        for info in infos:
            if not isinstance(info, dict):
                raise QlikEngineError("Invalid generic discovery entry.")
            key, kind = info.get("qId"), info.get("qType")
            if (
                not isinstance(key, str)
                or not key
                or key in ids
                or not isinstance(kind, str)
                or not kind
            ):
                raise QlikEngineError("Invalid or duplicate generic discovery ID/type.")
            ids.add(key)
            types.add(kind)
        if not types:
            return []
        result = await self._session.rpc(
            self.handle, "GetObjects", [{"qTypes": sorted(types), "qIncludeSessionObjects": False}]
        )
        items = result.get("qList")
        if not isinstance(items, list):
            raise QlikEngineError("GetObjects did not return an inventory.")
        return items

    async def get_app_layout(self) -> dict[str, Any]:
        """Read the app layout (title, reload time, flags); no model or row data."""
        result = await self._session.rpc(self.handle, "GetAppLayout")
        layout = result.get("qLayout") if isinstance(result, dict) else None
        if not isinstance(layout, dict):
            raise QlikEngineError("GetAppLayout did not return an app layout.")
        return layout

    async def get_app_properties(self) -> dict[str, Any]:
        """Read app properties, including whether section access is configured."""
        result = await self._session.rpc(self.handle, "GetAppProperties")
        properties = result.get("qProp") if isinstance(result, dict) else None
        if not isinstance(properties, dict):
            raise QlikEngineError("GetAppProperties did not return app properties.")
        return properties

    async def get_tables_and_keys(self) -> dict[str, Any]:
        """Read the table/field inventory and the Engine-reported associations.

        ``qSyntheticMode`` is true so synthetic keys and the linking tables the
        Engine builds are reported as part of the observed model, instead of being
        flattened into multiple connectors. System variables and profiling are not
        requested.
        """
        result = await self._session.rpc(self.handle, "GetTablesAndKeys", [{}, {}, 0, True, False])
        if not isinstance(result, dict) or not isinstance(result.get("qtr"), list):
            raise QlikEngineError("GetTablesAndKeys did not return a table inventory.")
        return result

    async def destroy_session_object(self, handle: GenericObject) -> None:
        """Destroy a session object and require the Engine to confirm it.

        A session object the Engine did not confirm removing stays alive for the rest of
        the session, so an unconfirmed reply is a leak, never a success.
        """
        reply = await self._session.rpc(
            self.handle, "DestroySessionObject", [await handle.resolved_id()]
        )
        if not isinstance(reply, dict) or reply.get("qSuccess") is not True:
            raise QlikEngineError(
                f"Engine did not confirm cleanup of session object {await handle.resolved_id()}."
            )

    async def list_master_ids(self) -> dict[str, list[str]]:
        """Enumerate master IDs with a never-persisted Engine session list."""
        listing = await self.create_session_object(
            {
                "qInfo": {"qType": "FrontendMasterInventory"},
                "qDimensionListDef": {"qType": "dimension", "qData": {}},
                "qMeasureListDef": {"qType": "measure", "qData": {}},
                "qAppObjectListDef": {"qType": "masterobject", "qData": {}},
            }
        )
        layout = await read_session_layout(listing, self.destroy_session_object)
        result: dict[str, list[str]] = {}
        for kind, key in (
            ("dimension", "qDimensionList"),
            ("measure", "qMeasureList"),
            ("masterobject", "qAppObjectList"),
        ):
            items = (layout.get(key) or {}).get("qItems")
            if not isinstance(items, list):
                raise QlikEngineError(f"Missing {kind} inventory.")
            ids = [(item.get("qInfo") or {}).get("qId") for item in items]
            if any(not isinstance(key, str) or not key for key in ids) or len(set(ids)) != len(ids):
                raise QlikEngineError(f"Invalid or duplicate {kind} IDs.")
            result[kind] = [key for key in ids if isinstance(key, str)]
        return result

    async def check_expression(self, expression: str) -> dict[str, Any]:
        """Ask the Engine to check expression syntax, fields, and dangerous references."""
        result = await self._session.rpc(self.handle, "CheckExpression", [expression, []])
        if not isinstance(result, dict):
            raise QlikEngineError("CheckExpression returned an invalid response.")
        for key in ("qErrorMsg", "qBadFieldNames", "qDangerousFieldNames"):
            if key not in result:
                raise QlikEngineError(f"CheckExpression omitted {key}.")
        if not isinstance(result["qErrorMsg"], str) or any(
            not isinstance(result[key], list) for key in ("qBadFieldNames", "qDangerousFieldNames")
        ):
            raise QlikEngineError("CheckExpression returned invalid result fields.")
        return result

    async def _lookup_exists(self, method: str, kind: str, key: str) -> bool:
        """A usable handle means present; unresolved lookups cannot authorize either branch."""
        try:
            result = await self._session.rpc(self.handle, method, [key])
        except QlikSessionLimitError:
            raise  # The session owner needs the typed refusal for its cooldown.
        except QlikEngineError as error:
            if is_not_found_error(error, method=method):
                return False
            # Unknown error text can contain the requested name or other private data.
            failure = QlikEngineError(f"{method} lookup failed; existence is unknown.")
            failure.detail = error.detail
            raise failure from error
        if isinstance(result, dict) and result.keys() == {"qReturn"}:
            ref = result["qReturn"]
            if ref is None or _is_missing_object_ref(ref):
                return False
            # GetBookmark takes a generic ID; variable and field lookups take names.
            if (
                isinstance(ref, dict)
                and ref.keys() <= {"qHandle", "qType", "qGenericType", "qGenericId"}
                and ref.get("qType", kind) == kind
                and (method != "GetBookmark" or ref.get("qGenericId", key) == key)
            ):
                handle = ref.get("qHandle")
                if type(handle) is int and handle > 0 and handle != self.handle:
                    return True
        raise QlikEngineError(f"{method} returned an indeterminate object lookup.")

    async def variable_exists(self, name: str) -> bool:
        """Check a variable by name without reading its definition or current value."""
        return await self._lookup_exists("GetVariableByName", "GenericVariable", name)

    async def field_exists(self, name: str) -> bool:
        """Check a field by name without retrieving its values or data."""
        return await self._lookup_exists("GetField", "Field", name)

    async def bookmark_exists(self, bookmark_id: str) -> bool:
        """Check bookmark access by ID without reading saved selections or variables."""
        return await self._lookup_exists("GetBookmark", "GenericBookmark", bookmark_id)

    async def get_object(self, object_id: str) -> GenericObject:
        result = await self._session.rpc(self.handle, "GetObject", [object_id])
        return GenericObject(self._session, result["qReturn"]["qHandle"], object_id)

    async def create_object(self, properties: Mapping[str, Any]) -> GenericObject:
        """Create an app object; its ID is resolved lazily from the layout."""
        created = await self._session.rpc(self.handle, "CreateObject", [properties])
        return GenericObject(self._session, created["qReturn"]["qHandle"])

    async def create_session_object(self, properties: Mapping[str, Any]) -> GenericObject:
        """Create a session-scoped object (never persisted, e.g. list defs)."""
        created = await self._session.rpc(self.handle, "CreateSessionObject", [properties])
        return GenericObject(self._session, created["qReturn"]["qHandle"])

    async def destroy_object(self, object_id: str) -> Any:
        return await self._session.rpc(self.handle, "DestroyObject", [object_id])

    async def destroy_measure(self, measure_id: str) -> Any:
        return await self._session.rpc(self.handle, "DestroyMeasure", [measure_id])

    async def destroy_dimension(self, dimension_id: str) -> Any:
        return await self._session.rpc(self.handle, "DestroyDimension", [dimension_id])

    async def clone_object(self, object_id: str) -> str:
        cloned = await self._session.rpc(self.handle, "CloneObject", [object_id])
        clone_id = (cloned or {}).get("qCloneId")
        if not clone_id:
            raise QlikEngineError(f"CloneObject did not return a clone ID for {object_id}.")
        return clone_id

    async def get_measure(self, measure_id: str) -> GenericObject:
        result = await self._session.rpc(self.handle, "GetMeasure", [measure_id])
        return GenericObject(self._session, result["qReturn"]["qHandle"], measure_id)

    async def get_dimension(self, dimension_id: str) -> GenericObject:
        result = await self._session.rpc(self.handle, "GetDimension", [dimension_id])
        return GenericObject(self._session, result["qReturn"]["qHandle"], dimension_id)

    async def create_library_dimension(self, properties: Mapping[str, Any]) -> str:
        """Create a master dimension; return its generic (library) id."""
        result = await self._session.rpc(self.handle, "CreateDimension", [properties])
        return _created_id(result, properties, "CreateDimension")

    async def create_library_measure(self, properties: Mapping[str, Any]) -> str:
        """Create a master measure; return its generic (library) id."""
        result = await self._session.rpc(self.handle, "CreateMeasure", [properties])
        return _created_id(result, properties, "CreateMeasure")

    async def do_save(self, timeout_ms: int | None = None) -> None:
        await save_document(self._session, self.handle, timeout_ms)


async def save_document(session: EngineSession, handle: int, timeout_ms: int | None = None) -> None:
    """Issue one DoSave. An unrecognized result proves neither persistence nor rollback."""
    result = await session.rpc(handle, "DoSave", [], timeout_ms)
    if not isinstance(result, dict) or result:
        raise QlikEngineError(
            "DoSave did not return the expected empty result; save outcome is unknown."
        )


def dict_contains(actual: Any, expected: Mapping[str, Any]) -> bool:
    """True when every expected leaf is present with the intended value.

    Nested dicts compare recursively so engine-added or preserved sibling
    keys do not fail the check; scalars and lists compare exactly.
    """
    if not isinstance(actual, dict):
        return False
    for key, value in expected.items():
        if key not in actual:
            return False
        current = actual[key]
        if isinstance(value, Mapping):
            if not dict_contains(current, value):
                return False
        elif current != value:
            return False
    return True


def cells_match(live_cells: Any, expected_cells: Any) -> bool:
    """True when the live cells equal the expected cells in full, in order.

    Each pair compares by recursive subset (``dict_contains``): keys the
    engine added to the live cell are tolerated, but any change to a stored
    property — geometry or otherwise — fails, so a same-geometry concurrent
    edit can no longer pass preflight and then be overwritten by a stored
    plan.
    """
    if not isinstance(live_cells, list) or not isinstance(expected_cells, list):
        return False
    if len(live_cells) != len(expected_cells):
        return False
    return all(
        dict_contains(live, expected)
        for live, expected in zip(live_cells, expected_cells, strict=True)
    )


def cell_layout(sheet_properties: Mapping[str, Any]) -> dict[str, Cell]:
    """Map cell name -> (col, row, colspan, rowspan) from sheet properties."""
    return {
        cell["name"]: (cell.get("col"), cell.get("row"), cell.get("colspan"), cell.get("rowspan"))
        for cell in sheet_properties.get("cells", [])
    }


def same_layout(actual: Mapping[str, Cell], expected: Mapping[str, Cell]) -> bool:
    """True when both layouts have exactly the same cells at the same positions."""
    return dict(actual) == dict(expected)


def grid_bounds(cell: Mapping[str, Any], *, grid_rows: int, grid_columns: int) -> dict[str, float]:
    """Percentage bounds dict matching Qlik's sheet-grid convention."""
    return {
        "x": cell["col"] / grid_columns * 100,
        "y": cell["row"] / grid_rows * 100,
        "width": cell["colspan"] / grid_columns * 100,
        "height": cell["rowspan"] / grid_rows * 100,
    }


def position_cell(
    cell: dict[str, Any],
    col: int,
    row: int,
    colspan: int,
    rowspan: int,
    *,
    grid_rows: int,
    grid_columns: int,
) -> dict[str, Any]:
    """Reposition a sheet cell in place and recompute its percentage bounds."""
    cell.update(col=col, row=row, colspan=colspan, rowspan=rowspan)
    cell["bounds"] = grid_bounds(cell, grid_rows=grid_rows, grid_columns=grid_columns)
    return cell


def check_grid(cells: list[dict[str, Any]], cols: int, rows: int) -> list[str]:
    """Report out-of-grid and overlapping sheet cells; empty means the grid is valid."""
    issues = []
    for cell in cells:
        col, row = cell.get("col", 0), cell.get("row", 0)
        span_c, span_r = cell.get("colspan", 1), cell.get("rowspan", 1)
        if col < 0 or row < 0 or col + span_c > cols or row + span_r > rows:
            issues.append(f"out-of-grid {cell.get('name')}")
    for i, first in enumerate(cells):
        for second in cells[i + 1 :]:
            a = (
                first.get("col", 0),
                first.get("row", 0),
                first.get("colspan", 1),
                first.get("rowspan", 1),
            )
            b = (
                second.get("col", 0),
                second.get("row", 0),
                second.get("colspan", 1),
                second.get("rowspan", 1),
            )
            if (
                a[0] < b[0] + b[2]
                and b[0] < a[0] + a[2]
                and a[1] < b[1] + b[3]
                and b[1] < a[1] + a[3]
            ):
                issues.append(f"overlap {first.get('name')} x {second.get('name')}")
    return issues


def require(condition: bool, message: str) -> None:
    """Fail the script with a clear refusal message when a guard trips."""
    if not condition:
        raise SystemExit(message)


async def child_objects(doc: Document, sheet: GenericObject) -> list[dict[str, Any]]:
    """Enumerate a sheet's children as ``[{id, properties}]`` in listed order."""
    layout = await sheet.get_layout()
    items = (layout.get("qChildList") or {}).get("qItems") or []
    objects: list[dict[str, Any]] = []
    for item in items:
        object_id = (item.get("qInfo") or {}).get("qId")
        if not object_id:
            continue
        child = await doc.get_object(object_id)
        objects.append({"id": object_id, "properties": await child.get_properties()})
    return objects


async def verify_sheet_layout(
    sheet: GenericObject,
    expected_cells: Mapping[str, Cell],
    message: str = "The saved sheet layout differs from the expected cells.",
) -> None:
    """Re-read a sheet's properties and require the exact expected cell grid."""
    properties = await sheet.get_properties()
    actual = cell_layout(properties)
    require(same_layout(actual, expected_cells), message)


def load_snapshot(path: Path, *, app_id: str | None = None) -> dict[str, Any]:
    """Load a reviewed structure snapshot produced by ``inspect_app.py``."""
    if not path.exists():
        raise SystemExit(f"Missing {path}; run inspect_app.py first.")
    structure = json.loads(path.read_text(encoding="utf-8"))
    if app_id is not None and structure.get("appId") != app_id:
        raise SystemExit(f"The structure snapshot {path} belongs to a different app.")
    return structure


class SnapshotGuard:
    """Offline validation of the reviewed structure snapshot.

    Guards compare expectations against the *reviewed snapshot* only. Scripts
    must re-verify the same expectations against live properties before any
    write, because the app may have changed since the snapshot was taken.
    """

    def __init__(self, structure: Mapping[str, Any], app_id: str) -> None:
        require(
            structure.get("appId") == app_id, "The structure snapshot belongs to a different app."
        )
        self.structure = dict(structure)
        self.app_id = app_id
        self.sheets = {sheet.get("id"): sheet for sheet in structure.get("sheets", [])}
        self.library = {item.get("id"): item for item in structure.get("libraryObjects", [])}

    def sheet(self, sheet_id: str) -> dict[str, Any]:
        sheet = self.sheets.get(sheet_id)
        require(sheet is not None, f"Sheet {sheet_id} is missing from the reviewed snapshot.")
        assert sheet is not None  # require() raised; narrow for mypy.
        return sheet

    def sheet_by_title(self, title: str) -> dict[str, Any]:
        for sheet in self.structure.get("sheets", []):
            if sheet.get("title") == title:
                return sheet
        raise SystemExit(f"Sheet {title!r} is missing from the reviewed snapshot.")

    def object(self, sheet_id: str, object_id: str) -> dict[str, Any]:
        sheet = self.sheet(sheet_id)
        obj = next(
            (item for item in sheet.get("visualizations", []) if item.get("id") == object_id), None
        )
        require(
            obj is not None,
            f"Object {object_id} is missing from sheet {sheet_id} in the reviewed snapshot.",
        )
        assert obj is not None  # require() raised; narrow for mypy.
        return obj

    def assert_layout(self, sheet_id: str, expected_cells: Mapping[str, Cell]) -> None:
        actual = cell_layout(self.sheet(sheet_id).get("properties", {}))
        require(
            same_layout(actual, expected_cells),
            "The reviewed sheet layout differs from the expected cells; re-inspect before changing it.",
        )

    def master_measure(self, library_id: str) -> dict[str, Any]:
        item = self.library.get(library_id)
        require(
            item is not None, f"Master measure {library_id} is missing from the reviewed snapshot."
        )
        assert item is not None  # require() raised; narrow for mypy.
        require(
            item.get("type") == "measure",
            f"Library object {library_id} is not a measure in the reviewed snapshot.",
        )
        return item.get("properties", {}).get("qMeasure", {})


def unique_path(path: Path) -> Path:
    """Return path itself when free, else the first -NN suffixed variant that is free."""
    if not path.exists():
        return path
    counter = 0
    while True:
        counter += 1
        candidate = path.with_name(f"{path.stem}-{counter:02d}{path.suffix}")
        if not candidate.exists():
            return candidate


def backup_snapshot(structure_path: Path, change_slug: str) -> Path:
    """Copy the current snapshot next to itself using the established naming.

    The first backup keeps the historical timestamped name; a colliding name
    (e.g. two backups within the same second) gets a -NN suffix so earlier
    evidence is never overwritten.
    """
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = unique_path(
        structure_path.with_name(
            f"{structure_path.stem}.before-{change_slug}-{timestamp}{structure_path.suffix}"
        )
    )
    shutil.copy2(structure_path, backup_path)
    return backup_path


def write_private_text(path: Path, payload: str) -> None:
    """Write text through a private, fsynced temporary file, published atomically.

    The published file is mode 0600: local artifacts derived from the live
    app (snapshots, backups, patch records) stay readable only by the owner.
    """
    import os
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_private_json(path: Path, record: Mapping[str, Any]) -> None:
    """Write a JSON artifact with stable formatting, privately (0600, atomic)."""
    write_private_text(path, json.dumps(record, indent=2, ensure_ascii=False) + "\n")


def write_patch(patch_path: Path, record: Mapping[str, Any]) -> None:
    """Write the patch record (ignored local JSON) with stable formatting.

    Atomic within its directory: a crash mid-write must not leave a
    truncated patch that a later revert would trust. A crash between the
    engine save and this write leaves the previous record intact, and the
    next preflight treats the unrecorded drift as a refusal, not a revert.
    """
    write_private_json(patch_path, record)


def write_patch_exclusive(patch_path: Path, record: Mapping[str, Any]) -> None:
    """Publish a patch record, refusing to replace an existing one.

    Writes through a private, fsynced temporary file and publishes with an
    atomic exclusive link: concurrent writers either publish first or get
    FileExistsError, never a truncated or interleaved record. Raises
    FileExistsError naming the path when a record already exists.
    """
    import os
    import tempfile

    patch_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=patch_path.parent, prefix=f".{patch_path.name}.", suffix=".tmp"
    )
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        try:
            os.link(temporary, patch_path)
        except FileExistsError:
            raise FileExistsError(f"Patch record already exists: {patch_path}") from None
    finally:
        temporary.unlink(missing_ok=True)


def write_patch_intent(patch_path: Path, record: Mapping[str, Any]) -> Path:
    """Persist an overwritable intent record before a live mutation.

    Called before mutating the live app: if the run then dies between the
    engine save and the final record publication, the intent file still
    documents what was being changed and how to recover. The intent path is
    ``<patch>-intent.json``; it is superseded by the verified record and may
    be overwritten by a later attempt, because every mutation is
    re-preflighted from the reviewed snapshot before the engine write.
    Remove it with ``retire_patch_intent()`` once the verified record is
    published.
    """
    intent_path = patch_path.with_name(f"{patch_path.stem}-intent{patch_path.suffix}")
    write_patch(intent_path, {**record, "intent": True})
    return intent_path


def retire_patch_intent(intent_path: Path) -> None:
    """Remove a superseded intent record after the verified patch is published."""
    intent_path.unlink(missing_ok=True)


def write_apply_failure(
    failure_path: Path,
    app_id: str,
    *,
    saved: bool,
    originals: Mapping[str, Any],
    error: BaseException,
) -> None:
    """Write a private failure record capturing pre-state for manual recovery.

    Used by the single-save label/repair tools: a mid-mutation or post-save
    verification failure leaves either dirty in-memory state (another session's
    save may persist it) or a saved-but-unverified app. The record documents the
    captured pre-state so an operator can restore manually.
    """
    record: dict[str, Any] = {
        "appId": app_id,
        "state": "uncertain" if not saved else "saved-but-unverified",
        "saved": saved,
        "error": str(error),
    }
    record["originals"] = dict(originals)
    write_patch(failure_path, record)


def retire_patch(patch_path: Path, slug: str = "reverted") -> Path:
    """Rename a consumed patch record aside, preserving it as evidence.

    Called after a successful revert: the active slot becomes free for a new
    apply while the consumed record (with its rollback data) survives under a
    timestamped name. Collision-safe, so repeated reverts never overwrite
    earlier evidence.
    """
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    retired = unique_path(
        patch_path.with_name(f"{patch_path.stem}.{slug}-{timestamp}{patch_path.suffix}")
    )
    patch_path.replace(retired)
    return retired


def valid_base_url(value: str) -> str:
    """argparse type: absolute https:// base URL, trailing slash stripped.

    Requires a hostname and rejects userinfo, query, and fragment components
    so credential-bearing or malformed proxy URLs cannot propagate into hub
    and WebSocket setup. A path prefix (virtual proxy) is allowed.
    """
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise argparse.ArgumentTypeError("URL must be an absolute https:// URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise argparse.ArgumentTypeError("URL must not include userinfo credentials")
    if parsed.params:
        raise argparse.ArgumentTypeError("URL must not include path parameters")
    if parsed.query or parsed.fragment:
        raise argparse.ArgumentTypeError("URL must not include a query string or fragment")
    try:
        port = parsed.port
    except ValueError:
        raise argparse.ArgumentTypeError("URL has an invalid port") from None
    if port is not None and not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("URL port is out of range")
    if any(char.isspace() for char in parsed.path):
        raise argparse.ArgumentTypeError("URL path must not contain whitespace")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port not in (None, 443) else host
    return f"https://{netloc}{parsed.path.rstrip('/')}"


def add_base_url_argument(parser: argparse.ArgumentParser, default: str | None = None) -> None:
    parser.add_argument(
        "--base-url",
        type=valid_base_url,
        default=default,
        help="Qlik host plus virtual-proxy prefix",
    )


def add_apply_argument(parser: argparse.ArgumentParser, help_text: str) -> None:
    parser.add_argument("--apply", action="store_true", help=help_text)


def require_apply_for_revert(args: argparse.Namespace) -> None:
    """Refuse a live --revert restore unless --apply confirms write intent."""
    require(args.apply, "--revert restores live objects; pass --apply to confirm the write.")


_LOG = logging.getLogger(__name__)

# The authenticated browser context of the outermost open ``browser_page`` in this
# task, keyed by base URL. Nested pages reuse it, and with it its proxy session.
_ACTIVE_BROWSER: ContextVar[tuple[str, Any] | None] = ContextVar(
    "qlik_active_browser", default=None
)

_END_PROXY_SESSION_JS = """\
async ({url, xrfkey}) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
        const response = await fetch(`${url}?xrfkey=${xrfkey}`, {
            method: "DELETE", credentials: "include", redirect: "error",
            headers: {"X-Qlik-Xrfkey": xrfkey}, signal: controller.signal
        });
        return response.status;
    } catch (error) {
        return 0;
    } finally {
        clearTimeout(timer);
    }
}
"""


async def end_proxy_session(page: Any, base_url: str) -> bool:
    """Log out this browser's Qlik proxy session so it stops counting against the limit.

    Best effort: returns whether Qlik confirmed the logout. The browser profile's
    SSO cookies are untouched, so the next run signs in again without a prompt.
    """
    url = f"{base_url.rstrip('/')}/qps/user"
    try:
        status = await asyncio.wait_for(
            page.evaluate(_END_PROXY_SESSION_JS, {"url": url, "xrfkey": _new_xrfkey()}),
            timeout=10.0,
        )
    except Exception:
        return False
    return status in (200, 204)


@asynccontextmanager
async def browser_page(base_url: str) -> AsyncIterator[Any]:
    """Yield an authenticated page under the same endpoint lease as the CLI broker."""
    from qlix import broker

    clean_base = broker.endpoint(base_url)
    fd = None
    if _ACTIVE_BROWSER.get() is None:
        try:
            fd = broker.lock_endpoint(clean_base)
        except BlockingIOError:
            raise ValueError(
                "Qlik endpoint already leased locally; use the existing broker or wait for release."
            ) from None
    try:
        async with _browser_page(clean_base) as page:
            yield page
    except QlikSessionLimitError:
        broker.note_session_limit(clean_base)
        raise
    finally:
        if fd is not None:
            os.close(fd)


@asynccontextmanager
async def _browser_page(base_url: str) -> AsyncIterator[Any]:
    """Yield an authenticated page; the caller must already hold the endpoint lease.

    This shared sign-in supports both the Engine WebSocket and cookie-authenticated
    QRS REST calls. The outermost call launches the browser and, on exit, ends its
    Qlik proxy session before closing it. Calls nested inside it get a new tab in
    the same browser context, so they share that one proxy session; nested pages
    must be closed before the outer one exits. Imports are lazy so unit tests can
    import without Playwright.
    """
    clean_base = valid_base_url(base_url)
    active = _ACTIVE_BROWSER.get()
    if active is not None:
        active_base, context = active
        if active_base != clean_base:
            raise QlikEngineError(
                "A Qlik browser for another base URL is already open in this run; "
                "the shared SSO profile supports one at a time."
            )
        from qlix.auth.browser import open_hub_page

        page = await open_hub_page(context, clean_base)
        try:
            yield page
        finally:
            with suppress(Exception):
                await page.close()
        return

    from playwright.async_api import async_playwright

    from qlix import signin_log
    from qlix.auth.browser import open_authenticated_page

    # Recorded before launch: a sign-in that dies mid-way may still hold a Qlik slot.
    entry = signin_log.opened(clean_base, "playwright")
    signed_in = acknowledged = False
    try:
        async with async_playwright() as playwright:
            context, page = await open_authenticated_page(playwright, clean_base)
            signed_in = True
            token = _ACTIVE_BROWSER.set((clean_base, context))
            try:
                yield page
            finally:
                with suppress(ValueError):
                    _ACTIVE_BROWSER.reset(token)
                try:
                    # A stop signal can arrive during an otherwise normal exit.
                    # Wait for the bounded logout before closing its browser page.
                    logout = asyncio.create_task(end_proxy_session(page, clean_base))
                    try:
                        acknowledged = await asyncio.shield(logout)
                    except asyncio.CancelledError:
                        acknowledged = await logout
                        raise
                    finally:
                        if not acknowledged:
                            _LOG.warning(
                                "Qlik did not confirm the proxy-session logout; the slot frees after "
                                "the virtual-proxy inactivity timeout."
                            )
                finally:
                    await context.close()
    finally:
        signin_log.closed(entry, clean_base, signed_in=signed_in, logout_acknowledged=acknowledged)


def _new_xrfkey() -> str:
    """Random 16-character alphanumeric key required by every QRS call."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(16))


# Cookie-authenticated QRS REST calls run in the browser; Python never sees cookies.
_QRS_FETCH_JS = """\
async ({url, xrfkey, timeoutMs}) => {
    const separator = url.includes("?") ? "&" : "?";
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const response = await fetch(`${url}${separator}xrfkey=${xrfkey}`, {
            credentials: "include",
            headers: {"X-Qlik-Xrfkey": xrfkey, "Accept": "application/json"},
            signal: controller.signal
        });
        return {
            status: response.status,
            contentType: response.headers.get("content-type") || "",
            body: await response.text()
        };
    } catch (error) {
        // A stalled fetch or a stalled response-body read aborts here instead
        // of holding the browser/profile until the operation is cancelled.
        throw new Error(`Qlik API request aborted after ${timeoutMs} ms`);
    } finally {
        clearTimeout(timer);
    }
}
"""


async def qrs_json(
    page: Any, url: str, *, xrfkey: str | None = None, timeout_ms: int = 30_000
) -> Any:
    """GET a QRS endpoint through the authenticated page; return parsed JSON.

    The in-page fetch is aborted after ``timeout_ms`` and a Python-side
    deadline backstops a wedged page, so a stalled request can never hold
    the persistent browser/profile indefinitely. Failure messages carry the
    HTTP status only; the response body is preserved on the private
    ``detail`` attribute of the raised error, never in the printable
    message.
    """
    key = xrfkey or _new_xrfkey()
    try:
        result = await asyncio.wait_for(
            page.evaluate(_QRS_FETCH_JS, {"url": url, "xrfkey": key, "timeoutMs": timeout_ms}),
            timeout=timeout_ms / 1000 + 5.0,
        )
    except TimeoutError as error:
        raise QlikApiError(f"Qlik API request exceeded its {timeout_ms} ms deadline") from error
    status = result.get("status")
    body = result.get("body") or ""
    if status != 200:
        api_error = QlikApiError(f"Qlik API returned HTTP {status}")
        api_error.detail = body or None
        raise api_error
    if "json" not in (result.get("contentType") or "").lower():
        api_error = QlikApiError(
            "The API returned a non-JSON response (possibly a sign-in page). "
            "Check the virtual-proxy/API URL and sign-in state."
        )
        api_error.detail = body or None
        raise api_error
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        api_error = QlikApiError("Qlik returned invalid JSON")
        api_error.detail = body or None
        raise api_error from error


@asynccontextmanager
async def engine_session(
    base_url: str, app_id: str | None = None, *, rpc_timeout_ms: int | None = None
) -> AsyncIterator[EngineSession]:
    """Open the authenticated browser and yield one connected Engine session."""
    from qlix import broker

    async with browser_page(base_url) as page:
        clean_base = valid_base_url(base_url)
        # Same canonical key as browser_page's lease and cooldown.
        lease_key = broker.endpoint(base_url)
        app_path = f"/app/{quote(app_id, safe='')}" if app_id else "/app/"
        websocket_url = f"wss://{clean_base[8:]}{app_path}"
        session = EngineSession(
            BrowserEngineTransport(page, rpc_timeout_ms=rpc_timeout_ms),
            websocket_url,
            on_rpc_session_limit=lambda: broker.note_session_limit(lease_key),
        )
        await session.connect()
        try:
            yield session
        finally:
            await session.close()
