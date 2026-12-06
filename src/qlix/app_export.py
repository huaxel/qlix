"""Export the visible frontend structure; not a backup or ownership claim."""

from __future__ import annotations

import argparse
import json
from typing import Any

from .artifacts import durable_bytes
from .dsl.runtime import ApplyError, capture_live, inspection_documents
from .engine.client import Document, EngineSession, QlikEngineError
from .manifest import load_manifest
from .policy import (
    READ,
    ResolvedTarget,
    TargetRequest,
    UnsupportedOperationError,
    direct_endpoint,
    open_broker_read_only,
    open_direct_session,
    resolve_target,
)
from .stoppable import StopRequested, run_stoppable


async def _variable_definitions(session: EngineSession, doc: Document) -> list[dict[str, Any]]:
    reply = await session.rpc(
        doc.handle,
        "GetVariables",
        [
            {
                "qType": "variable",
                "qShowReserved": False,
                "qShowConfig": False,
                "qShowSession": False,
            }
        ],
    )
    rows = reply.get("qList") if isinstance(reply, dict) else None
    if not isinstance(rows, list):
        raise ApplyError("Variable inventory is missing.")
    definitions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ApplyError("Invalid variable entry.")
        for flag in ("qIsConfig", "qIsReserved", "qIsScriptCreated"):
            if flag in row and not isinstance(row[flag], bool):
                raise ApplyError("Invalid variable classification.")
        if row.get("qIsConfig") or row.get("qIsReserved"):
            continue
        name, definition = row.get("qName"), row.get("qDefinition")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in definitions
            or not isinstance(definition, str)
        ):
            raise ApplyError("Variable definition missing or ambiguous.")
        definitions[name] = {"name": name, "definition": definition}
        if "qIsScriptCreated" in row:
            definitions[name]["scriptCreated"] = row["qIsScriptCreated"]
    return [definitions[name] for name in sorted(definitions)]


async def _bookmark_inventory(session: EngineSession, doc: Document) -> list[dict[str, Any]]:
    reply = await session.rpc(
        doc.handle, "GetBookmarks", [{"qTypes": ["bookmark"], "qIncludePatches": False}]
    )
    rows = reply.get("qList") if isinstance(reply, dict) else None
    if not isinstance(rows, list):
        raise ApplyError("Bookmark inventory is missing.")
    entries: dict[str, dict[str, Any]] = {}
    for row in rows:
        info = row.get("qInfo") if isinstance(row, dict) else None
        if not isinstance(info, dict) or info.get("qType") != "bookmark":
            raise ApplyError("Invalid bookmark inventory entry.")
        key = info.get("qId")
        if not isinstance(key, str) or not key.strip() or key in entries:
            raise ApplyError("Bookmark identity is missing or ambiguous.")
        meta = row.get("qMeta")
        title = meta.get("title") if isinstance(meta, dict) else None
        entries[key] = {"id": key, "title": title if isinstance(title, str) else None}
    return [entries[key] for key in sorted(entries)]


# Generic objects that store selection state or captured chart data. They are
# never exported as frontend structure; opt-in bookmark metadata is separate.
_STATE_OBJECT_TYPES = frozenset({"bookmark", "snapshot"})


def _drop_state_objects(snapshot: dict[str, Any]) -> int:
    objects = snapshot.get("objects")
    if not isinstance(objects, list):
        return 0
    kept = [
        item for item in objects if item["properties"]["qInfo"]["qType"] not in _STATE_OBJECT_TYPES
    ]
    if len(kept) == len(objects):
        return 0
    if kept:
        snapshot["objects"] = kept
    else:
        del snapshot["objects"]
    return len(objects) - len(kept)


def _project_frontend(
    state: dict[str, Any], app: str
) -> tuple[dict[str, Any], dict[str, Any], int]:
    snapshot, library = inspection_documents(state, app)
    excluded = _drop_state_objects(snapshot)
    # Nested state cannot simply be dropped: the parent can still reference it.
    nodes = [*snapshot["sheets"], *snapshot.get("objects", [])]
    while nodes:
        node = nodes.pop()
        if node["properties"]["qInfo"]["qType"] in _STATE_OBJECT_TYPES:
            raise ApplyError("Cannot export nested bookmark or snapshot objects safely.")
        nodes.extend(node.get("visualizations", ()))
        nodes.extend(node.get("children", ()))
    return snapshot, library, excluded


def _export_bundle(
    projection: tuple[dict[str, Any], dict[str, Any], int],
    app: str,
    endpoint: str,
    *,
    variables: list[dict[str, Any]] | None = None,
    bookmarks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    snapshot, library, excluded = projection
    omitted = ["dataRows", "loadScript"]
    if excluded:
        omitted.append("bookmarkAndSnapshotObjects")
    omitted.insert(0, "bookmarks" if bookmarks is None else "bookmarkSelections")
    if variables is None:
        omitted.append("variables")
    return {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": app, "endpoint": endpoint},
        "scope": {
            "visibility": "engine-visible-to-connected-identity",
            "publishedAndCommunityCoverage": "not_verified",
            "omitted": omitted,
            **(
                {"variableScope": "non-system, non-reserved, non-session definitions"}
                if variables is not None
                else {}
            ),
        },
        "snapshot": snapshot,
        "library": library,
        **({"variables": variables} if variables is not None else {}),
        **({"bookmarks": bookmarks} if bookmarks is not None else {}),
    }


async def broker_export(doc: Document, app: str, endpoint: str) -> dict[str, Any]:
    """Project inside the broker so selection and snapshot state stays local."""
    if doc.app_id != app:
        raise ValueError("Engine document does not match the export app UUID.")
    try:
        projection = _project_frontend(await capture_live(doc), app)
        return _export_bundle(projection, app, endpoint)
    except (ApplyError, ValueError):
        raise ValueError(
            "The Engine inventory is incomplete or inconsistent; no export written."
        ) from None
    except QlikEngineError:
        raise ValueError("The Engine refused the export; no export written.") from None


def validate_broker_export(reply: Any, app: str, endpoint: str) -> dict[str, Any]:
    if not (
        isinstance(reply, dict)
        and reply.keys() == {"kind", "schemaVersion", "target", "scope", "snapshot", "library"}
        and reply["kind"] == "qlix/frontend-export"
        and type(reply["schemaVersion"]) is int
        and reply["schemaVersion"] == 1
        and reply["target"] == {"appId": app, "endpoint": endpoint}
    ):
        raise ValueError("Invalid or misbound broker export reply; no export written.")
    snapshot, library, scope = reply["snapshot"], reply["library"], reply["scope"]
    if not (
        isinstance(snapshot, dict)
        and snapshot.get("appId") == app
        and isinstance(snapshot.get("sheets"), list)
        and isinstance(snapshot.get("inspectionConflicts", []), list)
        and isinstance(library, dict)
        and library.get("appId") == app
        and library.get("masterLibraryComplete") is True
        and isinstance(library.get("masters"), dict)
        and isinstance(scope, dict)
        and scope.keys() == {"visibility", "publishedAndCommunityCoverage", "omitted"}
        and scope["visibility"] == "engine-visible-to-connected-identity"
        and scope["publishedAndCommunityCoverage"] == "not_verified"
        and isinstance(scope["omitted"], list)
        and all(
            item in scope["omitted"]
            for item in ("bookmarks", "variables", "dataRows", "loadScript")
        )
    ):
        raise ValueError("Invalid or misbound broker export reply; no export written.")
    return reply


async def export_app(
    target: ResolvedTarget, *, include_variables: bool = False, include_bookmarks: bool = False
) -> dict[str, Any]:
    target.require_operation(READ)
    if target.transport == "sso":
        if include_variables or include_bookmarks:
            raise UnsupportedOperationError("Variable and bookmark inventories require direct PEM.")
        adapter = await open_broker_read_only(target)
        return await adapter.export_frontend()

    endpoint = direct_endpoint(target)
    app = str(target.app_id)
    async with open_direct_session(target, READ) as session:
        doc = await session.open_doc(app)
        projection = _project_frontend(await capture_live(doc), app)
        variables = await _variable_definitions(session, doc) if include_variables else None
        bookmarks = await _bookmark_inventory(session, doc) if include_bookmarks else None
    return _export_bundle(projection, app, endpoint, variables=variables, bookmarks=bookmarks)


def run(args: argparse.Namespace) -> dict[str, Any]:
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {args.output}")
    manifest = load_manifest(args.manifest)
    requested = manifest.targets.get(args.target)
    if requested is None:
        raise ValueError(f"Qlikfile has no target {args.target!r}.")
    target = resolve_target(
        TargetRequest(requested.name, requested.connection, requested.app),
        manifest_path=args.manifest,
    )
    try:
        bundle = run_stoppable(
            export_app(
                target,
                include_variables=args.include_variables,
                include_bookmarks=args.include_bookmarks,
            )
        )
    except ApplyError as exc:
        raise ValueError(
            f"The Engine inventory is incomplete or inconsistent; no export written: {exc}"
        ) from exc
    except QlikEngineError as exc:
        raise ValueError("The Engine refused the export; no export written.") from exc
    except StopRequested as exc:
        raise ValueError(str(exc)) from exc
    # Canonical key ordering without reordering arrays whose order may be meaningful.
    payload = (
        json.dumps(bundle, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    durable_bytes(args.output, payload.encode("utf-8"))
    return {
        "appId": str(target.app_id),
        "output": str(args.output),
        "scope": bundle["scope"],
        # An ownership conflict blocks app-wide planning, so surface it here
        # instead of leaving it buried in the snapshot until a plan is attempted.
        "inspectionConflicts": len(bundle["snapshot"].get("inspectionConflicts") or []),
    }
