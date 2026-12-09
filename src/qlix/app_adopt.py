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
from collections.abc import Callable
from typing import Any

from .artifacts import durable_json
from .dsl.compiler import compile_spec
from .dsl.planner import (
    PlanningError,
    _parent,
    _snapshot_index,
    _target_index,
    canonical_json,
    matches_declared_preserving_atomic_lists,
    ownership_baseline,
    preserve_unmanaged_cells,
    unmanaged_sheet_ids,
    without_generated_ids,
)
from .dsl.runtime import ApplyError, EngineDocument, capture_live, inspection_documents
from .dsl.spec import FrontendSpec, ValidationError, parse_spec
from .engine.client import QlikEngineError, QlikSessionLimitError
from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK
from .manifest import load_manifest
from .policy import (
    READ,
    ResolvedTarget,
    TargetRequest,
    open_broker_read_only,
    open_direct_session,
    resolve_target,
)
from .progress import Progress
from .stoppable import StopRequested, run_stoppable


def compare(
    spec: FrontendSpec, state: dict[str, Any], app_id: str
) -> tuple[list[dict[str, str]], dict[str, dict[str, Any]]]:
    """Return one row per declared ID and the live properties of matching IDs."""
    snapshot, library = inspection_documents(state, app_id)
    live_index, _ = _snapshot_index(snapshot, library, app_id)
    live_properties = {**state["objects"], **state["masters"]}
    unmanaged_ids = unmanaged_sheet_ids(spec)
    rows: list[dict[str, str]] = []
    matched: dict[str, dict[str, Any]] = {}
    for key, want in sorted(_target_index(compile_spec(spec)).items()):
        live = live_index.get(key)
        expected = want["properties"]
        if want["kind"] == "sheet" and live is not None:
            expected = preserve_unmanaged_cells(
                expected, live_properties[key], unmanaged_ids.get(key, set())
            )
        # The sheet projection follows its cells; only the Engine graph proves parentage.
        if live is None:
            status = "missing"
        elif (live["kind"], live["sheetId"], state["parents"].get(key)) != (
            want["kind"],
            want["sheetId"],
            _parent(want),
        ):
            status = "different_parent"
        elif not matches_declared_preserving_atomic_lists(
            without_generated_ids(expected), live_properties[key]
        ):
            status = "differs"
        else:
            status = "matches"
            matched[key] = live_properties[key]
        rows.append({"id": key, "kind": want["kind"], "status": status})
    return rows, matched


def _unmanaged_report(spec: FrontendSpec, state: dict[str, Any]) -> list[dict[str, str]]:
    """Report IDs as present only when directly parented by their declared sheet."""
    live = state["objects"]
    parents = state["parents"]
    rows: list[dict[str, str]] = []
    for sheet_id, ids in sorted(unmanaged_sheet_ids(spec).items()):
        for object_id in sorted(ids):
            rows.append(
                {
                    "id": object_id,
                    "sheetId": sheet_id,
                    "status": (
                        "present"
                        if object_id in live and parents.get(object_id) == sheet_id
                        else "missing"
                    ),
                }
            )
    return rows


def _adoption_report(spec: FrontendSpec, state: dict[str, Any], app: str) -> dict[str, Any]:
    rows, matched = compare(spec, state, app)
    unmanaged = _unmanaged_report(spec, state)
    adoptable = len(matched) == len(rows) and all(row["status"] == "present" for row in unmanaged)
    report: dict[str, Any] = {
        "kind": "qlix/app-adoption",
        "schemaVersion": 1,
        "appId": app,
        "objects": rows,
        "unmanaged": unmanaged,
        "status": "adoptable" if adoptable else "blocked",
    }
    if report["status"] == "adoptable":
        report["baseline"] = ownership_baseline(spec, app, matched, strict_arrays=True)
    return report


def parse_broker_adoption_spec(value: object) -> FrontendSpec:
    if not isinstance(value, dict):
        raise ValueError("App adoption requires a specification object.")
    try:
        return parse_spec(value)
    except ValidationError:
        raise ValueError("Invalid app adoption specification.") from None


async def broker_adopt(
    doc: EngineDocument, app: str, endpoint: str, spec: FrontendSpec
) -> dict[str, Any]:
    if doc.app_id != app:
        raise ValueError("Engine document does not match the adoption app UUID.")
    try:
        report = _adoption_report(spec, await capture_live(doc), app)
    except (ApplyError, PlanningError, ValueError):
        raise ValueError("The Engine inventory could not be compared; nothing adopted.") from None
    except QlikSessionLimitError:
        raise QlikSessionLimitError("Session limit during adoption; nothing adopted.") from None
    except QlikEngineError:
        raise ValueError("The Engine refused the read; nothing adopted.") from None
    return {"endpoint": endpoint, "adoption": report}


def validate_broker_adoption(
    reply: Any, app: str, endpoint: str, spec: FrontendSpec
) -> dict[str, Any]:
    error = "Invalid or misbound broker adoption reply; nothing adopted."
    if not (
        isinstance(reply, dict)
        and reply.keys() == {"endpoint", "adoption"}
        and reply["endpoint"] == endpoint
        and isinstance(report := reply["adoption"], dict)
        and report.get("kind") == "qlix/app-adoption"
        and type(report.get("schemaVersion")) is int
        and report["schemaVersion"] == 1
        and report.get("appId") == app
        and isinstance(rows := report.get("objects"), list)
    ):
        raise ValueError(error)
    expected = sorted(_target_index(compile_spec(spec)).items())
    if len(rows) != len(expected):
        raise ValueError(error)
    for row, (key, entity) in zip(rows, expected, strict=True):
        if not (
            isinstance(row, dict)
            and row.keys() == {"id", "kind", "status"}
            and row["id"] == key
            and row["kind"] == entity["kind"]
            and row["status"] in ("matches", "differs", "different_parent", "missing")
        ):
            raise ValueError(error)
    if "unmanaged" not in report:
        raise ValueError(error)
    unmanaged_rows = report["unmanaged"]
    if not isinstance(unmanaged_rows, list):
        raise ValueError(error)
    expected_unmanaged = sorted(
        (sheet_id, object_id)
        for sheet_id, ids in unmanaged_sheet_ids(spec).items()
        for object_id in ids
    )
    if len(unmanaged_rows) != len(expected_unmanaged):
        raise ValueError(error)
    for row, (sheet_id, object_id) in zip(unmanaged_rows, expected_unmanaged, strict=True):
        if not (
            isinstance(row, dict)
            and row.keys() == {"id", "sheetId", "status"}
            and row["id"] == object_id
            and row["sheetId"] == sheet_id
            and row["status"] in ("present", "missing")
        ):
            raise ValueError(error)
    adoptable = all(row["status"] == "matches" for row in rows) and all(
        row["status"] == "present" for row in unmanaged_rows
    )
    keys = {"kind", "schemaVersion", "appId", "objects", "unmanaged", "status"}
    if adoptable:
        keys.add("baseline")
    if report.keys() != keys or report["status"] != ("adoptable" if adoptable else "blocked"):
        raise ValueError(error)
    if adoptable:
        baseline = report["baseline"]
        if not isinstance(baseline, dict) or not isinstance(
            observed := baseline.get("observedProperties"), dict
        ):
            raise ValueError(error)
        try:
            verified = ownership_baseline(spec, app, observed, strict_arrays=True)
            if canonical_json(baseline) != canonical_json(verified):
                raise ValueError(error)
        except PlanningError:
            raise ValueError(error) from None
    return report


async def adopt(
    target: ResolvedTarget, spec: FrontendSpec, *, progress: Callable[[str], None] = lambda _: None
) -> dict[str, Any]:
    target.require_operation(READ)
    app = str(target.app_id)
    if target.transport == "sso":
        progress("Requesting read-only comparison from the SSO broker")
        adapter = await open_broker_read_only(target)
        return await adapter.adopt_frontend(spec)

    progress("Opening the app for read-only comparison")
    async with open_direct_session(target, READ) as session:
        state = await capture_live(await session.open_doc(app), progress=progress)
    progress("Comparing declared entities with the live inventory")
    return _adoption_report(spec, state, app)


def run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {args.output}")
    progress = Progress(args.progress)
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
        report = run_stoppable(adopt(target, spec, progress=progress))
    except (ApplyError, PlanningError) as exc:
        raise ValueError(f"The live inventory could not be compared: {exc}") from exc
    except QlikEngineError as exc:
        raise ValueError("The Engine refused the read; nothing adopted.") from exc
    except StopRequested as exc:
        raise ValueError(str(exc)) from exc
    summary = {key: report[key] for key in ("appId", "status", "objects", "unmanaged")}
    if report["status"] != "adoptable":
        unmatched = sum(row["status"] != "matches" for row in report["objects"])
        missing = sum(row["status"] != "present" for row in report["unmanaged"])
        progress(
            f"Adoption blocked: {unmatched} unmatched declared, {missing} missing unmanaged; no baseline written"
        )
        return summary | {"output": None}, EXIT_CHECK_FAILED
    durable_json(args.output, report["baseline"])
    progress(
        f"Ownership baseline written: {len(report['objects'])} matched, {len(report['unmanaged'])} left unmanaged"
    )
    return summary | {"output": str(args.output)}, EXIT_OK
