"""One-time local connection preference for read-only Engine access."""

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from . import broker
from .artifacts import durable_json
from .broker import BACKENDS, checked_name
from .direct_config import direct_config_path, direct_profile_names, load_direct_profile
from .engine.chrome_cdp import discover_chrome_cdp
from .engine.terminal_page import discover_terminal_browser_target

Transport = Literal["direct", "broker"]


@dataclass(frozen=True)
class Preference:
    """The saved default: a transport, its name, and an optional remembered app."""

    transport: Transport
    name: str
    app: UUID | None = None


def _path() -> Path:
    return direct_config_path().with_name("inventory.json")


def _app(value: object) -> UUID:
    if isinstance(value, str) and value.strip():
        try:
            return UUID(value)
        except ValueError:
            pass
    raise ValueError("Invalid inventory preference; run qlix setup again.")


def _preference(value: object) -> Preference:
    if isinstance(value, dict) and set(value) in (
        {"transport", "name"},
        {"transport", "name", "app"},
    ):
        name = value["name"]
        if isinstance(name, str) and name.strip():
            if value["transport"] == "direct":
                return Preference("direct", name, _optional_app(value))
            if value["transport"] == "broker":
                return Preference("broker", checked_name(name), _optional_app(value))
    raise ValueError("Invalid inventory preference; run qlix setup again.")


def _optional_app(value: dict[str, object]) -> UUID | None:
    return _app(value["app"]) if "app" in value else None


def load_preference() -> Preference | None:
    try:
        value = json.loads(_path().read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError("Invalid inventory preference; run qlix setup again.") from exc
    return _preference(value)


def broker_name(command: str, explicit: str | None) -> str:
    """Broker for a broker-only command; refuse instead of switching transport."""
    if explicit is not None:
        return explicit
    preference = load_preference()
    if preference is None:
        return os.getenv("QLIK_CONNECTION") or "default"
    if preference.transport == "direct":
        raise ValueError(
            f"{command} needs a browser broker, but the default connection is PEM profile "
            f"{preference.name!r}. Pass --connection NAME."
        )
    return preference.name


def describe() -> dict[str, str]:
    """Report the connection read-only commands will use, and where it came from."""
    preference = load_preference()
    if preference is not None:
        source = "setup"
        transport, name, app = preference.transport, preference.name, preference.app
    elif os.getenv("QLIK_CONNECTION"):
        source, transport, name, app = "environment", "broker", os.environ["QLIK_CONNECTION"], None
    else:
        source, transport, name, app = "builtin", "broker", "default", None
    report = {"source": source, "transport": transport, "name": name, "path": str(_path())}
    if app is not None:
        report["app"] = str(app)
    return report


def clear() -> dict[str, object]:
    """Remove the saved default, including a remembered app; an absent default succeeds."""
    path = _path()
    try:
        path.unlink()
    except FileNotFoundError:
        return {"removed": False, "path": str(path)}
    return {"removed": True, "path": str(path)}


def _discover_terminal_browser(endpoint: str) -> tuple[str, str] | None:
    found = shutil.which("terminal-browser")
    if not found:
        return None
    path = Path(found).absolute()
    if not path.is_absolute():
        return None
    return discover_terminal_browser_target(path, endpoint)


def _discover_chrome_cdp() -> tuple[str, str] | None:
    # An invalid QLIX_CHROME_CDP_URL or several distinct local browsers must reach
    # the user: attaching to some other browser could act as another Qlik identity.
    return discover_chrome_cdp()


def _setup_urls(url: str) -> tuple[str, str]:
    # The proxy binds the broker; the Hub path only helps pick a browser tab.
    if any(char.isspace() or ord(char) < 32 for char in url):
        raise ValueError("use a Qlik HTTPS URL without whitespace")
    parsed = urlsplit(url)
    hub = re.fullmatch(r"(.*?)/hub((?:/[A-Za-z0-9_-]+)*/?)", parsed.path, re.IGNORECASE)
    if "?" in url or "#" in url:
        raise ValueError("use a Qlik HTTPS URL without parameters or fragments")
    if hub is None:
        endpoint = broker.endpoint(url)
        return endpoint, f"{endpoint}/hub/"
    endpoint = broker.endpoint(url[: -len(parsed.path)] + hub[1])
    return endpoint, f"{endpoint}/hub{hub[2] or '/'}"


def _connection_slug(endpoint: str) -> str:
    """A name stem from a normalized endpoint: its host labels and proxy path."""
    parsed = urlsplit(endpoint)
    parts = [parsed.hostname or "", *(s for s in parsed.path.split("/") if s)]
    slug = re.sub(r"[^a-z0-9]", "-", "-".join(parts).lower())
    return re.sub(r"-+", "-", slug).strip("-") or "qlix"


def _connection_name(endpoint: str, rows: list[dict[str, Any]]) -> str:
    """Name a new broker: the name serving this endpoint, else `default`, else derived.

    A name is bound to one endpoint, so never propose a name a running broker
    already serves elsewhere; suffix a taken derived name instead.
    """
    for row in rows:
        if row.get("url") == endpoint:
            return checked_name(row["name"])
    bound = {row.get("name"): row.get("url") for row in rows}
    if "default" not in bound:
        return "default"
    base = _connection_slug(endpoint)
    for attempt in range(10):
        suffix = "" if attempt == 0 else f"-{attempt + 1}"
        name = checked_name(base[: 32 - len(suffix)].rstrip("-") + suffix)
        if name not in bound or bound[name] == endpoint:
            return name
    raise ValueError("No free connection name; pass --connection or disconnect one.")


def _refuse_unless_ready(endpoint: str, matches: list[dict[str, Any]]) -> str:
    """Return the one ready broker for this endpoint, else name what blocks it.

    A lone broker that failed sign-in is a different problem from several brokers
    serving one endpoint; reporting both as "unambiguous" hid the state and reason
    that say how to recover.
    """
    if len(matches) > 1:
        names = ", ".join(sorted(repr(row.get("name")) for row in matches))
        raise ValueError(
            f"Several qlix connections serve {endpoint} ({names}); inspect qlix connections, "
            "disconnect all but the one you want, and retry."
        )
    row = matches[0]
    name = checked_name(row["name"])
    state = row.get("state") or "unknown"
    if state == "ready":
        return name
    reason = row.get("reason")
    backend = row.get("backend")
    # A backend's own failure reason (for example a missing optional dependency for
    # chrome-cdp) is not the user's remedy: it describes one path that may not even
    # exist on this host. Label it as a report and name a path that does work.
    reported = f" It reported: {str(reason).rstrip('.')}." if reason else ""
    if state == "signing-in":
        hint = " Finish sign-in or approve browser attachment if prompted, then retry."
    elif state == "sign-in-failed":
        source = (
            f"That failure came from the {backend} backend and may not apply to another"
            if backend
            else "That reason may not apply to another backend"
        )
        hint = (
            f" Run qlix disconnect {name} to release it, then retry. {source}."
            " To reuse a browser that is already open, pass --backend terminal-browser."
        )
    else:
        hint = " Inspect qlix connections before retrying."
    raise ValueError(
        f"No ready qlix connection for {endpoint}: {name!r} is {state}.{reported}{hint}"
    )


def _reuse_session(url: str, *, backend: str | None = None) -> tuple[Transport, str]:
    if backend is not None and backend not in BACKENDS:
        raise ValueError(f"unsupported browser backend: {backend!r}")
    endpoint, hub_url = _setup_urls(url)
    rows = broker.connections()

    if backend is None:
        matches = [row for row in rows if row.get("url") == endpoint]
        if matches:
            name = _refuse_unless_ready(endpoint, matches)
            print(f"Reusing ready connection {name!r}.", file=sys.stderr)
            return "broker", name
    browser = target = None
    chrome_cdp: tuple[str, str] | None = None
    if backend in (None, "terminal-browser"):
        found = _discover_terminal_browser(endpoint)
        if found:
            backend = "terminal-browser"
            browser, target = found
        elif backend == "terminal-browser":
            raise ValueError("No matching terminal-browser tab. Open the Hub there and retry.")
    if backend in (None, "chrome-cdp"):
        chrome_cdp = _discover_chrome_cdp()
        if chrome_cdp is None:
            raise ValueError(
                "No ready qlix connection or matching browser available. Open the Hub in terminal-browser or enable remote debugging in Chrome."
            )
        backend = "chrome-cdp"
    # Refuse a backend whose extra is missing before announcing a connection that
    # `start` would immediately decline to create.
    if backend is not None:
        broker.require_backend_dependency(backend)
    # A label names the candidate picked for the attachment about to happen; it is
    # not proof of which browser holds the Qlik session.
    candidate = f" (selected candidate: {chrome_cdp[1]})" if chrome_cdp is not None else ""
    name = _connection_name(endpoint, rows)
    print(
        f"Connecting with {backend}{candidate} as {name!r}; approve sign-in or attachment in the browser if prompted.",
        file=sys.stderr,
        flush=True,
    )
    if chrome_cdp is not None:
        print(
            "If no single Chrome tab matches, qlix will open the Hub in a new tab; sign in there if needed.",
            file=sys.stderr,
            flush=True,
        )
        # Carry the discovered endpoint to the broker child: it is a candidate for
        # the next attachment, not a proven Qlik identity of an existing broker.
        broker.start(
            name,
            endpoint,
            wait=True,
            backend=backend,
            browser=browser,
            target=target,
            chrome_cdp_url=chrome_cdp[0],
            chrome_hub_url=hub_url,
        )
    else:
        broker.start(name, endpoint, wait=True, backend=backend, browser=browser, target=target)
    return "broker", name


def _prompt() -> tuple[Transport, str]:
    if not sys.stdin.isatty():
        raise ValueError("Pass a Qlik HTTPS URL for SSO, --profile NAME, or --connection NAME.")
    profiles = direct_profile_names()
    try:
        if profiles:
            print(
                "Paste your Qlik HTTPS URL to reuse a session, or choose a PEM profile:",
                file=sys.stderr,
            )
            for i, profile in enumerate(profiles, 1):
                print(f"  {i}. PEM profile {profile!r}", file=sys.stderr)
            print("URL or profile number: ", end="", file=sys.stderr, flush=True)
            choice = input().strip()
            for i, profile in enumerate(profiles, 1):
                if choice == str(i):
                    return "direct", profile
            if choice and choice.lower() != "b":
                return _reuse_session(choice)
        print(
            "Paste your Qlik HTTPS URL to reuse an existing session: ",
            end="",
            file=sys.stderr,
            flush=True,
        )
        url = input().strip()
        if not url:
            raise ValueError("Setup cancelled; no preference changed.")
        return _reuse_session(url)
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValueError("Setup cancelled; no preference changed.") from exc


def _checked(transport: Transport, name: str) -> tuple[Transport, str]:
    if transport == "direct":
        load_direct_profile(name)
    else:
        checked_name(name)
    return transport, name


def _store(transport: Transport, name: str, app: UUID | None) -> dict[str, str]:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = {"transport": transport, "name": name}
    if app is not None:
        result["app"] = str(app)
    durable_json(path, result, replace=True)
    return result


def configure(
    profile: str | None,
    connection: str | None,
    url: str | None = None,
    *,
    backend: str | None = None,
) -> dict[str, str]:
    if backend is not None and url is None:
        raise ValueError("--backend can only be used when setting up a Qlik URL.")
    transport: Transport
    if url is not None:
        transport, name = _reuse_session(url, backend=backend)
    elif profile is not None:
        transport, name = "direct", profile
    elif connection is not None:
        transport, name = "broker", connection
    else:
        transport, name = _prompt()
    transport, name = _checked(transport, name)
    return _store(transport, name, None)


def remember_app(app: UUID, profile: str | None) -> dict[str, str]:
    """Save an app for a PEM profile, keeping any other saved default untouched.

    A browser broker keeps its remembered app in the broker itself, per context, so
    this raises rather than duplicating that state on disk.
    """
    if profile is None:
        preference = load_preference()
        if preference is None or preference.transport != "direct":
            raise ValueError(
                "Save a PEM default first (qlix setup --profile NAME), or pass --profile NAME."
            )
        profile = preference.name
    transport, name = _checked("direct", profile)
    return _store(transport, name, app)
