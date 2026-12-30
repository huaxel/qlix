"""Proxy-session hygiene for qlik_engine.browser_page, without a browser or network."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from qlix import broker
from qlix.auth import browser as auth
from qlix.engine import client as qlik_engine

BASE = "https://example.invalid/azure"


class FakePage:
    def __init__(self, log: list[str], name: str, logout_status: int = 204) -> None:
        self.log, self.name, self.logout_status = log, name, logout_status
        self.url = f"{BASE}/hub/"

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.log.append(f"{self.name}:goto")

    async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def evaluate(self, script: str, arg: dict[str, Any]) -> Any:
        assert 'method: "DELETE"' in script and arg["url"] == f"{BASE}/qps/user"
        self.log.append(f"{self.name}:logout")
        return self.logout_status

    async def close(self) -> None:
        self.log.append(f"{self.name}:close")


class FakeContext:
    def __init__(self, log: list[str]) -> None:
        self.log, self.tabs = log, 0

    async def new_page(self) -> FakePage:
        self.tabs += 1
        return FakePage(self.log, f"tab{self.tabs}")

    async def close(self) -> None:
        self.log.append("context:close")


@pytest.fixture
def fake_browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path))
    state: dict[str, Any] = {"log": [], "launches": 0}

    async def open_authenticated_page(_playwright: Any, _base: str) -> tuple[Any, Any]:
        state["launches"] += 1
        state["context"] = FakeContext(state["log"])
        return state["context"], FakePage(state["log"], "main")

    @asynccontextmanager
    async def async_playwright():  # type: ignore[no-untyped-def]
        yield SimpleNamespace()

    monkeypatch.setattr(auth, "open_authenticated_page", open_authenticated_page)
    monkeypatch.setitem(
        sys.modules, "playwright.async_api", SimpleNamespace(async_playwright=async_playwright)
    )
    return state


def test_outer_page_ends_its_proxy_session_before_closing(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            pass

    asyncio.run(run())
    assert fake_browser["log"] == ["main:logout", "context:close"]


def test_python_client_respects_broker_lease(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE + "/"):
            pass

    fd = broker.lock_endpoint(BASE)
    try:
        with pytest.raises(ValueError, match="already leased"):
            asyncio.run(run())
        assert fake_browser["launches"] == 0
    finally:
        os.close(fd)
    asyncio.run(run())
    assert fake_browser["launches"] == 1


def test_python_refusal_starts_shared_cooldown(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            raise qlik_engine.QlikSessionLimitError("refused")

    with pytest.raises(qlik_engine.QlikSessionLimitError):
        asyncio.run(run())
    with pytest.raises(ValueError, match="cooldown"):
        broker.lock_endpoint(BASE)
    assert fake_browser["launches"] == 1


def test_unhandled_rpc_refusal_records_one_session_limit_event(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from qlix import signin_log

    transport = qlik_engine.BrowserEngineTransport
    monkeypatch.setattr(transport, "open", AsyncMock())
    monkeypatch.setattr(transport, "close", AsyncMock())
    monkeypatch.setattr(
        transport, "rpc", AsyncMock(side_effect=qlik_engine.QlikSessionLimitError("refused"))
    )

    async def run() -> None:
        with pytest.raises(qlik_engine.QlikSessionLimitError):
            async with qlik_engine.engine_session(BASE) as session:
                await session.open_doc("app-id")

    asyncio.run(run())
    assert len(signin_log.summary(3600)["session_limit_events"]) == 1


def test_handled_rpc_refusal_starts_shared_cooldown(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = qlik_engine.BrowserEngineTransport
    monkeypatch.setattr(transport, "open", AsyncMock())
    monkeypatch.setattr(transport, "close", AsyncMock())
    monkeypatch.setattr(
        transport, "rpc", AsyncMock(side_effect=qlik_engine.QlikSessionLimitError("refused"))
    )

    async def run() -> None:
        async with qlik_engine.engine_session(BASE) as session:
            with pytest.raises(qlik_engine.QlikSessionLimitError, match="OpenDoc failed: refused"):
                await session.open_doc("app-id")
            with pytest.raises(ValueError, match="cooldown"):
                broker.check_session_cooldown(BASE)
        with pytest.raises(ValueError, match="cooldown"):
            async with qlik_engine.browser_page(BASE):
                pytest.fail("cooldown did not block sign-in")

    asyncio.run(run())
    assert fake_browser["launches"] == 1


def test_handled_nested_refusal_starts_shared_cooldown(fake_browser: dict[str, Any]) -> None:
    from qlix import signin_log

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            with pytest.raises(qlik_engine.QlikSessionLimitError, match="refused"):
                async with qlik_engine.browser_page(BASE):
                    raise qlik_engine.QlikSessionLimitError("refused")
        with pytest.raises(ValueError, match="cooldown"):
            async with qlik_engine.browser_page(BASE):
                pytest.fail("cooldown did not block sign-in")

    asyncio.run(run())
    assert fake_browser["launches"] == 1
    assert len(signin_log.summary(3600)["session_limit_events"]) == 1


def test_nested_pages_reuse_one_sign_in(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            for _ in range(3):
                async with qlik_engine.browser_page(BASE + "/"):
                    pass

    asyncio.run(run())
    assert fake_browser["launches"] == 1
    assert fake_browser["log"] == [
        "tab1:goto",
        "tab1:close",
        "tab2:goto",
        "tab2:close",
        "tab3:goto",
        "tab3:close",
        "main:logout",
        "context:close",
    ]


def test_sequential_runs_each_sign_in_and_log_out(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        for _ in range(2):
            async with qlik_engine.browser_page(BASE):
                pass

    asyncio.run(run())
    assert fake_browser["launches"] == 2
    assert fake_browser["log"].count("main:logout") == 2


def test_nested_page_for_another_server_is_refused(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            async with qlik_engine.browser_page("https://other.invalid/azure"):
                pass

    with pytest.raises(qlik_engine.QlikEngineError, match="another base URL"):
        asyncio.run(run())
    assert fake_browser["log"][-2:] == ["main:logout", "context:close"]


@pytest.mark.parametrize("primary", [ValueError("primary failure"), asyncio.CancelledError()])
def test_context_cleanup_error_does_not_replace_the_primary_error(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch, primary: BaseException
) -> None:
    async def open_authenticated_page(_playwright: Any, _base: str) -> tuple[Any, Any]:
        context = FakeContext(fake_browser["log"])

        async def failing_close() -> None:
            fake_browser["log"].append("context:close")
            raise RuntimeError("teardown failed")

        context.close = failing_close  # type: ignore[method-assign]
        return context, FakePage(fake_browser["log"], "main")

    monkeypatch.setattr(auth, "open_authenticated_page", open_authenticated_page)

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            raise primary

    with pytest.raises(type(primary)) as raised:
        asyncio.run(run())
    assert raised.value is primary
    assert fake_browser["log"][-2:] == ["main:logout", "context:close"]


def test_cancellation_during_context_close_is_not_swallowed(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    close_started = asyncio.Event()

    async def open_authenticated_page(_playwright: Any, _base: str) -> tuple[Any, Any]:
        context = FakeContext(fake_browser["log"])

        async def slow_close() -> None:
            close_started.set()
            await asyncio.Event().wait()

        context.close = slow_close  # type: ignore[method-assign]
        return context, FakePage(fake_browser["log"], "main")

    monkeypatch.setattr(auth, "open_authenticated_page", open_authenticated_page)

    async def run() -> None:
        async def page_run() -> None:
            async with qlik_engine.browser_page(BASE):
                pass

        task = asyncio.create_task(page_run())
        await close_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_failed_logout_still_closes_the_browser() -> None:
    log: list[str] = []

    class BrokenPage(FakePage):
        async def evaluate(self, script: str, arg: dict[str, Any]) -> Any:
            raise RuntimeError("page gone")

    assert asyncio.run(qlik_engine.end_proxy_session(BrokenPage(log, "x"), BASE)) is False
    assert asyncio.run(qlik_engine.end_proxy_session(FakePage(log, "y", 204), BASE)) is True
    assert asyncio.run(qlik_engine.end_proxy_session(FakePage(log, "z", 0), BASE)) is False


def test_hub_tab_is_closed_when_it_cannot_reach_the_hub() -> None:
    log: list[str] = []

    class StuckPage(FakePage):
        async def wait_for_function(self, *_args: Any, **_kwargs: Any) -> None:
            raise TimeoutError("hub never loaded")

    class Ctx(FakeContext):
        async def new_page(self) -> FakePage:
            return StuckPage(log, "stuck")

    with pytest.raises(TimeoutError):
        asyncio.run(auth.open_hub_page(Ctx(log), BASE))
    assert log == ["stuck:goto", "stuck:close"]


def test_unconfirmed_logout_is_reported(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def refused(_page: Any, _base: str) -> bool:
        return False

    monkeypatch.setattr(qlik_engine, "end_proxy_session", refused)

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            pass

    asyncio.run(run())
    assert "did not confirm the proxy-session logout" in caplog.text
    assert fake_browser["log"] == ["context:close"]


def test_failure_in_the_body_still_logs_out_and_resets(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            raise RuntimeError("script failed")

    with pytest.raises(RuntimeError, match="script failed"):
        asyncio.run(run())
    assert fake_browser["log"] == ["main:logout", "context:close"]
    assert qlik_engine._ACTIVE_BROWSER.get() is None


def test_failure_in_a_nested_tab_closes_it_and_propagates(fake_browser: dict[str, Any]) -> None:
    async def run() -> None:
        async with qlik_engine.browser_page(BASE), qlik_engine.browser_page(BASE):
            raise RuntimeError("rpc failed")

    with pytest.raises(RuntimeError, match="rpc failed"):
        asyncio.run(run())
    assert fake_browser["log"] == ["tab1:goto", "tab1:close", "main:logout", "context:close"]


def test_concurrent_nested_tabs_share_one_launch(fake_browser: dict[str, Any]) -> None:
    async def tab() -> None:
        async with qlik_engine.browser_page(BASE):
            await asyncio.sleep(0)

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            await asyncio.gather(tab(), tab())

    asyncio.run(run())
    assert fake_browser["launches"] == 1
    assert fake_browser["context"].tabs == 2
    assert fake_browser["log"][-2:] == ["main:logout", "context:close"]


def test_interrupted_logout_still_closes_the_browser(
    fake_browser: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(_page: Any, _base: str) -> bool:
        raise asyncio.CancelledError

    monkeypatch.setattr(qlik_engine, "end_proxy_session", cancelled)

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            pass

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert fake_browser["log"] == ["context:close"]
