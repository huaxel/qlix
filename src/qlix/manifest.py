"""Load the versioned, tracked ``Qlikfile.toml`` manifest.

The manifest is the *intent* side of a target. It names a logical connection,
a tracked load script and the paired sheet YAML. It never carries a
certificate, an endpoint, or a capability grant: those belong to trusted local
or CI policy (see :mod:`qlix.policy`).

Only manifest content is validated here. File *content* (UTF-8 decoding, QVS
syntax, YAML compilation) is checked by ``qlix.appcheck`` so those problems are
reported as check failures rather than as loader errors.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

MANIFEST_FILENAME = "Qlikfile.toml"
SUPPORTED_MANIFEST_VERSION = 1

TARGET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CONNECTION_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")

_MANIFEST_KEYS = frozenset({"version", "targets"})
_TARGET_KEYS = frozenset({"connection", "script", "sheets", "app"})
_SCRIPT_SUFFIXES = (".qvs",)
_SHEET_SUFFIXES = (".yaml", ".yml")


class ManifestError(ValueError):
    """The tracked Qlikfile is malformed or references an invalid path."""


@dataclass(frozen=True)
class ManifestTarget:
    """One tracked target: a logical connection plus its tracked sources."""

    name: str
    connection: str
    script: Path
    sheets: Path
    app: str | None = None


@dataclass(frozen=True)
class Manifest:
    """A parsed Qlikfile with paths resolved next to the manifest."""

    path: Path
    version: int
    targets: dict[str, ManifestTarget]


def canonical_uuid(value: object, label: str) -> str:
    """Return the canonical lowercase text of a UUID, refusing other spellings.

    Identity pinning only works when the manifest and the policy spell the same
    UUID the same way, so non-canonical spellings are rejected instead of being
    silently normalised.
    """
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{label} must be a UUID string.")
    try:
        parsed = UUID(value)
    except ValueError:
        raise ManifestError(f"{label} is not a valid UUID.") from None
    if str(parsed) != value:
        raise ManifestError(f"{label} must use the canonical lowercase UUID {parsed}.")
    return value


def load_manifest(path: Path) -> Manifest:
    """Read and validate a Qlikfile; resolve its target paths next to it."""
    manifest_path = Path(path)
    if not manifest_path.exists():
        raise FileNotFoundError(f"No Qlikfile at {manifest_path}.")
    if not manifest_path.is_file():
        raise ManifestError(f"Qlikfile path is not a regular file: {manifest_path}.")
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ManifestError(f"Qlikfile {manifest_path} is not valid UTF-8.") from None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ManifestError(f"Invalid TOML in Qlikfile {manifest_path}.") from None

    unknown = set(data) - _MANIFEST_KEYS
    if unknown:
        raise ManifestError(
            f"Qlikfile {manifest_path} has unsupported top-level keys: "
            + ", ".join(sorted(unknown))
        )
    version = data.get("version")
    if type(version) is not int or version != SUPPORTED_MANIFEST_VERSION:
        raise ManifestError(
            f"Unsupported Qlikfile version {version!r}; expected {SUPPORTED_MANIFEST_VERSION}."
        )
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, dict) or not raw_targets:
        raise ManifestError("Qlikfile requires a non-empty [targets] table.")

    base = manifest_path.resolve().parent
    targets: dict[str, ManifestTarget] = {}
    for name, raw in raw_targets.items():
        if not isinstance(name, str) or TARGET_NAME_RE.fullmatch(name) is None:
            raise ManifestError(f"Invalid target name {name!r} in Qlikfile.")
        if not isinstance(raw, dict):
            raise ManifestError(f"Target {name!r} must be a TOML table.")
        unknown = set(raw) - _TARGET_KEYS
        if unknown:
            raise ManifestError(
                f"Target {name!r} has unsupported keys: " + ", ".join(sorted(unknown))
            )
        connection = _connection(raw.get("connection"), name)
        script = _target_path(
            base, raw.get("script"), key="script", suffixes=_SCRIPT_SUFFIXES, target=name
        )
        sheets = _target_path(
            base, raw.get("sheets"), key="sheets", suffixes=_SHEET_SUFFIXES, target=name
        )
        app = raw.get("app")
        if app is not None:
            app = canonical_uuid(app, f"Target {name!r} app")
        targets[name] = ManifestTarget(
            name=name, connection=connection, script=script, sheets=sheets, app=app
        )
    return Manifest(path=manifest_path, version=version, targets=targets)


def _connection(value: object, target: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ManifestError(f"Target {target!r} requires a non-empty string for connection.")
    if _CONNECTION_NAME_RE.fullmatch(value) is None:
        raise ManifestError(f"Target {target!r} connection name is invalid.")
    return value


def _target_path(
    base: Path,
    value: object,
    *,
    key: str,
    suffixes: tuple[str, ...],
    target: str,
) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"Target {target!r} requires a non-empty string for {key}.")
    if value != value.strip():
        raise ManifestError(f"Target {target!r} {key} must not have surrounding whitespace.")
    relative = Path(value)
    if relative.is_absolute():
        raise ManifestError(f"Target {target!r} {key} must be relative to the Qlikfile.")
    resolved = (base / relative).resolve()
    if not resolved.is_relative_to(base):
        raise ManifestError(f"Target {target!r} {key} must stay inside the Qlikfile directory.")
    if resolved.suffix.lower() not in suffixes:
        expected = " or ".join(suffixes)
        raise ManifestError(f"Target {target!r} {key} must be a {expected} file.")
    if not resolved.is_file():
        raise ManifestError(f"Target {target!r} {key} is missing: {value}.")
    return resolved
