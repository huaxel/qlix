import asyncio
import json
from pathlib import Path

import pytest

from qlix.engine.client import (
    BrowserEngineTransport,
    EngineSession,
    QlikEngineError,
    QlikSessionLimitError,
)
from qlix.engine.terminal_page import (
    TerminalPage,
    TerminalPageError,
    TerminalPageUnavailableError,
)

TARGET = "A" * 32


def page():
    return TerminalPage(
        Path("/trusted/terminal-browser"), "123-1", TARGET, "https://example.test/proxy"
    )


async def test_evaluate_binds_target_and_sends_script_via_stdin(monkeypatch):
    captured = {}

    class Process:
        returncode = 0

        async def communicate(self, payload=None):
            captured["input"] = payload.decode()
            return (
                json.dumps(
                    {
                        "success": True,
                        "data": {"result": {"__qlikCtlOk": True, "value": {"ok": True}}},
                    }
                ).encode(),
                b"",
            )

    async def create(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    assert await page().evaluate("(x) => x", {"sensitive": "private-value"}) == {"ok": True}
    assert captured["args"][1:6] == ("action", "--browser", "123-1", "--target", TARGET)
    assert "private-value" not in str(captured["args"])
    assert "private-value" in captured["input"]
    assert 'location.origin !== "https://example.test"' in captured["input"]


@pytest.mark.parametrize(
    "url", ["http://example.test", "https://u:p@example.test", "https://example.test/?x=1"]
)
def test_rejects_bad_endpoints(url):
    with pytest.raises(ValueError):
        TerminalPage(Path("/trusted/terminal-browser"), "123-1", TARGET, url)


@pytest.mark.parametrize("browser,target", [("default", TARGET), ("123-1", "wrong")])
def test_requires_explicit_target(browser, target):
    with pytest.raises(ValueError):
        TerminalPage(Path("/trusted/terminal-browser"), browser, target, "https://example.test")


async def test_failure_never_exposes_browser_stderr(monkeypatch):
    class Process:
        returncode = 1

        async def communicate(self, payload=None):
            return b"", b"sensitive token"

    async def create(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    with pytest.raises(TerminalPageUnavailableError, match="evaluation failed") as exc:
        await page().evaluate("1")
    assert isinstance(exc.value, TerminalPageError)
    assert "sensitive token" not in str(exc.value)


async def test_in_page_error_preserves_session_limit_for_transport(monkeypatch):
    responses = [
        {"__qlikCtlOk": True, "value": None},
        {"__qlikCtlOk": True, "value": None},
        {"__qlikCtlOk": False, "error": "WebSocket closed with code 1001\nserver detail"},
    ]

    class Process:
        returncode = 0

        async def communicate(self, payload=None):
            return json.dumps({"success": True, "data": {"result": responses.pop(0)}}).encode(), b""

    async def create(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    transport = BrowserEngineTransport(page(), rpc_timeout_ms=1000)
    with pytest.raises(QlikSessionLimitError, match="code 1001") as exc:
        await transport.open("wss://example.test/proxy/app/engineData")
    assert exc.value.detail == "server detail"


async def test_in_page_generic_error_translates_to_engine_error(monkeypatch):
    responses = [
        {"__qlikCtlOk": True, "value": None},
        {"__qlikCtlOk": False, "error": "Object not found\ntrace"},
    ]

    class Process:
        returncode = 0

        async def communicate(self, payload=None):
            return json.dumps({"success": True, "data": {"result": responses.pop(0)}}).encode(), b""

    async def create(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    transport = BrowserEngineTransport(page())
    with pytest.raises(QlikEngineError, match="Object not found") as exc:
        await transport.open("wss://example.test/proxy/app/engineData")
    assert not isinstance(exc.value, QlikSessionLimitError)
    assert exc.value.detail == "trace"


async def test_transport_and_session_preserve_terminal_page_unavailable_error(monkeypatch):
    calls = 0

    class Process:
        def __init__(self, rc, result=None):
            self.returncode = rc
            self._result = result

        async def communicate(self, payload=None):
            if self.returncode != 0:
                return b"", b"target gone"
            return json.dumps({"success": True, "data": {"result": self._result}}).encode(), b""

    async def create_open_fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return Process(0, {"__qlikCtlOk": True, "value": None})
        return Process(1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_open_fail)
    transport = BrowserEngineTransport(page(), rpc_timeout_ms=1000)
    with pytest.raises(TerminalPageUnavailableError):
        await transport.open("wss://example.test/proxy/app/engineData")

    calls = 0

    async def create_rpc_fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return Process(0, {"__qlikCtlOk": True, "value": None})
        if calls == 3:
            return Process(0, {"__qlikCtlOk": True, "value": True})
        return Process(1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_rpc_fail)
    session = EngineSession(
        BrowserEngineTransport(page(), rpc_timeout_ms=1000),
        "wss://example.test/proxy/app/engineData",
    )
    await session.connect()
    with pytest.raises(TerminalPageUnavailableError):
        await session.rpc(-1, "GetDocList")


async def test_session_rpc_preserves_error_detail(monkeypatch):
    responses = [
        {"__qlikCtlOk": True, "value": None},
        {"__qlikCtlOk": True, "value": True},
        {"__qlikCtlOk": False, "error": "Object not found\nserver detail"},
    ]

    class Process:
        returncode = 0

        async def communicate(self, payload=None):
            return json.dumps({"success": True, "data": {"result": responses.pop(0)}}).encode(), b""

    async def create(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    session = EngineSession(
        BrowserEngineTransport(page()), "wss://example.test/proxy/app/engineData"
    )
    await session.connect()
    with pytest.raises(QlikEngineError, match="GetDocList failed: Object not found") as exc:
        await session.rpc(-1, "GetDocList")
    assert exc.value.detail == "server detail"


def test_origin_normalizes_host_case_and_default_port():
    tp = TerminalPage(
        Path("/trusted/terminal-browser"), "123-1", TARGET, "https://EXAMPLE.TEST:443/proxy"
    )
    assert tp.origin == "https://example.test"
    tp_custom = TerminalPage(
        Path("/trusted/terminal-browser"), "123-1", TARGET, "https://EXAMPLE.TEST:8443/proxy"
    )
    assert tp_custom.origin == "https://example.test:8443"
