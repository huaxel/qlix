"""Offline CLI views of a compiled frontend specification."""

import json
from pathlib import Path

from .artifacts import durable_bytes
from .dsl.compiler import compile_spec
from .dsl.spec import FrontendSpec, parse_spec


def _summary(spec: FrontendSpec) -> str:
    lines = [
        f"App: {spec.app} (schema v{spec.version})",
        f"Masters: {len(spec.dimensions)} dimensions, {len(spec.measures)} measures",
    ]
    for key, sheet in spec.resolved_sheets():
        objects = sheet.resolved_objects()
        lines.append(f"Sheet {key} ({len(objects)} objects, grid {sheet.grid[0]}x{sheet.grid[1]}):")
        parents = sheet.container_parents()
        for object_key, obj in objects:
            if obj.position is None:
                placement = f"in={parents[object_key]}"
            else:
                placement = "pos=[" + ",".join(str(value) for value in obj.position) + "]"
            lines.append(
                f"  {object_key:24s} {obj.type:15s} {placement} "
                f"dims={len(obj.resolved_dimensions())} meas={len(obj.resolved_measures())}  "
                f"{obj.title or ''}"
            )
    return "\n".join(lines) + "\n"


def compile_frontend(
    source: Path, *, check: bool, summary: bool, output: Path | None, indent: int
) -> str:
    if check and output is not None:
        raise ValueError("--check cannot be combined with --output.")
    spec = parse_spec(source)
    compiled = compile_spec(spec)
    if check:
        return ""
    overview = _summary(spec) if summary else ""
    if summary and output is None:
        return overview
    payload = json.dumps(compiled, indent=indent, ensure_ascii=False, allow_nan=False) + "\n"
    if output is not None:
        durable_bytes(output, payload.encode("utf-8"))
        return overview
    return payload
