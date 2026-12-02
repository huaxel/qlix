"""Prepare private QVS candidates offline from reviewed literal changes."""

from hashlib import sha256
from pathlib import Path
from typing import Any

from .artifacts import durable_bytes
from .dsl.planner import PlanningError, load_plan_json


def patch_script(source: str, changes: object) -> tuple[str, int]:
    """Resolve every fragment against the original text; refuse ambiguous or overlapping edits."""
    if not isinstance(changes, list) or not changes:
        raise ValueError("Manifest must contain a nonempty changes array.")
    spans: list[tuple[int, int, str]] = []
    for index, change in enumerate(changes, start=1):
        if not isinstance(change, dict):
            raise ValueError(f"Change {index}: expected an object.")
        name, before, after = (change.get(key) for key in ("name", "before", "after"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Change {index}: expected a nonempty name.")
        if not isinstance(before, str) or not before or not isinstance(after, str):
            raise ValueError(f"Change {index}: expected nonempty before and string after.")
        start = source.find(before)
        if start < 0 or source.find(before, start + 1) >= 0:
            raise ValueError(f"Change {index}: expected exactly one original fragment.")
        spans.append((start, start + len(before), after))
    result: list[str] = []
    cursor = 0
    for start, end, after in sorted(spans):
        if start < cursor:
            raise ValueError("Original fragments overlap; refusing ambiguous edits.")
        result.extend((source[cursor:start], after))
        cursor = end
    result.append(source[cursor:])
    return "".join(result), len(spans)


def prepare(source: Path, manifest: Path, output: Path) -> dict[str, Any]:
    original = source.read_bytes()
    try:
        spec = load_plan_json(manifest)
    except PlanningError:
        raise ValueError("Patch manifest is not a strict JSON object.") from None
    candidate, count = patch_script(original.decode("utf-8"), spec.get("changes"))
    payload = candidate.encode("utf-8")
    durable_bytes(output, payload)
    return {
        "output": str(output),
        "changes": count,
        "sourceSha256": sha256(original).hexdigest(),
        "candidateSha256": sha256(payload).hexdigest(),
    }
