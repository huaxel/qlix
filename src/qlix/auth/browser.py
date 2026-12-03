"""Shared persistent-browser SSO helper for local Qlik scripts."""

from __future__ import annotations

import asyncio
import os
import pwd
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import ParseResult, urlparse

from playwright.async_api import BrowserContext, Page, Playwright
from playwright.async_api import Error as PlaywrightError

DEFAULT_PROFILE = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/qlix/browser"
_HUB_READY_JS = (
    "({origin, path}) => location.origin === origin && "
    "(location.pathname === path || location.pathname.startsWith(path + '/'))"
)


def _is_hub_path(path: str, expected_path: str) -> bool:
    """Match the hub path itself or a descendant, not a prefix collision."""
    return path == expected_path or path.startswith(f"{expected_path}/")


def _canonical_origin(parsed: ParseResult) -> str:
    """Build the HTTP(S) origin with the default port omitted."""
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    default_port = 443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else None
    authority = f"{host}:{port}" if port not in (None, default_port) else host
    return f"{parsed.scheme}://{authority}"


def _profile_directory() -> Path:
    configured = os.environ.get("QLIK_BROWSER_PROFILE")
    profile = Path(configured).expanduser() if configured else DEFAULT_PROFILE
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and profile.stat().st_mode & 0o077:
        raise PermissionError(
            f"The Qlik SSO profile {profile} is accessible to group or other users. "
            "Restrict its permissions to the owner before using it."
        )
    return profile


def _sso_timeout_ms() -> int:
    """SSO wait timeout in milliseconds (``QLIK_SSO_TIMEOUT_MS``, default 300000).

    Slow sign-in flows (MFA, Conditional Access) can exceed the default five
    minutes; operators can widen the wait without editing the module.
    """
    raw = os.environ.get("QLIK_SSO_TIMEOUT_MS", "").strip()
    if not raw:
        return 300_000
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            "QLIK_SSO_TIMEOUT_MS must be a positive integer number of milliseconds"
        ) from exc
    if value <= 0:
        raise ValueError("QLIK_SSO_TIMEOUT_MS must be a positive integer number of milliseconds")
    return value


async def _close_context(context: BrowserContext) -> None:
    """Close a browser context without replacing the error that triggered cleanup."""
    with suppress(Exception, asyncio.CancelledError):
        await context.close()


async def open_authenticated_page(
    playwright: Playwright, base_url: str
) -> tuple[BrowserContext, Page]:
    """Open the hub using a persistent browser profile and wait for SSO if needed."""
    mode = os.environ.get("QLIK_HEADLESS", "0")
    if mode not in {"0", "1"}:
        raise ValueError("QLIK_HEADLESS must be 0 (interactive) or 1 (reuse existing SSO).")
    headless = mode == "1"
    sso_timeout_ms = _sso_timeout_ms()
    profile = _profile_directory()
    try:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=headless,
        )
    except PlaywrightError as error:
        if "Opening in existing browser session" in str(error):
            raise RuntimeError(
                f"The Qlik SSO profile {profile} is already open in another Chromium process. "
                "Close that browser before running another Qlik script; do not delete profile "
                "lock files while Chromium is active."
            ) from error
        raise
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        parsed = urlparse(base_url)
        expected_origin = _canonical_origin(parsed)
        hub_url = f"{base_url.rstrip('/')}/hub/"
        expected_path = f"{parsed.path.rstrip('/')}/hub"
        await page.goto(hub_url, wait_until="domcontentloaded")
        current_url = urlparse(page.url)
        if not (
            _canonical_origin(current_url) == expected_origin
            and _is_hub_path(current_url.path, expected_path)
        ):
            if headless:
                raise RuntimeError(
                    "Headless Qlik requires an already authenticated SSO profile. "
                    "Run with QLIK_HEADLESS=0 on a graphical desktop to complete sign-in."
                )
            print(
                "Complete SSO sign-in in the Qlik browser window if prompted; "
                "the script will continue automatically.",
                file=sys.stderr,
                flush=True,
            )
        await page.wait_for_function(
            _HUB_READY_JS,
            arg={"origin": expected_origin, "path": expected_path},
            timeout=sso_timeout_ms,
        )
        return context, page
    except PlaywrightError as error:
        await _close_context(context)
        if "Target page, context or browser has been closed" in str(error):
            raise RuntimeError(
                "The Qlik SSO browser window closed before authentication returned "
                "to the Hub. Keep the runner's Google Chrome for Testing window open "
                "until the Hub appears, then retry."
            ) from error
        raise
    except Exception:
        await _close_context(context)
        raise
    except BaseException:
        # Preserve interruptions (for example Ctrl-C during SSO) even if the
        # browser driver has already disconnected and context.close() fails.
        await _close_context(context)
        raise


async def open_hub_page(context: BrowserContext, base_url: str, timeout_ms: int = 60_000) -> Page:
    """Open another hub page in an already authenticated context.

    The page shares the context's cookies, so it reuses the same Qlik proxy session
    instead of signing in again. It never waits for interactive SSO.
    """
    parsed = urlparse(base_url)
    expected_origin = _canonical_origin(parsed)
    expected_path = f"{parsed.path.rstrip('/')}/hub"
    page = await context.new_page()
    try:
        await page.goto(f"{base_url.rstrip('/')}/hub/", wait_until="domcontentloaded")
        await page.wait_for_function(
            _HUB_READY_JS,
            arg={"origin": expected_origin, "path": expected_path},
            timeout=timeout_ms,
        )
        return page
    except BaseException:
        with suppress(Exception):
            await page.close()
        raise
