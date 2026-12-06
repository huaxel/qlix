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
    direct_endpoint,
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


async def export_app(
    target: ResolvedTarget, *, include_variables: bool = False, include_bookmarks: bool = False
) -> dict[str, Any]:
    target.require_operation(READ)
    endpoint = direct_endpoint(target)
    app = str(target.app_id)
    async with open_direct_session(target, READ) as session:
        doc = await session.open_doc(app)
        snapshot, library = inspection_documents(await capture_live(doc), app)
        excluded = _drop_state_objects(snapshot)
        variables = await _variable_definitions(session, doc) if include_variables else None
        bookmarks = await _bookmark_inventory(session, doc) if include_bookmarks else None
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
                if include_variables
                else {}
            ),
        },
        "snapshot": snapshot,
        "library": library,
        **({"variables": variables} if variables is not None else {}),
        **({"bookmarks": bookmarks} if bookmarks is not None else {}),
    }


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
