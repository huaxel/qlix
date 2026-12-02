"""Authentication mode tests without a browser, cookies, credentials or network."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from qlix.auth import browser as auth


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/azure/hub", True),
        ("/azure/hub/", True),
        ("/azure/hub/sheets", True),
        ("/azure/hub-old", False),
        ("/azure/hub-old/sheets", False),
        ("/azure/hubx", False),
    ],
)
def test_hub_path_requires_exact_path_or_slash_boundary(path, expected):
    assert auth._is_hub_path(path, "/azure/hub") is expected


def test_sso_timeout_defaults_to_five_minutes(monkeypatch):
    monkeypatch.delenv("QLIK_SSO_TIMEOUT_MS", raising=False)
    assert auth._sso_timeout_ms() == 300_000


@pytest.mark.parametrize("raw,expected", [("600000", 600_000), ("  42  ", 42)])
def test_sso_timeout_is_configurable(raw, expected, monkeypatch):
    monkeypatch.setenv("QLIK_SSO_TIMEOUT_MS", raw)
    assert auth._sso_timeout_ms() == expected


@pytest.mark.parametrize("raw", ["0", "-5", "abc", "1.5"])
def test_sso_timeout_rejects_invalid_values(raw, monkeypatch):
    monkeypatch.setenv("QLIK_SSO_TIMEOUT_MS", raw)
    with pytest.raises(ValueError, match="QLIK_SSO_TIMEOUT_MS must be"):
        auth._sso_timeout_ms()


def test_sso_wait_uses_configured_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.delenv("QLIK_HEADLESS", raising=False)
    monkeypatch.setenv("QLIK_SSO_TIMEOUT_MS", "600000")
    page = Page()
    context = Context(page)
    chromium = Chromium(context)
    asyncio.run(
        auth.open_authenticated_page(
            SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
        )
    )
    assert page.waited
    assert page.wait_timeout == 600_000


class Page:
    def __init__(self, authenticated=True):
        self.url = (
            "https://example.invalid/azure/hub/"
            if authenticated
            else "https://login.example.invalid/"
        )
        self.waited = False
        self.wait_expression = None
        self.wait_arg = None
        self.wait_timeout = None

    async def goto(self, *args, **kwargs):
        pass

    async def wait_for_function(self, expression, *args, **kwargs):
        self.waited = True
        self.wait_expression = expression
        self.wait_arg = kwargs.get("arg")
        self.wait_timeout = kwargs.get("timeout")


class ClosedPage(Page):
    async def wait_for_function(self, expression, *args, **kwargs):
        raise auth.PlaywrightError("Target page, context or browser has been closed")


class InterruptedPage(Page):
    async def wait_for_function(self, expression, *args, **kwargs):
        raise KeyboardInterrupt("user interrupted SSO wait")


class Context:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    async def close(self):
        self.closed = True


class DisconnectedContext(Context):
    async def close(self):
        self.closed = True
        raise RuntimeError("browser driver disconnected")


class Chromium:
    def __init__(self, context):
        self.context = context
        self.options = None

    async def launch_persistent_context(self, **kwargs):
        self.options = kwargs
        return self.context


@pytest.mark.parametrize("mode,headless", [(None, False), ("0", False), ("1", True)])
def test_browser_mode_is_explicit_and_reuses_private_profile(tmp_path, monkeypatch, mode, headless):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    if mode is None:
        monkeypatch.delenv("QLIK_HEADLESS", raising=False)
    else:
        monkeypatch.setenv("QLIK_HEADLESS", mode)
    page = Page()
    context = Context(page)
    chromium = Chromium(context)
    result = asyncio.run(
        auth.open_authenticated_page(
            SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
        )
    )
    assert result == (context, page)
    assert chromium.options["headless"] is headless
    assert chromium.options["user_data_dir"] == str(tmp_path / "profile")
    assert (tmp_path / "profile").stat().st_mode & 0o777 == 0o700
    assert page.waited and not context.closed
    assert "location.origin === origin" in page.wait_expression
    assert "location.pathname === path || location.pathname.startsWith(path + '/')" in (
        page.wait_expression
    )


def test_headless_sign_in_fails_fast_and_closes_context(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "1")
    page = Page(authenticated=False)
    context = Context(page)
    chromium = Chromium(context)
    with pytest.raises(RuntimeError, match="already authenticated SSO"):
        asyncio.run(
            auth.open_authenticated_page(
                SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
            )
        )
    assert context.closed and not page.waited


def test_closed_sso_window_has_actionable_error_and_closes_context(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "0")
    page = ClosedPage()
    context = Context(page)
    chromium = Chromium(context)

    with pytest.raises(RuntimeError, match="Keep the runner's Google Chrome"):
        asyncio.run(
            auth.open_authenticated_page(
                SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
            )
        )

    assert context.closed


def test_interruption_is_preserved_when_browser_cleanup_also_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "0")
    context = DisconnectedContext(InterruptedPage(authenticated=False))
    chromium = Chromium(context)

    with pytest.raises(KeyboardInterrupt, match="user interrupted SSO wait"):
        asyncio.run(
            auth.open_authenticated_page(
                SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
            )
        )

    assert context.closed


@pytest.mark.parametrize("error", [RuntimeError("new page failed"), asyncio.CancelledError()])
@pytest.mark.parametrize(
    "cleanup_error", [RuntimeError("teardown failed"), asyncio.CancelledError()]
)
def test_initial_page_failure_closes_context_and_preserves_error(
    tmp_path, monkeypatch, error, cleanup_error
):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))

    class EmptyContext(Context):
        async def new_page(self):
            raise error

        async def close(self):
            await super().close()
            raise cleanup_error

    context = EmptyContext(Page())
    context.pages = []
    with pytest.raises(type(error)) as caught:
        asyncio.run(
            auth.open_authenticated_page(
                SimpleNamespace(chromium=Chromium(context)), "https://example.invalid/azure"
            )
        )
    assert caught.value is error
    assert context.closed


def test_invalid_mode_does_not_launch_or_create_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "true")
    chromium = Chromium(Context(Page()))
    with pytest.raises(ValueError, match="QLIK_HEADLESS must be"):
        asyncio.run(
            auth.open_authenticated_page(
                SimpleNamespace(chromium=chromium), "https://example.invalid/azure"
            )
        )
    assert chromium.options is None
    assert not (tmp_path / "profile").exists()


def test_existing_private_profile_is_validated_without_chmod(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o700)
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(profile))
    monkeypatch.setattr(Path, "chmod", lambda *_args, **_kwargs: pytest.fail("unexpected chmod"))

    assert auth._profile_directory() == profile


def test_insecure_existing_profile_is_rejected_without_rewriting_permissions(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o755)
    profile.chmod(0o755)
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(profile))
    monkeypatch.setattr(Path, "chmod", lambda *_args, **_kwargs: pytest.fail("unexpected chmod"))

    with pytest.raises(PermissionError, match="accessible to group or other users"):
        auth._profile_directory()
    assert profile.stat().st_mode & 0o777 == 0o755


def test_origin_comparison_normalizes_case_and_default_port(tmp_path, monkeypatch):
    import argparse

    from qlix.engine.client import valid_base_url

    assert valid_base_url("https://Example.Invalid:443/azure/") == "https://example.invalid/azure"
    assert (
        valid_base_url("https://Example.Invalid:8443/azure/")
        == "https://example.invalid:8443/azure"
    )
    with pytest.raises(argparse.ArgumentTypeError, match="path parameters"):
        valid_base_url("https://example.invalid/azure;foo=bar")

    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "1")
    page = Page(authenticated=True)
    context = Context(page)
    asyncio.run(
        auth.open_authenticated_page(
            SimpleNamespace(chromium=Chromium(context)), "https://Example.Invalid:443/azure"
        )
    )
    assert page.wait_arg == {"origin": "https://example.invalid", "path": "/azure/hub"}


@pytest.mark.parametrize("port", ["", ":443"])
async def test_headless_rejects_http_redirect_on_same_host(tmp_path, monkeypatch, port):
    monkeypatch.setenv("QLIK_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setenv("QLIK_HEADLESS", "1")
    page = Page()
    page.url = "http://example.invalid/azure/hub/"
    context = Context(page)

    with pytest.raises(RuntimeError, match="already authenticated SSO"):
        await auth.open_authenticated_page(
            SimpleNamespace(chromium=Chromium(context)), f"https://example.invalid{port}/azure"
        )

    assert context.closed and not page.waited


async def test_new_hub_tab_waits_for_configured_origin():
    page = Page()

    async def new_page():
        return page

    context = SimpleNamespace(new_page=new_page)
    assert await auth.open_hub_page(context, "https://Example.Invalid:8443/azure") is page
    assert "location.origin === origin" in page.wait_expression
    assert page.wait_arg == {"origin": "https://example.invalid:8443", "path": "/azure/hub"}
