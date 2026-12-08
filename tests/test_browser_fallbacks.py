import json
import subprocess
from pathlib import Path

import pytest
import websockets

from qlix import broker, inventory_setup
from qlix.cli import main
from qlix.engine.chrome_cdp import (
    CdpPage,
    CdpPageError,
    CdpPageUnavailableError,
    discover_chrome_cdp_url,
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


async def test_created_tab_wait_ignores_other_matching_tabs(monkeypatch):
    page = CdpPage("ws://127.0.0.1:9222/devtools/browser/test", "https://qlik.example.test/azure")

    async def targets(*args, **kwargs):
        return {
            "targetInfos": [
                {
                    "targetId": TARGET_B,
                    "type": "page",
                    "url": "https://qlik.example.test/azure/hub/",
                }
            ]
        }

    monkeypatch.setattr(page, "_send", targets)
    assert await page._find_matching_target(preferred_id=TARGET_A) is None
