"""One-time local connection preference for read-only Engine access."""

import json
import os
import sys
from pathlib import Path
from typing import Literal

from .artifacts import durable_json
from .broker import checked_name
from .direct_config import direct_config_path, direct_profile_names, load_direct_profile

Transport = Literal["direct", "broker"]


def _path() -> Path:
    return direct_config_path().with_name("inventory.json")


def load_preference() -> tuple[Transport, str] | None:
    try:
        value = json.loads(_path().read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError("Invalid inventory preference; run qlix setup again.") from exc
    if isinstance(value, dict) and value.keys() == {"transport", "name"}:
        name = value["name"]
        if isinstance(name, str) and name.strip():
            if value["transport"] == "direct":
                return "direct", name
            if value["transport"] == "broker":
                return "broker", checked_name(name)
    raise ValueError("Invalid inventory preference; run qlix setup again.")


def broker_name(command: str, explicit: str | None) -> str:
    """Broker for a broker-only command; refuse instead of switching transport."""
    if explicit is not None:
        return explicit
    preference = load_preference()
    if preference is None:
        return os.getenv("QLIK_CONNECTION") or "default"
    transport, name = preference
    if transport == "direct":
        raise ValueError(
            f"{command} needs a browser broker, but the default connection is PEM profile "
            f"{name!r}. Pass --connection NAME."
        )
    return name


def describe() -> dict[str, str]:
    """Report the connection read-only commands will use, and where it came from."""
    preference = load_preference()
    if preference is not None:
        transport, name = preference
        source = "setup"
    elif os.getenv("QLIK_CONNECTION"):
        transport, name, source = "broker", os.environ["QLIK_CONNECTION"], "environment"
    else:
        transport, name, source = "broker", "default", "builtin"
    return {"source": source, "transport": transport, "name": name, "path": str(_path())}


def clear() -> dict[str, object]:
    """Remove the saved default; clearing an absent default succeeds."""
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


def configure(profile: str | None, connection: str | None) -> dict[str, str]:
    transport: Transport
    if profile is not None:
        transport, name = "direct", profile
    elif connection is not None:
        transport, name = "broker", connection
    else:
        transport, name = _prompt()
    if transport == "direct":
        load_direct_profile(name)
    else:
        checked_name(name)
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = {"transport": transport, "name": name}
    durable_json(path, result, replace=True)
    return result
