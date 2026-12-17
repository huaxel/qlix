"""Versioned, offline reference for the Engine's script functions.

The Engine answers ``GetFunctions`` with the function names, groups and
signatures it actually supports. qlix stores that answer in a small JSON file
so a linter or an agent can consult it without a connection, and records which
engine version produced it.

Nothing here contacts Qlik: :mod:`qlix.engine.functions` performs the read and
:func:`build_payload` shapes it for disk.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import get_close_matches
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from .artifacts import durable_bytes

SCHEMA_VERSION = 1
KIND = "qlix/function-reference"
DEFAULT_REFERENCE = "qlix-functions.json"
_MAX_CATALOGUE_BYTES = 8 * 1024 * 1024

_NAME = re.compile(r"^[^\s,()]{1,128}$")
_GROUP = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class ReferenceError(ValueError):
    """Raised when a function reference file is malformed or unreadable."""


@dataclass(frozen=True)
class FunctionEntry:
    """One function as the Engine described it."""

    name: str
    group: str
    signature: str


@dataclass(frozen=True)
class Arity:
    """Required and maximum argument counts parsed from a signature.

    ``maximum`` is ``None`` when the signature is variadic.
    """

    minimum: int
    maximum: int | None


@dataclass(frozen=True)
class Reference:
    """A loaded reference file."""

    engine_version: str | None
    synced_at: str
    functions: tuple[FunctionEntry, ...]
    capture_sha256: str | None = None
    file_sha256: str | None = None

    def find(self, name: str) -> FunctionEntry | None:
        wanted = name.strip().lower()
        for entry in self.functions:
            if entry.name.lower() == wanted:
                return entry
        return None

    def suggestions(self, name: str, *, limit: int = 5) -> list[FunctionEntry]:
        wanted = name.strip().lower()
        names = {entry.name.lower(): entry for entry in self.functions}
        matches = get_close_matches(wanted, list(names), n=limit, cutoff=0.6)
        return [names[match] for match in matches]


ReferenceSource = Literal["argument", "environment", "working_directory", "none"]


@dataclass(frozen=True)
class ReferenceLocation:
    """Where a command found its function reference, or that it found none."""

    path: Path | None
    source: ReferenceSource


def locate_reference(explicit: Path | None) -> ReferenceLocation:
    """Resolve the reference the same way for every offline caller.

    An explicit path or ``$QLIX_FUNCTIONS`` is returned even if it does not
    exist, so loading it fails loudly. Only the working-directory default is
    optional; when it is absent the source is ``none``.
    """
    if explicit is not None:
        return ReferenceLocation(explicit, "argument")
    configured = os.getenv("QLIX_FUNCTIONS")
    if configured:
        return ReferenceLocation(Path(configured), "environment")
    default = Path(DEFAULT_REFERENCE)
    if default.is_file():
        return ReferenceLocation(default, "working_directory")
    return ReferenceLocation(None, "none")


MISSING_REFERENCE = (
    "No function reference: pass --ref, set QLIX_FUNCTIONS, or run `qlix ref sync` "
    f"to write {DEFAULT_REFERENCE} in the working directory."
)


def _clean(value: object, field: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value.strip()):
        raise ReferenceError(f"Function reference contains an invalid {field}.")
    return value.strip()


def build_payload(
    functions: Iterable[Mapping[str, Any]],
    *,
    engine_version: str | None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Shape an Engine answer into the deterministic file qlix stores."""
    entries: dict[str, FunctionEntry] = {}
    for raw in functions:
        name = _clean(raw.get("name"), "name", _NAME)
        group = _clean(raw.get("group"), "group", _GROUP)
        signature = raw.get("signature")
        if not isinstance(signature, str) or not signature.strip():
            raise ReferenceError(f"Function {name!r} has no signature.")
        entry = FunctionEntry(name=name, group=group, signature=signature.strip())
        key = name.lower()
        if key in entries:
            raise ReferenceError(f"Function reference repeats {name!r}.")
        entries[key] = entry
    if not entries:
        raise ReferenceError("Function reference is empty.")
    if engine_version is not None:
        engine_version = engine_version.strip() or None
    ordered = [entries[key] for key in sorted(entries)]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "engineVersion": engine_version,
        "syncedAt": synced_at or datetime.now(UTC).replace(microsecond=0).isoformat(),
        "functionCount": len(ordered),
        "functions": [
            {"name": entry.name, "group": entry.group, "signature": entry.signature}
            for entry in ordered
        ],
    }


def import_engine_capture(path: Path, *, engine_version: str) -> dict[str, Any]:
    """Import GetFunctions from a saved RPC reply, without touching Qlik."""
    from .dsl.planner import PlanningError, decode_plan_json
    from .engine.client import QlikEngineError
    from .engine.functions import decode_script_functions

    if not engine_version.strip():
        raise ReferenceError("Provide the captured engine version with --engine-version.")
    if not path.is_file():
        raise ReferenceError("GetFunctions capture must be a local regular file.")
    with path.open("rb") as source:
        data = source.read(_MAX_CATALOGUE_BYTES + 1)
    if len(data) > _MAX_CATALOGUE_BYTES:
        raise ReferenceError("GetFunctions capture exceeds the metadata size limit.")
    try:
        value = decode_plan_json(data.decode("utf-8"), label="GetFunctions capture")
    except (UnicodeDecodeError, PlanningError) as exc:
        raise ReferenceError("GetFunctions capture is not strict UTF-8 JSON.") from exc
    if isinstance(value, dict) and any(key in value for key in ("jsonrpc", "result", "error")):
        if value.get("jsonrpc") != "2.0" or "error" in value or "result" not in value:
            raise ReferenceError("Expected a successful GetFunctions JSON-RPC response.")
        value = value["result"]
    try:
        functions = decode_script_functions(value)
    except QlikEngineError as exc:
        raise ReferenceError(str(exc)) from exc
    return {
        **build_payload(functions, engine_version=engine_version),
        "captureSha256": sha256(data).hexdigest(),
    }


def dump_payload(payload: Mapping[str, Any]) -> str:
    """Serialize deterministically so two syncs of one engine diff cleanly."""
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _load_reference_payload(path: Path) -> tuple[dict[str, Any], str]:
    from .dsl.planner import PlanningError, decode_plan_json

    if not path.is_file():
        raise ReferenceError(f"Cannot read function reference {path}: expected a regular file.")
    try:
        with path.open("rb") as source:
            data = source.read(_MAX_CATALOGUE_BYTES + 1)
    except OSError as exc:
        raise ReferenceError(f"Cannot read function reference {path}: {exc}") from exc
    if len(data) > _MAX_CATALOGUE_BYTES:
        raise ReferenceError(f"Function reference {path} exceeds the catalogue size limit.")
    try:
        value = decode_plan_json(data.decode("utf-8"), label="function reference")
    except (UnicodeDecodeError, PlanningError) as exc:
        raise ReferenceError(f"Function reference {path} is not strict UTF-8 JSON.") from exc
    if not isinstance(value, dict):
        raise ReferenceError(f"Function reference {path} must be a JSON object.")
    return value, sha256(data).hexdigest()


def load_reference(path: Path) -> Reference:
    """Load and validate a reference file without trusting its contents."""
    value, digest = _load_reference_payload(path)
    if (
        type(value.get("schemaVersion")) is not int
        or value["schemaVersion"] != SCHEMA_VERSION
        or value.get("kind") != KIND
    ):
        raise ReferenceError(f"{path} is not a qlix function reference.")
    raw = value.get("functions")
    if not isinstance(raw, list) or not raw:
        raise ReferenceError(f"Function reference {path} has no functions.")
    entries: list[FunctionEntry] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ReferenceError(f"Function reference {path} has an invalid entry.")
        name = _clean(item.get("name"), "name", _NAME)
        group = _clean(item.get("group"), "group", _GROUP)
        signature = item.get("signature")
        if not isinstance(signature, str) or not signature.strip():
            raise ReferenceError(f"Function {name!r} has no signature.")
        key = name.lower()
        if key in seen:
            raise ReferenceError(f"Function reference repeats {name!r}.")
        seen.add(key)
        entries.append(FunctionEntry(name=name, group=group, signature=signature.strip()))
    engine_version = value.get("engineVersion")
    if engine_version is not None and not isinstance(engine_version, str):
        raise ReferenceError(f"Function reference {path} has an invalid engine version.")
    synced_at = value.get("syncedAt")
    if not isinstance(synced_at, str) or not synced_at.strip():
        raise ReferenceError(f"Function reference {path} has no sync date.")
    count = value.get("functionCount")
    if count is not None and (type(count) is not int or count != len(entries)):
        raise ReferenceError(f"Function reference {path} has an inconsistent function count.")
    capture_sha256 = value.get("captureSha256")
    if capture_sha256 is not None and (
        not isinstance(capture_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", capture_sha256) is None
    ):
        raise ReferenceError(f"Function reference {path} has an invalid capture digest.")
    return Reference(
        engine_version=engine_version,
        synced_at=synced_at,
        functions=tuple(entries),
        capture_sha256=capture_sha256,
        file_sha256=digest,
    )


def write_reference(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a reference file atomically, refusing to clobber unrelated content."""
    if path.is_symlink():
        raise ReferenceError(f"Refusing to write through the symlink {path}.")
    replace = path.exists()
    if replace:
        try:
            load_reference(path)
        except ReferenceError as exc:
            raise FileExistsError(
                f"{path} exists and is not a qlix function reference; pass a new --output path"
            ) from exc
    durable_bytes(path, dump_payload(payload).encode("utf-8"), replace=replace)


# GetFunctions signatures are descriptive, not a grammar. Infer bounds only
# from a single call with named slots, optional groups and a variadic tail.
_SIGNATURE = re.compile(r"[\w#]+(?:\s+[\w#]+)*\s*\(([^()]*)\)\s*")
# Aggregations stack qualifiers, e.g. ``Sum ([DISTINCT][ALL][TOTAL] expr)``; none is an argument.
_SIGNATURE_MODIFIER = re.compile(r"(?:\[(?:TOTAL|DISTINCT|NODISTINCT|ALL)\]\s*)+(?=[A-Za-z_])")
_OPTIONAL_TAIL = re.compile(r"\s*,")
# A slot may carry one leading return-type word, e.g. ``InMonths (int n_months, ...)``.
_SIGNATURE_SLOT = re.compile(
    r"(?:(?:(?:int|num|str|dual|bool|any|json)\s+)?[A-Za-z_]\w*"
    r"(?:\s*=\s*(?:-?\d+(?:\.\d+)?|[A-Za-z_]\w*))?|\.\.\.)"
)


def _arguments(text: str) -> list[tuple[str, bool]] | None:
    """Split documented argument slots; return None on other notation."""
    parts: list[tuple[str, bool]] = []
    current: list[str] = []
    depth = 0
    slot_depth = 0
    closed = False
    for index, char in enumerate(text):
        if char == "[":
            if closed or (current and _OPTIONAL_TAIL.match(text, index + 1) is None):
                return None
            depth += 1
        elif char == "]":
            depth -= 1
            if depth < 0:
                return None
            if current:
                closed = True
        elif char == ",":
            parts.append(("".join(current).strip(), slot_depth > 0))
            current = []
            closed = False
        elif not char.isspace() or current:
            if not char.isspace():
                if closed:
                    return None
                if not current:
                    slot_depth = depth
            current.append(char)
    if depth:
        return None
    parts.append(("".join(current).strip(), slot_depth > 0))
    return parts


def parse_arity(signature: str) -> Arity | None:
    """Derive conservative bounds for a single recognizable Engine signature."""
    match = _SIGNATURE.fullmatch(signature.strip())
    if match is None:
        return None
    inner = match[1].strip()
    if not inner:
        return Arity(0, 0)
    slots = _arguments(_SIGNATURE_MODIFIER.sub("", inner))
    if slots is None or any(not _SIGNATURE_SLOT.fullmatch(slot) for slot, _ in slots):
        return None
    if any(slot == "..." for slot, _ in slots[:-1]):
        return None
    minimum = sum(not optional and slot != "..." for slot, optional in slots)
    return Arity(minimum, None if slots[-1][0] == "..." else len(slots))
