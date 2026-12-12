"""Private, opt-in local cache for read-only Qlik inventory metadata."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from .artifacts import durable_bytes

SCHEMA_VERSION = 1
_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    if base:
        root = Path(base)
        if not root.is_absolute():
            raise ValueError("XDG_CACHE_HOME must be an absolute path.")
    else:
        root = Path.home() / ".cache"
    return root / "qlix" / "metadata"


def _parse_ttl(raw: float | str, label: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{label} must be a non-negative number of seconds.") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite, non-negative number of seconds.")
    return value


def default_ttl() -> float:
    raw = os.environ.get("QLIX_CACHE_TTL", "").strip()
    if not raw:
        return 0.0
    return _parse_ttl(raw, "QLIX_CACHE_TTL")


def effective_ttl(flag: float | None, *, no_cache: bool = False) -> float:
    if no_cache:
        return 0.0
    if flag is not None:
        return _parse_ttl(flag, "--cache-ttl")
    return default_ttl()


def cache_key(parts: dict[str, Any]) -> str:
    payload = json.dumps(
        {"schemaVersion": SCHEMA_VERSION, **parts},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to use symlinked cache path: {path}")


def _verify_private_dir(path: Path) -> None:
    """Verify an existing directory is not a symlink, is owned by us, and is private."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Refusing to use symlinked cache path: {path}")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Cache path is not a directory: {path}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise ValueError(f"Refusing to use cache directory owned by another user: {path}")
    if info.st_mode & 0o077:
        raise ValueError(f"Refusing to use group/world-accessible cache directory: {path}")


def _ensure_private_cache_dir() -> Path:
    directory = cache_dir()
    qlix_root = directory.parent
    _check_not_symlink(qlix_root)
    qlix_root.parent.mkdir(parents=True, exist_ok=True)
    for target in (qlix_root, directory):
        _check_not_symlink(target)
        if target.exists():
            info = target.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Cache path is not a directory: {target}")
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                raise ValueError(f"Refusing to use cache directory owned by another user: {target}")
            if info.st_mode & 0o077:
                os.chmod(target, 0o700)
        else:
            target.mkdir(mode=0o700)
            os.chmod(target, 0o700)
        _verify_private_dir(target)
    return directory


def _entry_path(directory: Path, key: str) -> Path:
    if not _KEY_RE.fullmatch(key):
        raise ValueError("Cache key must be a 64-character lowercase hex digest.")
    return directory / f"{key}.json"


def read_entry(key: str, *, ttl: float, now: float | None = None) -> tuple[bool, Any]:
    if ttl <= 0:
        return False, None
    directory = cache_dir()
    if not directory.exists() and not directory.is_symlink():
        if directory.parent.is_symlink():
            raise ValueError(f"Refusing to use symlinked cache path: {directory.parent}")
        return False, None
    _verify_private_dir(directory.parent)
    _verify_private_dir(directory)
    path = _entry_path(directory, key)
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except OSError:
        return False, None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return False, None
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                return False, None
            if info.st_mode & 0o077:
                return False, None
            raw = stream.read()
    except OSError:
        return False, None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, None
    if not isinstance(payload, dict) or payload.get("schemaVersion") != SCHEMA_VERSION:
        return False, None
    stored_at = payload.get("storedAt")
    if (
        not isinstance(stored_at, int | float)
        or isinstance(stored_at, bool)
        or not math.isfinite(stored_at)
    ):
        return False, None
    if "data" not in payload:
        return False, None
    current = time.time() if now is None else now
    age = current - float(stored_at)
    if not (0 <= age <= ttl):
        return False, None
    return True, payload["data"]


def write_entry(key: str, data: Any, *, now: float | None = None) -> Path:
    directory = _ensure_private_cache_dir()
    path = _entry_path(directory, key)
    _check_not_symlink(path)
    envelope = {
        "schemaVersion": SCHEMA_VERSION,
        "storedAt": time.time() if now is None else now,
        "data": data,
    }
    raw = (json.dumps(envelope, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    durable_bytes(path, raw, replace=True)
    return path


def _iter_entries(directory: Path) -> list[Path]:
    _check_not_symlink(directory.parent)
    _check_not_symlink(directory)
    if not directory.exists():
        return []
    _verify_private_dir(directory.parent)
    _verify_private_dir(directory)
    return sorted(
        entry
        for entry in directory.iterdir()
        if entry.suffix == ".json" and not entry.is_symlink() and entry.is_file()
    )


def status() -> dict[str, Any]:
    directory = cache_dir()
    entries = _iter_entries(directory)
    count = 0
    total_bytes = 0
    for entry in entries:
        try:
            total_bytes += entry.lstat().st_size
            count += 1
        except FileNotFoundError:
            continue
    return {
        "path": str(directory),
        "exists": directory.exists(),
        "entries": count,
        "bytes": total_bytes,
        "defaultTtlSeconds": default_ttl(),
    }


def clean() -> dict[str, Any]:
    directory = cache_dir()
    entries = _iter_entries(directory)
    removed = 0
    removed_bytes = 0
    for entry in entries:
        try:
            size = entry.lstat().st_size
            entry.unlink()
        except FileNotFoundError:
            continue
        removed += 1
        removed_bytes += size
    return {
        "path": str(directory),
        "removedEntries": removed,
        "removedBytes": removed_bytes,
    }


def prune(max_age: float = 86400.0, *, now: float | None = None) -> dict[str, Any]:
    max_age = _parse_ttl(max_age, "--max-age")
    directory = cache_dir()
    entries = _iter_entries(directory)
    current = time.time() if now is None else now
    removed = 0
    removed_bytes = 0
    remaining = 0
    for entry in entries:
        keep = False
        try:
            payload = json.loads(entry.read_bytes().decode("utf-8"))
            stored_at = payload.get("storedAt") if isinstance(payload, dict) else None
            if (
                isinstance(payload, dict)
                and payload.get("schemaVersion") == SCHEMA_VERSION
                and isinstance(stored_at, int | float)
                and not isinstance(stored_at, bool)
                and math.isfinite(stored_at)
                and "data" in payload
            ):
                age = current - float(stored_at)
                keep = 0 <= age <= max_age
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            keep = False
        if keep:
            remaining += 1
        else:
            try:
                size = entry.lstat().st_size
                entry.unlink()
            except FileNotFoundError:
                continue
            removed += 1
            removed_bytes += size
    return {
        "path": str(directory),
        "maxAgeSeconds": max_age,
        "removedEntries": removed,
        "removedBytes": removed_bytes,
        "remainingEntries": remaining,
    }
