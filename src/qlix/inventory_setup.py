"""One-time local connection preference for read-only Engine access."""

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from .artifacts import durable_json
from .broker import checked_name
from .direct_config import direct_config_path, direct_profile_names, load_direct_profile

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


def _prompt() -> tuple[Transport, str]:
    if not sys.stdin.isatty():
        raise ValueError("Run qlix setup in a terminal, or supply --profile or --connection.")
    profiles = direct_profile_names()
    print("Choose the default connection for read-only commands:", file=sys.stderr)
    for i, profile in enumerate(profiles, 1):
        print(f"  {i}. PEM profile {profile!r}", file=sys.stderr)
    print("  b. Named browser broker", file=sys.stderr)
    try:
        print("Choice: ", end="", file=sys.stderr, flush=True)
        choice = input().strip()
        if choice.lower() == "b":
            print("Broker name: ", end="", file=sys.stderr, flush=True)
            return "broker", input().strip()
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValueError("Setup cancelled; no preference changed.") from exc
    for i, profile in enumerate(profiles, 1):
        if choice == str(i):
            return "direct", profile
    raise ValueError("Invalid selection; no preference changed.")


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


def configure(profile: str | None, connection: str | None) -> dict[str, str]:
    transport: Transport
    if profile is not None:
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
