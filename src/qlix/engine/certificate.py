"""Direct QIX WebSocket transport using a QMC PEM client export."""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from .. import broker
from .client import EngineSession, QlikEngineError, QlikSessionLimitError

if TYPE_CHECKING:
    from websockets.exceptions import ConnectionClosed


def canonical_engine_endpoint(base: str) -> str:
    if not base.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in base):
        raise ValueError("Engine URL must be wss://HOST:PORT with an explicit port.")
    url = urlsplit(base)
    if (
        url.scheme != "wss"
        or not url.hostname
        or url.port is None
        or not 1 <= url.port <= 65535
        or url.username is not None
        or url.path not in {"", "/"}
        or any(char in base for char in "?#\\%")
    ):
        raise ValueError("Engine URL must be wss://HOST:PORT with no proxy path or credentials.")
    host = url.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"wss://{host}:{url.port}"


def _user_header(directory: str, user: str) -> str:
    for value in (directory, user):
        if (
            not value
            or value != value.strip()
            or any(not 32 <= ord(char) < 127 or char in ";=" for char in value)
        ):
            raise ValueError(
                "Supply an explicit Qlik user directory and user ID without delimiters."
            )
    return f"UserDirectory={directory}; UserId={user}"


def _key_password() -> str:
    raise ValueError("Encrypted PEM keys are not supported by this unattended certificate mode.")


def _tls_context(directory: Path) -> ssl.SSLContext:
    # ssl reports a missing PEM as a bare errno; name the file the operator must supply.
    for name in ("root.pem", "client.pem", "client_key.pem"):
        path = directory / name
        if not path.is_file():
            raise ValueError(f"Certificate file is missing: {path}")
        if path.stat().st_mode & 0o077:
            raise ValueError(
                f"PEM credential file {path} is accessible by group or others; "
                "it must be readable only by its owner."
            )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=directory / "root.pem")
    context.load_cert_chain(directory / "client.pem", directory / "client_key.pem", _key_password)
    return context


@asynccontextmanager
async def certificate_session(
    base: str,
    cert_dir: Path,
    *,
    user_directory: str,
    user_id: str,
    app: UUID | None = None,
    connect_ip: str | None = None,
) -> AsyncIterator[EngineSession]:
    """Use an approved endpoint and identity; optionally override only the TCP destination."""
    endpoint = canonical_engine_endpoint(base)
    identity = _user_header(user_directory, user_id)
    address = str(ip_address(connect_ip)) if connect_ip is not None else None
    broker.check_session_cooldown(endpoint)
    transport = _CertificateTransport(_tls_context(cert_dir), identity, connect_ip=address)
    session = EngineSession(
        transport,
        f"{endpoint}/app/{app or ''}",
        # Record at the RPC boundary, even if a caller handles or wraps the refusal.
        on_rpc_session_limit=lambda: broker.note_session_limit(endpoint),
    )
    try:
        await session.connect()
    except QlikSessionLimitError:
        broker.note_session_limit(endpoint)
        raise
    try:
        yield session
    finally:
        await session.close()


def _closed_error(exc: ConnectionClosed) -> QlikEngineError:
    if exc.rcvd is not None and exc.rcvd.code == 1001:
        return QlikSessionLimitError(
            "Engine closed the session (code 1001); do not retry in a loop."
        )
    return QlikEngineError("The direct Engine connection closed.")


class _CertificateTransport:
    def __init__(self, context: ssl.SSLContext, identity: str, *, connect_ip: str | None) -> None:
        self._context = context
        self._identity = identity
        self._connect_ip = connect_ip
        self._socket: Any = None
        self._next_id = 0
        self._send_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._read_error: QlikEngineError | None = None

    async def open(self, websocket_url: str) -> None:
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidHandshake
        except ImportError as exc:
            raise QlikEngineError("Install qlix[direct] for certificate connections.") from exc

        class DirectConnect(connect):  # type: ignore[misc]
            # Never forward the client credential or user assertion to a redirect target.
            def process_redirect(self, exc: Exception) -> Exception:
                return exc

        # websockets' host override affects only TCP; the URI still supplies TLS SNI,
        # certificate verification, and the HTTP Host header.
        hostname = urlsplit(websocket_url).hostname
        try:
            async with asyncio.timeout(15):
                self._socket = await DirectConnect(
                    websocket_url,
                    ssl=self._context,
                    host=self._connect_ip or hostname,
                    server_hostname=hostname,
                    additional_headers={"X-Qlik-User": self._identity},
                    proxy=None,
                    close_timeout=3,
                    # Same ceiling as the browser transport: a wide GetScript,
                    # GetLayout or GetTablesAndKeys reply exceeds websockets' 1 MiB default.
                    max_size=32 * 1024 * 1024,
                )
                while (await self._receive()).get("method") != "OnConnected":
                    pass
                self._reader = asyncio.create_task(self._read_replies())
        except TimeoutError as exc:
            raise QlikEngineError("Timed out waiting for the direct Engine session.") from exc
        except ssl.SSLCertVerificationError as exc:
            raise QlikEngineError(
                "Could not verify the Engine certificate; check the CA and hostname."
            ) from exc
        except (InvalidHandshake, OSError) as exc:
            raise QlikEngineError(
                "Direct Engine handshake failed; check the endpoint and client certificate."
            ) from exc

    async def _receive(self) -> dict[str, Any]:
        from websockets.exceptions import ConnectionClosed

        try:
            message = json.loads(await self._socket.recv())
        except ConnectionClosed as exc:
            raise _closed_error(exc) from exc
        except (ValueError, UnicodeError) as exc:
            raise QlikEngineError("The Engine sent invalid JSON.") from exc
        if not isinstance(message, dict):
            raise QlikEngineError("The Engine sent an unexpected JSON-RPC message.")
        return message

    def _fail_pending(self, error: QlikEngineError) -> None:
        self._read_error = error
        for reply in self._pending.values():
            if not reply.done():
                reply.set_exception(type(error)(str(error)))

    async def _read_replies(self) -> None:
        # Only this task reads the socket. Notifications and late replies to
        # timed-out calls must not consume another request's response.
        try:
            while True:
                message = await self._receive()
                request_id = message.get("id")
                reply = self._pending.get(request_id) if type(request_id) is int else None
                if reply is not None and not reply.done():
                    reply.set_result(message)
        except QlikEngineError as exc:
            self._fail_pending(exc)

    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        from websockets.exceptions import ConnectionClosed

        self._next_id += 1
        request_id = self._next_id
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "handle": handle,
            "method": method,
            "params": params or [],
        }
        reply = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(30 if timeout_ms is None else timeout_ms / 1000):
                async with self._send_lock:
                    if self._read_error is not None:
                        raise type(self._read_error)(str(self._read_error))
                    if self._socket is None:
                        raise QlikEngineError("The direct Engine connection closed.")
                    self._pending[request_id] = reply
                    await self._socket.send(json.dumps(request))
                message = await reply
        except TimeoutError as exc:
            raise QlikEngineError("Timed out waiting for an Engine response.") from exc
        except ConnectionClosed as exc:
            raise _closed_error(exc) from exc
        finally:
            self._pending.pop(request_id, None)
            if not reply.done():
                reply.cancel()
            elif not reply.cancelled():
                # A reader failure can race with a send failure or cancellation.
                reply.exception()
        error = message.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            text = error.get("message") if isinstance(error, dict) else None
            # Same shape as the browser shim: the printable first line carries the code
            # and the fixed Engine message; server-supplied parameters stay private in
            # `detail` so a name or value never reaches a log or a terminal.
            if not isinstance(text, str) or not text.strip():
                text = "no engine message"
            prefix = (
                f"Qlik Engine RPC error (code {code})"
                if type(code) is int
                else "Qlik Engine RPC error"
            )
            failure = QlikEngineError(f"{prefix}: {text}")
            if isinstance(error, dict):
                failure.detail = json.dumps(error, ensure_ascii=False, sort_keys=True)
            raise failure
        result = message.get("result")
        if not isinstance(result, dict):
            raise QlikEngineError("The Engine returned an unexpected RPC result.")
        return cast(dict[str, Any], result)

    async def close(self) -> None:
        self._fail_pending(QlikEngineError("The direct Engine connection closed."))
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
        try:
            if self._socket is not None:
                socket, self._socket = self._socket, None
                await socket.close()
        finally:
            if reader is not None:
                await asyncio.gather(reader, return_exceptions=True)
