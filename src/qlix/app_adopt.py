"""Bring existing app objects under Git management without changing the app.

Adoption is the equivalent of an infrastructure "import": the sheet YAML names
existing Qlik object IDs, and ``qlix app adopt`` checks each declared object
against the live app over a read-only connection. Only when every declared
object exists with the declared kind, parent, and properties does it write an
ownership baseline. Later plans use that baseline (``--baseline``) to update
those objects. Objects not declared in the YAML stay unmanaged.
"""

from __future__ import annotations

import argparse
from typing import Any

from .artifacts import durable_json
from .dsl.compiler import compile_spec
from .dsl.planner import (
    PlanningError,
    _parent,
    _snapshot_index,
    _target_index,
    matches_declared,
    ownership_baseline,
)
from .dsl.runtime import ApplyError, capture_live, inspection_documents
from .dsl.spec import FrontendSpec, parse_spec
from .engine.client import QlikEngineError
from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK
from .manifest import load_manifest
from .policy import READ, ResolvedTarget, TargetRequest, open_direct_session, resolve_target
from .stoppable import StopRequested, run_stoppable


def compare(
    spec: FrontendSpec, state: dict[str, Any], app_id: str
) -> tuple[list[dict[str, str]], dict[str, dict[str, Any]]]:
    """Return one row per declared ID and the live properties of matching IDs."""
    snapshot, library = inspection_documents(state, app_id)
    live_index, _ = _snapshot_index(snapshot, library, app_id)
    live_properties = {**state["objects"], **state["masters"]}
    rows: list[dict[str, str]] = []
    matched: dict[str, dict[str, Any]] = {}
    for key, want in sorted(_target_index(compile_spec(spec)).items()):
        live = live_index.get(key)
        if live is None:
            status = "missing"
        elif (live["kind"], live["sheetId"], _parent(live)) != (
            want["kind"],
            want["sheetId"],
            _parent(want),
        ):
            status = "different_parent"
        elif not matches_declared(want["properties"], live_properties[key]):
            status = "differs"
        else:
            status = "matches"
            matched[key] = live_properties[key]
        rows.append({"id": key, "kind": want["kind"], "status": status})
    return rows, matched


async def adopt(target: ResolvedTarget, spec: FrontendSpec) -> dict[str, Any]:
    target.require_operation(READ)
    app = str(target.app_id)
    async with open_direct_session(target, READ) as session:
        state = await capture_live(await session.open_doc(app))
    rows, matched = compare(spec, state, app)
    report: dict[str, Any] = {
        "kind": "qlix/app-adoption",
        "schemaVersion": 1,
        "appId": app,
        "objects": rows,
        "status": "adoptable" if len(matched) == len(rows) else "blocked",
    }
    if report["status"] == "adoptable":
        report["baseline"] = ownership_baseline(spec, app, matched)
    return report


def run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {args.output}")
    manifest = load_manifest(args.manifest)
    requested = manifest.targets.get(args.target)
    if requested is None:
        raise ValueError(f"Qlikfile has no target {args.target!r}.")
    if requested.app is None:
        raise ValueError("Adoption requires a target bound to an existing app UUID.")
    spec = parse_spec(requested.sheets.read_text(encoding="utf-8"))
    target = resolve_target(
        TargetRequest(requested.name, requested.connection, requested.app),
        manifest_path=args.manifest,
    )
    try:
        report = run_stoppable(adopt(target, spec))
    except (ApplyError, PlanningError) as exc:
        raise ValueError(f"The live inventory could not be compared: {exc}") from exc
    except QlikEngineError as exc:
        raise ValueError("The Engine refused the read; nothing adopted.") from exc
    except StopRequested as exc:
        raise ValueError(str(exc)) from exc
    summary = {key: report[key] for key in ("appId", "status", "objects")}
    if report["status"] != "adoptable":
        return summary | {"output": None}, EXIT_CHECK_FAILED
    durable_json(args.output, report["baseline"])
    return summary | {"output": str(args.output)}, EXIT_OK
