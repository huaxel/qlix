"""Direct QIX WebSocket transport using a QMC PEM client export."""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from .client import EngineSession, QlikEngineError, QlikSessionLimitError


def _engine_url(base: str, app: UUID | None) -> str:
    if not base.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in base):
        raise ValueError("Engine URL must be wss://HOST:PORT with an explicit port.")
    url = urlsplit(base)
    if (
        url.scheme != "wss"
        or not url.hostname
        or not url.port
        or url.username is not None
        or url.path not in {"", "/"}
        or any(char in base for char in "?#\\%")
    ):
        raise ValueError("Engine URL must be wss://HOST:PORT with no proxy path or credentials.")
    return f"wss://{url.netloc}/app/{app or ''}"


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
    url = _engine_url(base, app)
    identity = _user_header(user_directory, user_id)
    address = str(ip_address(connect_ip)) if connect_ip is not None else None
    transport = _CertificateTransport(_tls_context(cert_dir), identity, connect_ip=address)
    async with EngineSession(transport, url) as session:
        yield session


class _CertificateTransport:
    def __init__(self, context: ssl.SSLContext, identity: str, *, connect_ip: str | None) -> None:
        self._context = context
        self._identity = identity
        self._connect_ip = connect_ip
        self._socket: Any = None
        self._next_id = 0
        self._lock = asyncio.Lock()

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
                )
                while (await self._receive()).get("method") != "OnConnected":
                    pass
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
            if exc.rcvd is not None and exc.rcvd.code == 1001:
                raise QlikSessionLimitError(
                    "Engine closed the session (code 1001); do not retry in a loop."
                ) from exc
            raise QlikEngineError("The direct Engine connection closed.") from exc
        except (ValueError, UnicodeError) as exc:
            raise QlikEngineError("The Engine sent invalid JSON.") from exc
        if not isinstance(message, dict):
            raise QlikEngineError("The Engine sent an unexpected JSON-RPC message.")
        return message

    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        from websockets.exceptions import ConnectionClosed

        async with self._lock:
            self._next_id += 1
            request_id = self._next_id
            request = {
                "jsonrpc": "2.0",
                "id": request_id,
                "handle": handle,
                "method": method,
                "params": params or [],
            }
            try:
                async with asyncio.timeout(30 if timeout_ms is None else timeout_ms / 1000):
                    await self._socket.send(json.dumps(request))
                    while True:
                        message = await self._receive()
                        if message.get("id") == request_id:
                            break
            except TimeoutError as exc:
                raise QlikEngineError("Timed out waiting for an Engine response.") from exc
            except ConnectionClosed as exc:
                raise QlikEngineError("The direct Engine connection closed.") from exc
            error = message.get("error")
            if error is not None:
                code = error.get("code") if isinstance(error, dict) else None
                diagnostic = f" (code {code})" if type(code) is int else ""
                raise QlikEngineError(f"Engine rejected the RPC{diagnostic}.")
            result = message.get("result")
            if not isinstance(result, dict):
                raise QlikEngineError("The Engine returned an unexpected RPC result.")
            return cast(dict[str, Any], result)

    async def close(self) -> None:
        if self._socket is not None:
            socket, self._socket = self._socket, None
            await socket.close()
