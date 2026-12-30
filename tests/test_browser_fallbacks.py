import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
import websockets
from websockets.exceptions import InvalidHandshake

from qlix import broker, inventory_setup
from qlix.cli import main
from qlix.engine import chrome_cdp
from qlix.engine.chrome_cdp import (
    CdpPage,
    CdpPageError,
    CdpPageUnavailableError,
    CdpUnavailableError,
    discover_chrome_cdp_url,
)
from qlix.engine.client import (
    BrowserEngineTransport,
    QlikEngineError,
    cells_match,
    dict_contains,
)
from qlix.engine.terminal_page import discover_terminal_browser_target, match_qlik_tab_url

TARGET_A = "A" * 32
TARGET_B = "B" * 32


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("QLIK_CONNECTION", raising=False)
    return config / "qlix"


def test_match_qlik_tab_url_respects_origin_and_vproxy():
    base = "https://qlik.example.test/azure"
    assert match_qlik_tab_url("https://qlik.example.test/azure/hub/", base) == 0
    assert match_qlik_tab_url("https://qlik.example.test/azure/hub/my/work", base) == 0
    assert match_qlik_tab_url("https://qlik.example.test/azure/sense/app/123", base) == 1
    assert match_qlik_tab_url("https://qlik.example.test/other/hub/", base) is None
    assert match_qlik_tab_url("https://qlik.example.test/azure2/hub/", base) is None
    assert match_qlik_tab_url("https://other.example.test/azure/hub/", base) is None
    assert match_qlik_tab_url("http://qlik.example.test/azure/hub/", base) is None


def test_discover_terminal_browser_target_prefers_hub_in_current_tab(monkeypatch):
    payload = {
        "browsers": [
            {
                "key": "100-1",
                "inCurrentTab": False,
                "tabs": [
                    {
                        "url": "https://qlik.example.test/azure/sense/app/1",
                        "targetId": TARGET_A,
                        "active": True,
                    }
                ],
            },
            {
                "key": "200-2",
                "inCurrentTab": True,
                "tabs": [
                    {
                        "url": "https://qlik.example.test/other/hub/",
                        "targetId": "C" * 32,
                        "active": True,
                    },
                    {
                        "url": "https://qlik.example.test/azure/hub/",
                        "targetId": TARGET_B,
                        "active": False,
                    },
                ],
            },
        ]
    }

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert discover_terminal_browser_target(
        Path("/trusted/terminal-browser"), "https://qlik.example.test/azure"
    ) == ("200-2", TARGET_B)


def test_discover_chrome_cdp_rejects_non_loopback_env(monkeypatch):
    monkeypatch.setenv("QLIX_CHROME_CDP_URL", "ws://192.168.1.5:9222/devtools/browser/abc")
    with pytest.raises(ValueError, match="loopback"):
        discover_chrome_cdp_url()


def _active_port(tmp_path: Path, name: str, port: int) -> Path:
    path = tmp_path / name / "DevToolsActivePort"
    path.parent.mkdir(parents=True)
    path.write_text(f"{port}\n/devtools/browser/{name}\n", encoding="utf-8")
    return path


def test_discovery_ignores_port_9222_without_override(monkeypatch):
    monkeypatch.delenv("QLIX_CHROME_CDP_URL", raising=False)
    monkeypatch.setattr(chrome_cdp, "_devtools_active_port_candidates", lambda: [])
    monkeypatch.setattr(chrome_cdp, "_probe_http_cdp", lambda *a, **k: pytest.fail("probed 9222"))
    assert chrome_cdp.discover_chrome_cdp() is None
    assert discover_chrome_cdp_url() is None


def test_discovery_labels_the_matching_browser(tmp_path, monkeypatch):
    monkeypatch.delenv("QLIX_CHROME_CDP_URL", raising=False)
    active = _active_port(tmp_path, "chrome", 9333)
    missing = tmp_path / "brave" / "DevToolsActivePort"
    monkeypatch.setattr(
        chrome_cdp,
        "_devtools_active_port_candidates",
        lambda: [("Brave", missing), ("Google Chrome", active)],
    )
    monkeypatch.setattr(chrome_cdp, "_port_open", lambda *a, **k: True)
    assert chrome_cdp.discover_chrome_cdp() == (
        "ws://127.0.0.1:9333/devtools/browser/chrome",
        "Google Chrome",
    )
    assert discover_chrome_cdp_url() == "ws://127.0.0.1:9333/devtools/browser/chrome"


def test_every_profile_candidate_is_labeled_and_unique():
    candidates = chrome_cdp._devtools_active_port_candidates()
    labels = [label for label, _path in candidates]
    assert candidates
    assert len(set(labels)) == len(labels)
    assert all(path.name == "DevToolsActivePort" for _label, path in candidates)


def test_ambiguous_discovery_demands_an_explicit_override(tmp_path, monkeypatch):
    monkeypatch.delenv("QLIX_CHROME_CDP_URL", raising=False)
    chrome = _active_port(tmp_path, "chrome", 9333)
    brave = _active_port(tmp_path, "brave", 9334)
    monkeypatch.setattr(
        chrome_cdp,
        "_devtools_active_port_candidates",
        lambda: [("Google Chrome", chrome), ("Brave", brave)],
    )
    monkeypatch.setattr(chrome_cdp, "_port_open", lambda *a, **k: True)
    with pytest.raises(chrome_cdp.AmbiguousChromeCdpError) as excinfo:
        chrome_cdp.discover_chrome_cdp()
    message = str(excinfo.value)
    assert "Google Chrome" in message and "Brave" in message
    assert "QLIX_CHROME_CDP_URL" in message
    with pytest.raises(ValueError):
        discover_chrome_cdp_url()


def test_loopback_ws_override_skips_profile_discovery(monkeypatch):
    monkeypatch.setenv("QLIX_CHROME_CDP_URL", "ws://127.0.0.1:9444/devtools/browser/abc")
    monkeypatch.setattr(
        chrome_cdp, "_devtools_active_port_candidates", lambda: pytest.fail("read profiles")
    )
    monkeypatch.setattr(chrome_cdp, "_probe_http_cdp", lambda *a, **k: pytest.fail("probed"))
    assert chrome_cdp.discover_chrome_cdp() == (
        "ws://127.0.0.1:9444/devtools/browser/abc",
        "QLIX_CHROME_CDP_URL",
    )


def test_loopback_http_override_probes_only_the_requested_port(monkeypatch):
    monkeypatch.setenv("QLIX_CHROME_CDP_URL", "http://127.0.0.1:9555")
    monkeypatch.setattr(
        chrome_cdp, "_devtools_active_port_candidates", lambda: pytest.fail("read profiles")
    )
    probed: list[int] = []

    def fake_probe(port, **_kwargs):
        probed.append(port)
        return f"ws://127.0.0.1:{port}/devtools/browser/abc"

    monkeypatch.setattr(chrome_cdp, "_probe_http_cdp", fake_probe)
    assert chrome_cdp.discover_chrome_cdp() == (
        "ws://127.0.0.1:9555/devtools/browser/abc",
        "QLIX_CHROME_CDP_URL",
    )
    assert probed == [9555]


def test_start_passes_the_cdp_url_only_in_the_child_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.delenv("QLIX_CHROME_CDP_URL", raising=False)
    cdp_url = "ws://127.0.0.1:9666/devtools/browser/abc"
    captured: dict[str, object] = {}

    class Stop(Exception):
        pass

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        raise Stop

    monkeypatch.setattr(broker.subprocess, "Popen", fake_popen)
    with pytest.raises(Stop):
        broker.start(
            "default",
            "https://qlik.example.test/azure",
            backend="chrome-cdp",
            chrome_cdp_url=cdp_url,
        )
    cmd = captured["cmd"]
    env = captured["env"]
    assert isinstance(cmd, list) and isinstance(env, dict)
    assert cdp_url not in " ".join(cmd)
    assert env["QLIX_CHROME_CDP_URL"] == cdp_url
    assert env["PATH"] == os.environ["PATH"]
    assert "QLIX_CHROME_CDP_URL" not in os.environ
    assert cdp_url not in (tmp_path / "run" / "default.log").read_text(encoding="utf-8")


def test_start_rejects_a_cdp_url_for_another_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(broker.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    with pytest.raises(ValueError, match="chrome-cdp"):
        broker.start(
            "default",
            "https://qlik.example.test/azure",
            backend="playwright",
            chrome_cdp_url="ws://127.0.0.1:1/devtools/browser/abc",
        )


async def test_cdp_page_attaches_and_evaluates_same_origin():
    seen_methods: list[str] = []

    async def fake_cdp(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            msg_id = msg["id"]
            method = msg["method"]
            seen_methods.append(method)
            if method == "Target.getTargets":
                reply = {
                    "id": msg_id,
                    "result": {
                        "targetInfos": [
                            {
                                "targetId": TARGET_A,
                                "type": "page",
                                "url": "https://qlik.example.test/azure/hub/",
                            }
                        ]
                    },
                }
            elif method == "Target.attachToTarget":
                reply = {"id": msg_id, "result": {"sessionId": "S1"}}
            elif method == "Runtime.evaluate" and msg["params"]["expression"] == "location.href":
                reply = {
                    "id": msg["id"],
                    "result": {"result": {"value": "https://qlik.example.test/azure/hub/"}},
                }
            elif method == "Runtime.evaluate":
                assert msg["sessionId"] == "S1"
                assert (
                    'location.origin !== "https://qlik.example.test"' in msg["params"]["expression"]
                )
                reply = {
                    "id": msg_id,
                    "result": {"result": {"value": {"__qlikCtlOk": True, "value": {"ok": 42}}}},
                }
            elif method == "Target.detachFromTarget":
                reply = {"id": msg_id, "result": {}}
            else:
                reply = {"id": msg_id, "error": {"message": f"unexpected {method}"}}
            await websocket.send(json.dumps(reply))

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test",
            "https://qlik.example.test/azure",
        )
        await page.connect()
        try:
            assert await page.evaluate("() => ({ ok: 42 })") == {"ok": 42}
        finally:
            await page.close()
    assert "Target.attachToTarget" in seen_methods
    assert "Target.detachFromTarget" in seen_methods


async def test_cdp_page_reports_closed_connection_as_unavailable():
    evaluations = [0]

    async def fake_cdp(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            method = msg["method"]
            if method == "Target.getTargets":
                reply = {
                    "id": msg["id"],
                    "result": {
                        "targetInfos": [
                            {
                                "targetId": TARGET_A,
                                "type": "page",
                                "url": "https://qlik.example.test/azure/hub/",
                            }
                        ]
                    },
                }
            elif method == "Target.attachToTarget":
                reply = {"id": msg["id"], "result": {"sessionId": "S1"}}
            elif method == "Runtime.evaluate" and msg["params"]["expression"] == "location.href":
                reply = {
                    "id": msg["id"],
                    "result": {"result": {"value": "https://qlik.example.test/azure/hub/"}},
                }
            elif method == "Runtime.evaluate":
                evaluations[0] += 1
                if evaluations[0] > 1:
                    await websocket.close()
                    return
                reply = {
                    "id": msg["id"],
                    "result": {"result": {"value": {"__qlikCtlOk": True, "value": "ok"}}},
                }
            else:
                reply = {"id": msg["id"], "result": {}}
            await websocket.send(json.dumps(reply))

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test",
            "https://qlik.example.test/azure",
        )
        await page.connect()
        try:
            with pytest.raises(CdpPageUnavailableError, match="connection closed"):
                await page.evaluate("() => ({ ok: 42 })")
        finally:
            await page.close()


async def test_cdp_send_failure_marks_the_connection_unavailable():
    page = CdpPage("ws://127.0.0.1:9222/devtools/browser/test", "https://qlik.example.test/azure")

    class BrokenSocket:
        async def send(self, _payload):
            raise OSError("broken pipe")

        async def close(self):
            pass

    page._socket = BrokenSocket()
    with pytest.raises(CdpPageUnavailableError):
        await page._send("Runtime.evaluate", {}, timeout=1)
    assert page._read_error is not None


async def test_cdp_close_fails_pending_requests_promptly():
    page = CdpPage("ws://127.0.0.1:9222/devtools/browser/test", "https://qlik.example.test/azure")

    class IdleSocket:
        async def send(self, _payload):
            pass

        async def close(self):
            pass

    page._socket = IdleSocket()
    task = asyncio.create_task(page._send("Runtime.evaluate", {}, timeout=60))
    try:
        async with asyncio.timeout(1):
            while not page._pending:
                await asyncio.sleep(0)
        await page.close()
        with pytest.raises(CdpPageUnavailableError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        if not task.done():
            task.cancel()


async def test_cdp_page_surfaces_in_page_error():
    async def fake_cdp(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            method = msg["method"]
            if method == "Target.getTargets":
                reply = {
                    "id": msg["id"],
                    "result": {
                        "targetInfos": [
                            {
                                "targetId": TARGET_A,
                                "type": "page",
                                "url": "https://qlik.example.test/azure/hub/",
                            }
                        ]
                    },
                }
            elif method == "Target.attachToTarget":
                reply = {"id": msg["id"], "result": {"sessionId": "S1"}}
            elif method == "Runtime.evaluate" and msg["params"]["expression"] == "location.href":
                reply = {
                    "id": msg["id"],
                    "result": {"result": {"value": "https://qlik.example.test/azure/hub/"}},
                }
            elif method == "Runtime.evaluate":
                reply = {
                    "id": msg["id"],
                    "result": {
                        "result": {
                            "value": {"__qlikCtlOk": False, "error": "Qlik target origin changed"}
                        }
                    },
                }
            else:
                reply = {"id": msg["id"], "result": {}}
            await websocket.send(json.dumps(reply))

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test",
            "https://qlik.example.test/azure",
        )
        with pytest.raises(CdpPageError, match="origin changed"):
            await page.connect()


async def test_cdp_page_waits_for_an_opened_tab_to_reach_qlik():
    """A new tab is listed under its pending URL before its document loads."""
    created = [False]
    hrefs = iter(
        [
            "about:blank",
            "https://login.microsoftonline.com/tenant/oauth2/authorize",
            "https://qlik.example.test/azure/hub/my/work",
        ]
    )
    guarded: list[str] = []

    async def fake_cdp(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            method = msg["method"]
            if method == "Target.getTargets":
                infos = (
                    [
                        {
                            "targetId": TARGET_A,
                            "type": "page",
                            "url": "https://qlik.example.test/azure/hub/",
                        }
                    ]
                    if created[0]
                    else []
                )
                reply = {"id": msg["id"], "result": {"targetInfos": infos}}
            elif method == "Target.createTarget":
                created[0] = True
                reply = {"id": msg["id"], "result": {"targetId": TARGET_A}}
            elif method == "Target.attachToTarget":
                reply = {"id": msg["id"], "result": {"sessionId": "S1"}}
            elif method == "Runtime.evaluate" and msg["params"]["expression"] == "location.href":
                href = next(hrefs, "https://qlik.example.test/azure/hub/my/work")
                if href.startswith("https://login."):
                    reply = {
                        "id": msg["id"],
                        "error": {"message": "Execution context was destroyed."},
                    }
                else:
                    reply = {"id": msg["id"], "result": {"result": {"value": href}}}
            elif method == "Runtime.evaluate":
                guarded.append(msg["params"]["expression"])
                reply = {
                    "id": msg["id"],
                    "result": {"result": {"value": {"__qlikCtlOk": True, "value": "ok"}}},
                }
            else:
                reply = {"id": msg["id"], "result": {}}
            await websocket.send(json.dumps(reply))

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test",
            "https://qlik.example.test/azure",
            sso_timeout_seconds=10,
        )
        await page.connect()
        await page.close()
    assert next(hrefs, None) is None
    assert len(guarded) == 1


async def test_cdp_page_times_out_when_the_tab_never_reaches_qlik():
    async def fake_cdp(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            method = msg["method"]
            if method == "Target.getTargets":
                reply = {
                    "id": msg["id"],
                    "result": {
                        "targetInfos": [
                            {
                                "targetId": TARGET_A,
                                "type": "page",
                                "url": "https://qlik.example.test/azure/hub/",
                            }
                        ]
                    },
                }
            elif method == "Target.attachToTarget":
                reply = {"id": msg["id"], "result": {"sessionId": "S1"}}
            elif method == "Runtime.evaluate":
                assert msg["params"]["expression"] == "location.href", (
                    "guarded evaluate before ready"
                )
                reply = {"id": msg["id"], "result": {"result": {"value": "about:blank"}}}
            else:
                reply = {"id": msg["id"], "result": {}}
            await websocket.send(json.dumps(reply))

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test",
            "https://qlik.example.test/azure",
            sso_timeout_seconds=0,
        )
        with pytest.raises(CdpPageError, match="reach the Qlik Hub"):
            await page.connect()


def test_failed_attach_never_disconnects_or_switches_identity(isolated_config, monkeypatch):
    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _: ("123-1", TARGET_A)
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_chrome_cdp", lambda: pytest.fail("unexpected fallback")
    )
    monkeypatch.setattr(
        broker, "disconnect", lambda *_: pytest.fail("disconnected existing broker")
    )

    def fail(*args, **kwargs):
        raise ValueError("name already bound to another endpoint")

    monkeypatch.setattr(broker, "start", fail)
    assert main(["setup", "https://example.invalid"]) == 1
    assert not (isolated_config / "inventory.json").exists()


def test_setup_explicit_backend_playwright_skips_reuse_fallbacks(
    isolated_config, monkeypatch, capsys
):
    url = "https://qlik.example.test/azure/hub/"
    started: list[str | None] = []

    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _u: pytest.fail("should not probe")
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_chrome_cdp", lambda: pytest.fail("should not probe")
    )

    def fake_start(name, endpoint, *, wait=False, backend=None, browser=None, target=None):
        started.append(backend)
        return {"name": name, "state": "ready", "backend": backend}

    monkeypatch.setattr(broker, "start", fake_start)

    assert main(["setup", url, "--backend", "playwright"]) == 0
    assert started == ["playwright"]
    assert json.loads(capsys.readouterr().out) == {"transport": "broker", "name": "default"}


@pytest.mark.parametrize("exact_count", [0, 1, 2])
async def test_setup_matches_the_pasted_hub_tab_or_opens_its_own(monkeypatch, exact_count):
    base = "https://qlik.example.test/azure"
    pasted = f"{base}/hub/my/work"
    page = CdpPage("ws://127.0.0.1:9222/devtools/browser/test", base, hub_url=pasted)
    created = []

    async def send(method, params, **kwargs):
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {"targetId": target, "type": "page", "url": url}
                    for target, url in (
                        (TARGET_A, pasted if exact_count >= 1 else f"{base}/hub/a"),
                        (TARGET_B, pasted if exact_count == 2 else f"{base}/hub/b"),
                    )
                ]
            }
        assert method == "Target.createTarget"
        created.append(params)
        return {"targetId": "NEW"}

    monkeypatch.setattr(page, "_send", send)
    assert await page._select_or_open_target() == (TARGET_A if exact_count == 1 else "NEW")
    assert created == ([] if exact_count == 1 else [{"url": pasted}])


@pytest.mark.parametrize(
    ("failure", "expected", "hint"),
    [
        (TimeoutError(), "timed out after 15 s", "Approve the attachment in Chrome if prompted"),
        (InvalidHandshake("no upgrade"), "handshake failed", "chrome://inspect/#remote-debugging"),
        (ConnectionRefusedError(), "Could not reach", "QLIX_CHROME_CDP_URL"),
    ],
)
async def test_cdp_attach_failure_says_what_to_do_next(monkeypatch, failure, expected, hint):
    class FailingConnect:
        def __new__(cls, *args, **kwargs):
            raise failure

    monkeypatch.setattr("websockets.asyncio.client.connect", FailingConnect)
    page = CdpPage("ws://127.0.0.1:9222/devtools/browser/abc", "https://qlik.example.test/azure")
    with pytest.raises(CdpUnavailableError) as excinfo:
        await page.connect()
    message = str(excinfo.value)
    assert expected in message
    assert hint in message
    assert "stale" not in message
    assert excinfo.value.__cause__ is failure


class _ClosedPage:
    """A page whose evaluation fails because the CDP socket is gone."""

    async def evaluate(self, *_args, **_kwargs):
        raise CdpPageUnavailableError("Chrome CDP connection closed.")


async def test_browser_transport_reraises_a_lost_cdp_connection_on_open_when_shim_loaded():
    transport = BrowserEngineTransport(_ClosedPage())
    # A real transport is reused; only its first call installs the shim.
    transport._installed = True
    with pytest.raises(CdpPageUnavailableError):
        await transport.open("wss://hub.invalid/app/")


async def test_browser_transport_reraises_a_lost_cdp_connection_on_rpc():
    transport = BrowserEngineTransport(_ClosedPage())
    transport._installed = True
    with pytest.raises(CdpPageUnavailableError):
        await transport.rpc(1, "GetDocList")


async def test_browser_transport_keeps_the_class_on_the_first_open():
    # This passes today only because _ensure_shim runs outside the try; pin it so a
    # refactor cannot silently lose it.
    transport = BrowserEngineTransport(_ClosedPage())
    with pytest.raises(CdpPageUnavailableError):
        await transport.open("wss://hub.invalid/app/")


async def test_browser_transport_still_translates_engine_errors():
    class _FailingPage:
        async def evaluate(self, *_args, **_kwargs):
            raise RuntimeError("Qlik Engine RPC error (code 27): Object not found")

    transport = BrowserEngineTransport(_FailingPage())
    transport._installed = True
    with pytest.raises(QlikEngineError) as raised:
        await transport.rpc(1, "GetDocList")
    assert not isinstance(raised.value, CdpPageUnavailableError)


async def test_cancelled_cdp_attach_closes_its_connection():
    waiting = asyncio.Event()
    disconnected = asyncio.Event()

    async def fake_cdp(websocket):
        try:
            async for raw in websocket:
                msg = json.loads(raw)
                if msg["method"] == "Target.getTargets":
                    waiting.set()  # leave the attach blocked on this reply
        finally:
            disconnected.set()

    async with websockets.serve(fake_cdp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        page = CdpPage(
            f"ws://127.0.0.1:{port}/devtools/browser/test", "https://qlik.example.test/azure"
        )
        attach = asyncio.create_task(page.connect())
        try:
            async with asyncio.timeout(5):
                await waiting.wait()
            attach.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attach
            async with asyncio.timeout(5):
                await disconnected.wait()
            assert page._socket is None
            assert page._reader is None
        finally:
            await page.close()


def test_expected_null_requires_the_key_to_be_present():
    assert not dict_contains({}, {"a": None})
    assert not dict_contains({"nested": {}}, {"nested": {"a": None}})
    assert not cells_match([{"name": "x"}], [{"name": "x", "bounds": None}])
    assert dict_contains({"a": None, "added": 1}, {"a": None})
