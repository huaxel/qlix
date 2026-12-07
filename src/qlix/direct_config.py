"""Local TOML settings for explicitly selected direct Engine profiles."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DirectProfile:
    engine_url: str
    cert_dir: Path
    user_directory: str
    user_id: str
    connect_ip: str | None = None


_REQUIRED_KEYS = ("engine_url", "cert_dir", "user_directory", "user_id")


def direct_config_path() -> Path:
    xdg_root = os.getenv("XDG_CONFIG_HOME")
    root = Path(xdg_root) if xdg_root else Path.home() / ".config"
    if not root.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be an absolute path for qlix profiles.")
    return root / "qlix" / "config.toml"


def _direct_profiles(path: Path, *, optional: bool = False) -> dict[str, object]:
    try:
        with path.open("rb") as source:
            config = tomllib.load(source)
    except FileNotFoundError as exc:
        if optional:
            return {}
        raise ValueError(f"No qlix profile file at {path}.") from exc
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Invalid TOML in qlix profile file {path}.") from exc

    profiles = config.get("direct", {})
    if not isinstance(profiles, dict):
        raise ValueError("The direct section in qlix config must be a TOML table.")
    return profiles


def direct_profile_names() -> list[str]:
    return sorted(_direct_profiles(direct_config_path(), optional=True))


def load_direct_profile(name: str, *, path: Path | None = None) -> DirectProfile:
    path = path if path is not None else direct_config_path()
    profiles = _direct_profiles(path)
    if name not in profiles:
        raise ValueError(f"No direct profile {name!r} in {path}.")
    raw = profiles[name]
    if not isinstance(raw, dict):
        raise ValueError(f"Direct profile {name!r} must be a TOML table.")
    if raw.keys() - {*_REQUIRED_KEYS, "connect_ip"}:
        raise ValueError(f"Direct profile {name!r} contains unsupported keys.")
    for key in (*_REQUIRED_KEYS, "connect_ip"):
        if key == "connect_ip" and key not in raw:
            continue
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"Direct profile {name!r} requires a non-empty string for {key}.")
    cert_dir = Path(raw["cert_dir"]).expanduser()
    if not cert_dir.is_absolute():
        raise ValueError(f"Direct profile {name!r} requires an absolute cert_dir (or a ~/ path).")
    return DirectProfile(
        engine_url=raw["engine_url"],
        cert_dir=cert_dir,
        user_directory=raw["user_directory"],
        user_id=raw["user_id"],
        connect_ip=raw.get("connect_ip"),
    )
