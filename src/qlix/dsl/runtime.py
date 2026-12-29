"""Guarded Qlik execution using an injected Engine document, never auto-approved.

No transactional/rollback guarantee: journal every attempted mutation before it,
verify after it, and require operator recovery if any step fails.
"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any, Protocol

from ..engine.session_objects import LayoutHandle, read_session_layout
from .compiler import compile_spec
from .planner import (
    PlanningError,
    _cell_type_matches,
    _resolve_baseline,
    _snapshot_index,
    _target_index,
    canonical_json,
    matches_declared,
    matches_reviewed_write,
    ownership_baseline,
    plan_frontend,
    preserve_unmanaged_cells,
    reference_conflicts,
    unmanaged_sheet_ids,
)
from .spec import FrontendSpec, parse_spec


class ApplyError(PlanningError):
    """A reviewed precondition or live verification failed."""


class PreflightError(ApplyError):
    """A pre-write failure with a fixed, broker-safe reason and local detail.

    ``str()`` carries both for local callers; brokers must expose only ``public_reason``.
    """

    def __init__(self, public_reason: str, detail: ApplyError) -> None:
        super().__init__(f"{public_reason} Detail: {detail}")
        self.public_reason = public_reason


def _changed_paths(before: Any, after: Any, *, limit: int = 20) -> tuple[list[str], bool]:
    """Return bounded structural paths for a mismatch without exposing values."""
    paths: list[str] = []
    truncated = False

    def visit(left: Any, right: Any, path: str) -> None:
        nonlocal truncated
        if len(paths) >= limit:
            truncated = True
            return
        if type(left) is not type(right):
            paths.append(path or "/")
        elif isinstance(left, dict):
            for key in sorted(set(left) | set(right)):
                child_path = f"{path}/{str(key).replace('~', '~0').replace('/', '~1')}"
                if key not in left or key not in right:
                    paths.append(child_path)
                else:
                    visit(left[key], right[key], child_path)
                if len(paths) >= limit:
                    truncated = True
                    return
        elif isinstance(left, list):
            if len(left) != len(right):
                paths.append(f"{path}/length" if path else "/length")
            for index, (left_item, right_item) in enumerate(zip(left, right)):
                visit(left_item, right_item, f"{path}/{index}")
                if len(paths) >= limit:
                    truncated = True
                    return
        elif left != right:
            paths.append(path or "/")

    visit(before, after, "")
    return paths, truncated


def _shape_at_path(value: Any, path: str) -> str:
    missing = object()
    current: Any = value
    if path != "/":
        for segment in path.lstrip("/").split("/"):
            segment = segment.replace("~1", "/").replace("~0", "~")
            if isinstance(current, dict):
                current = current.get(segment, missing)
            elif isinstance(current, list):
                if segment == "length":
                    current = len(current)
                elif segment.isdigit() and int(segment) < len(current):
                    current = current[int(segment)]
                else:
                    current = missing
            else:
                current = missing
            if current is missing:
                break
    if current is missing:
        return "missing"
    if isinstance(current, dict):
        return f"dict[{len(current)} keys]"
    if isinstance(current, list):
        return f"list[{len(current)} items]"
    if current is None:
        return "null"
    if isinstance(current, bool):
        return "boolean"
    if isinstance(current, str):
        return "string"
    if isinstance(current, (int, float)):
        return "number"
    return type(current).__name__


def _raise_state_drift(reason: str, expected: Any, actual: Any) -> None:
    paths, truncated = _changed_paths(expected, actual)
    detail = (
        ", ".join(
            f"{path} (expected {_shape_at_path(expected, path)}, "
            f"actual {_shape_at_path(actual, path)})"
            for path in paths
        )
        if paths
        else "<unclassified difference>"
    )
    if truncated:
        detail += ", …"
    raise ApplyError(f"{reason} Changed paths: {detail}.")


class Handle(Protocol):
    async def get_properties(self) -> dict[str, Any]: ...
    async def set_properties(self, properties: Mapping[str, Any]) -> None: ...
    async def get_child_infos(self) -> list[dict[str, Any]]: ...
    async def get_layout(self) -> dict[str, Any]: ...
    async def resolved_id(self) -> str: ...
    async def create_child(
        self,
        properties: Mapping[str, Any],
        parent_properties: Mapping[str, Any] | None = None,
    ) -> str: ...


class EngineDocument(Protocol):
    app_id: str

    async def list_objects(self) -> list[dict[str, Any]]: ...
    async def list_master_ids(self) -> dict[str, list[str]]: ...
    async def get_object(self, object_id: str) -> Handle: ...
    async def get_measure(self, measure_id: str) -> Handle: ...
    async def get_dimension(self, dimension_id: str) -> Handle: ...
    async def create_session_object(self, properties: Mapping[str, Any]) -> LayoutHandle: ...
    async def destroy_session_object(self, handle: Any) -> None: ...
    async def create_object(self, properties: Mapping[str, Any]) -> Handle: ...
    async def create_library_dimension(self, properties: Mapping[str, Any]) -> str: ...
    async def create_library_measure(self, properties: Mapping[str, Any]) -> str: ...
    async def destroy_object(self, object_id: str) -> Any: ...
    async def do_save(self) -> None: ...


def _info(value: Any) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise ApplyError("Engine inventory entry is not an object.")
    key, kind = value.get("qId"), value.get("qType")
    if not isinstance(key, str) or not key or not isinstance(kind, str) or not kind:
        raise ApplyError("Engine inventory omitted an ID or type.")
    return key, kind


async def _walk_object_graph(
    doc: EngineDocument, expected: dict[str, str], progress: Callable[[str], None] | None = None
) -> tuple[dict[str, Any], dict[str, list[str]], dict[str, str]]:
    """Walk the persistent generic inventory depth-first, returning its graph.

    ``expected`` is extended in place with every discovered child, so the caller
    sees the complete inventory after the walk.
    """
    pending = list(expected)
    objects: dict[str, Any] = {}
    children: dict[str, list[str]] = {}
    parents: dict[str, str] = {}
    while pending:
        if len(expected) > 10000:
            raise ApplyError("Generic inventory exceeds the 10,000-object guard.")
        key = pending.pop()
        if key in objects:
            continue
        handle = await doc.get_object(key)
        props = await handle.get_properties()
        if not isinstance(props, dict) or _info(props.get("qInfo")) != (key, expected[key]):
            raise ApplyError(f"Generic properties disagree with inventory: {key}.")
        objects[key] = props
        infos = await handle.get_child_infos()
        if not isinstance(infos, list):
            raise ApplyError(f"Missing child inventory: {key}.")
        child_ids: list[str] = []
        for info in infos:
            child, kind = _info(info)
            if child in child_ids or (child in parents and parents[child] != key):
                raise ApplyError(f"Duplicate or multi-parent child: {child}.")
            if child in expected and expected[child] != kind:
                raise ApplyError(f"Inconsistent child type: {child}.")
            parents[child] = key
            expected[child] = kind
            child_ids.append(child)
            pending.append(child)
        children[key] = sorted(child_ids)
        if progress is not None and len(objects) % 25 == 0:
            progress(f"Read {len(objects)} frontend objects ({len(expected)} discovered so far)")
    return objects, children, parents


def _require_acyclic_parents(parents: dict[str, str]) -> None:
    """Refuse an Engine child graph that contains a cycle."""
    for key in parents:
        chain: set[str] = set()
        node = key
        while node in parents:
            if node in chain:
                raise ApplyError("Cycle in Engine child graph.")
            chain.add(node)
            node = parents[node]


async def _read_master_inventory(doc: EngineDocument, objects: dict[str, Any]) -> dict[str, Any]:
    """Read every master dimension and measure, refusing a duplicate or cross-kind ID.

    Master visualizations (``masterobject``) are persistent generics already read by
    the object walk; when the Engine lists them, each must be in that walk as such.
    """
    masters: dict[str, Any] = {}
    inventory = await doc.list_master_ids()
    if not isinstance(inventory, dict) or not (
        {"dimension", "measure"} <= set(inventory) <= {"dimension", "measure", "masterobject"}
    ):
        raise ApplyError("Incomplete master inventory.")
    master_objects = inventory.get("masterobject", [])
    if not isinstance(master_objects, list):
        raise ApplyError("Invalid master inventory.")
    for key in master_objects:
        props = objects.get(key) if isinstance(key, str) else None
        info = props.get("qInfo") if isinstance(props, dict) else None
        if not isinstance(info, dict) or (info.get("qId"), info.get("qType")) != (
            key,
            "masterobject",
        ):
            raise ApplyError(f"Master object outside the persistent inventory: {key}.")
    for kind in ("dimension", "measure"):
        ids = inventory[kind]
        if not isinstance(ids, list):
            raise ApplyError("Invalid master inventory.")
        for key in ids:
            if not isinstance(key, str) or not key or key in masters or key in objects:
                raise ApplyError("Duplicate, invalid, or cross-kind master ID.")
            handle = await _handle(doc, kind, key)
            props = await handle.get_properties()
            if not isinstance(props, dict) or _info(props.get("qInfo")) != (key, kind):
                raise ApplyError(f"Master properties disagree with inventory: {key}.")
            masters[key] = props
    return masters


def _require_library_references(objects: dict[str, Any], masters: dict[str, Any]) -> None:
    """Refuse a library reference the master inventory omits or misclassifies.

    A master visualization (``masterobject``) is a template: its hypercube keeps
    short local placeholders (``d1``, ``m17``) that resolve inside the template,
    not against the app-level master inventory. Qlik renders such a saved object
    while the app-level lists do not contain those ids, so validating them would
    refuse ordinary published apps.
    """
    for key, props in objects.items():
        info = props.get("qInfo")
        if isinstance(info, dict) and info.get("qType") == "masterobject":
            continue
        listing = props.get("qListObjectDef")
        if listing is not None:
            if not isinstance(listing, dict):
                raise ApplyError(f"Invalid list object definition: {key}.")
            ref = listing.get("qLibraryId")
            if ref not in (None, "") and (
                not isinstance(ref, str)
                or ref not in masters
                or masters[ref]["qInfo"]["qType"] != "dimension"
            ):
                raise ApplyError(
                    f"Master inventory omits or misclassifies a list dimension: {key}."
                )
        cube = props.get("qHyperCubeDef")
        if cube is None:
            continue
        if not isinstance(cube, dict):
            raise ApplyError(f"Invalid hypercube definition: {key}.")
        for group, kind in (("qDimensions", "dimension"), ("qMeasures", "measure")):
            entries = cube.get(group, [])
            if not isinstance(entries, list):
                raise ApplyError(f"Invalid library references: {key}.")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ApplyError(f"Invalid library reference entry: {key}.")
                ref = entry.get("qLibraryId")
                if ref is None or ref == "":
                    continue
                if (
                    not isinstance(ref, str)
                    or ref not in masters
                    or masters[ref]["qInfo"]["qType"] != kind
                ):
                    raise ApplyError(
                        f"Master inventory omits or misclassifies a referenced {kind}: {key}."
                    )


async def _read_model_fields(doc: EngineDocument) -> list[str]:
    """Read the session field inventory; no hypercube page is requested."""
    field_list = await doc.create_session_object(
        {
            "qInfo": {"qType": "QlikCtlFieldInventory"},
            "qFieldListDef": {
                "qShowSystem": False,
                "qShowHidden": True,
                "qShowSemantic": True,
                "qShowSrcTables": True,
                "qShowDerivedFields": True,
                "qShowImplicit": True,
                "qShowExplicit": True,
                "qShowNumeric": True,
            },
        }
    )
    field_layout = await read_session_layout(field_list, doc.destroy_session_object)
    field_items = (field_layout.get("qFieldList") or {}).get("qItems")
    if not isinstance(field_items, list):
        raise ApplyError("Incomplete model field inventory.")
    model_fields = []
    for item in field_items:
        if not isinstance(item, dict):
            raise ApplyError("Invalid model field inventory entry.")
        name = item.get("qName")
        if not isinstance(name, str) or not name:
            raise ApplyError("Model field inventory omitted a field name.")
        model_fields.append(name)
    if len(model_fields) != len(set(model_fields)):
        raise ApplyError("Duplicate field in model field inventory.")
    return model_fields


async def capture_live(
    doc: EngineDocument, *, progress: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """Read all persistent generics, recursively hidden children, and Engine masters.

    Never stores GetLayout hypercube pages or requests GetHyperCubeData.
    """
    roots = await doc.list_objects()
    if not isinstance(roots, list):
        raise ApplyError("Missing persistent object inventory.")
    expected: dict[str, str] = {}
    for item in roots:
        key, kind = _info(item.get("qInfo") if isinstance(item, dict) else None)
        if key in expected:
            raise ApplyError(f"Duplicate generic inventory ID: {key}.")
        expected[key] = kind
    if progress is not None:
        progress(f"Reading frontend objects ({len(expected)} initially listed)")
    objects, children, parents = await _walk_object_graph(doc, expected, progress)
    _require_acyclic_parents(parents)
    if progress is not None:
        progress(f"Read {len(objects)} frontend objects; checking the library and fields")
    masters = await _read_master_inventory(doc, objects)
    _require_library_references(objects, masters)
    model_fields = await _read_model_fields(doc)
    state = {
        "objects": objects,
        "masters": masters,
        "children": children,
        "parents": parents,
        "modelFields": sorted(model_fields),
    }
    canonical_json(state)
    return state


def _library_view(state: dict[str, Any], app_id: str) -> dict[str, Any]:
    """The complete library already enumerated by capture_live, without another RPC."""
    return {
        "appId": app_id,
        "masterLibraryComplete": True,
        "masters": {
            key: {"type": props["qInfo"]["qType"], "properties": props}
            for key, props in sorted(state["masters"].items())
        },
    }


def inspection_documents(
    state: dict[str, Any], app_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Project a captured state into app/full-library snapshots without more sessions."""
    canonical_json(state)
    sheets = []
    ownership_conflicts: list[dict[str, Any]] = []
    conflict_by_object: dict[str, dict[str, Any]] = {}
    declared_cells = {
        cell.get("name")
        for props in state["objects"].values()
        if props["qInfo"]["qType"] == "sheet"
        for cell in props.get("cells", [])
        if isinstance(cell, dict) and isinstance(cell.get("name"), str)
    }

    def descendants(parent: str, depth: int = 0) -> list[dict[str, Any]]:
        if depth > 100:
            raise ApplyError("Nested inspection depth exceeds 100 levels.")
        result = []
        for child in state["children"].get(parent, []):
            # Sheet cells are projected from the sheet's declared cell list below.
            # If Engine reports a different parent, the conflict record and full
            # state preserve that fact without duplicating the object in the app view.
            if child in declared_cells:
                continue
            if child not in state["objects"] or state["parents"].get(child) != parent:
                raise ApplyError("Inspection child graph is inconsistent.")
            props = state["objects"][child]
            item = {
                "id": child,
                "type": props["qInfo"]["qType"],
                "parentId": parent,
                "properties": copy.deepcopy(props),
            }
            nested = descendants(child, depth + 1)
            if nested:
                item["children"] = nested
            result.append(item)
        return result

    for key, props in sorted(state["objects"].items()):
        if props["qInfo"]["qType"] != "sheet":
            continue
        if key in state["parents"]:
            raise ApplyError("Nested sheet objects are not supported for inspection.")
        cells = props.get("cells")
        if not isinstance(cells, list):
            raise ApplyError(f"Sheet has no valid cells inventory: {key}.")
        visualizations = []
        for cell in cells:
            if (
                not isinstance(cell, dict)
                or not isinstance(cell.get("name"), str)
                or cell["name"] not in state["objects"]
            ):
                raise ApplyError(f"Sheet refers to a missing visualization: {key}.")
            actual_parent = state["parents"].get(cell["name"])
            if actual_parent != key:
                conflict = conflict_by_object.setdefault(
                    cell["name"],
                    {"objectId": cell["name"], "declaredCellSheetId": key},
                )
                conflict["observedEngineParentId"] = actual_parent
            observed_type = state["objects"][cell["name"]]["qInfo"]["qType"]
            declared_type = cell.get("type")
            if not (
                isinstance(declared_type, str)
                and (
                    _cell_type_matches(declared_type, observed_type)
                    or (
                        declared_type == "auto-chart"
                        and state["objects"][cell["name"]].get("visualization") == observed_type
                    )
                )
            ):
                conflict = conflict_by_object.setdefault(
                    cell["name"],
                    {"objectId": cell["name"], "declaredCellSheetId": key},
                )
                conflict["declaredCellType"] = declared_type
                conflict["observedEngineType"] = observed_type
            item = {
                "id": cell["name"],
                "type": cell.get("type"),
                "properties": copy.deepcopy(state["objects"][cell["name"]]),
            }
            nested = descendants(cell["name"])
            if nested:
                item["children"] = nested
            visualizations.append(item)
        metadata = props.get("qMetaDef", {})
        if not isinstance(metadata, dict):
            raise ApplyError(f"Sheet metadata is not an object: {key}.")
        sheet = {
            "id": key,
            "title": metadata.get("title", ""),
            "description": metadata.get("description", ""),
            "properties": copy.deepcopy(props),
            "visualizations": visualizations,
        }
        cell_ids = {cell["name"] for cell in cells}
        hidden = [child for child in descendants(key) if child["id"] not in cell_ids]
        if hidden:
            sheet["children"] = hidden
        sheets.append(sheet)
    library = copy.deepcopy(_library_view(state, app_id))
    library_objects = [
        {"id": key, **copy.deepcopy(item)} for key, item in library["masters"].items()
    ]
    snapshot = {
        "appId": app_id,
        "sheets": sheets,
        "libraryObjects": library_objects,
        "modelFields": copy.deepcopy(state["modelFields"]),
    }
    ownership_conflicts = list(conflict_by_object.values())
    if ownership_conflicts:
        snapshot["inspectionConflicts"] = ownership_conflicts
    orphans = []
    for key, props in sorted(state["objects"].items()):
        if key in state["parents"] or props["qInfo"]["qType"] == "sheet":
            continue
        item = {"id": key, "properties": copy.deepcopy(props)}
        nested = descendants(key)
        if nested:
            item["children"] = nested
        orphans.append(item)
    if orphans:
        snapshot["objects"] = orphans
    _snapshot_index(snapshot, library, app_id, ownership_conflicts)
    return snapshot, library


async def _handle(doc: EngineDocument, kind: str, key: str) -> Handle:
    if kind == "dimension":
        return await doc.get_dimension(key)
    if kind == "measure":
        return await doc.get_measure(key)
    return await doc.get_object(key)


def _references(value: Any, path: str = "") -> set[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            child_path = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key == "qLibraryId" and isinstance(item, str) and item:
                result.add((child_path, item))
            result |= _references(item, child_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            result |= _references(item, path + "/" + str(index))
    return result


def _require_reviewed_fields(state: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """Refuse to apply against a snapshot without a complete model field inventory."""
    reviewed_fields = snapshot.get("modelFields")
    if not isinstance(reviewed_fields, list) or any(
        not isinstance(field, str) or not field for field in reviewed_fields
    ):
        raise ApplyError("Reviewed snapshot has no valid complete model field inventory.")
    if state.get("modelFields") != reviewed_fields:
        raise ApplyError("Live model field inventory differs from the reviewed snapshot.")


def _require_live_matches_snapshot(
    state: dict[str, Any],
    live: dict[str, Any],
    snapshot: dict[str, Any],
    library: dict[str, Any] | None,
    app_id: str,
) -> None:
    """Refuse to apply when live properties or parents drifted from the reviewed snapshot."""
    expected, _ = _snapshot_index(
        snapshot, library, app_id, snapshot.get("inspectionConflicts", [])
    )
    for key, entity in expected.items():
        if key not in live or canonical_json(entity["properties"]) != canonical_json(live[key]):
            raise ApplyError(f"Live properties drifted from reviewed snapshot: {key}.")
        if entity["kind"] == "object" and state["parents"].get(key) != entity.get(
            "parentId", entity["sheetId"]
        ):
            raise ApplyError(f"Live parent drifted from reviewed snapshot: {key}.")


def _require_sheet_inventory(state: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """Refuse to apply when the live sheet inventory differs from the reviewed snapshot."""
    sheets = {key for key, props in state["objects"].items() if props["qInfo"]["qType"] == "sheet"}
    if sheets != {sheet["id"] for sheet in snapshot["sheets"]}:
        raise ApplyError("Live sheet inventory differs from reviewed snapshot.")


def _owned_baseline_index(baseline: dict[str, Any] | None) -> dict[str, Any]:
    """Index the previously applied spec, overlaying its observed properties.

    Returns ``{}`` when there is no baseline to compare against.
    """
    owned = {}
    if baseline is not None:
        owned = _target_index(compile_spec(parse_spec(baseline["spec"])))
        for key, props in baseline.get("observedProperties", {}).items():
            owned[key]["properties"] = props
    return owned


def _require_managed_references(
    live: dict[str, Any], owned: dict[str, Any], changed_masters: set[str]
) -> None:
    """Refuse a master change that would move an unmanaged reference."""
    for key, props in live.items():
        declared_refs = _references(owned[key]["properties"]) if key in owned else set()
        if any(ref in changed_masters for _, ref in _references(props) - declared_refs):
            raise ApplyError(f"Master change would affect an unmanaged reference: {key}.")


def _object_subtree(state: dict[str, Any], root: str) -> set[str]:
    """Return a root object and every descendant currently reported beneath it."""
    seen = {root}
    pending = [root]
    while pending:
        parent = pending.pop()
        for child in state["children"].get(parent, []):
            if child not in seen:
                seen.add(child)
                pending.append(child)
    return seen


def _require_plan_applies(
    state: dict[str, Any], plan: dict[str, Any], live: dict[str, Any], owned: dict[str, Any]
) -> None:
    """Refuse any plan entity that cannot be applied to the live app as stated."""
    for entity in plan["entities"]:
        key, kind, action = entity["id"], entity["kind"], entity["action"]
        if action == "create" and key in live:
            raise ApplyError(f"Created ID already exists in live global inventory: {key}.")
        if action != "create" and key not in live:
            raise ApplyError(f"Managed live object is missing: {key}.")
        if action == "retire":
            descendants = entity.get("descendants")
            if (
                kind != "sheet"
                or entity.get("sheetId") is not None
                or not isinstance(descendants, list)
                or any(not isinstance(item, str) or not item for item in descendants)
            ):
                raise ApplyError(f"Retirement plan entity is malformed: {key}.")
            if _object_subtree(state, key) != {key, *descendants}:
                raise ApplyError(f"Retired sheet subtree differs from reviewed plan: {key}.")
        if kind == "sheet" and key in live:
            direct = state["children"][key]
            cells = [cell["name"] for cell in live[key]["cells"]]
            if sorted(cells) != direct:
                raise ApplyError(f"Target sheet has hidden/non-cell children: {key}.")
        if kind == "object" and key in live:
            parent = entity.get("parentId", entity["sheetId"])
            expected_children = sorted(
                k
                for k, e in owned.items()
                if e["kind"] == "object" and e.get("parentId", e["sheetId"]) == key
            )
            if state["parents"].get(key) != parent or state["children"][key] != expected_children:
                raise ApplyError(f"Managed chart has unexpected parent/children: {key}.")
        if (
            action == "update"
            and live[key]["qInfo"]["qType"] != entity["properties"]["qInfo"]["qType"]
        ):
            raise ApplyError("Changing an existing Engine object type is not supported by apply.")


def _preflight(
    state: dict[str, Any],
    spec: FrontendSpec,
    plan: dict[str, Any],
    snapshot: dict[str, Any],
    library: dict[str, Any] | None,
    baseline: dict[str, Any] | None,
    app_id: str,
) -> None:
    _require_reviewed_fields(state, snapshot)
    # A missing offline library can defer a mirror check, never waive it for live apply.
    if reference_conflicts(spec, _library_view(state, app_id)):
        raise ApplyError("Referenced library definitions differ from the declared mirrors.")
    live = {**state["objects"], **state["masters"]}
    _require_live_matches_snapshot(state, live, snapshot, library, app_id)
    _require_sheet_inventory(state, snapshot)
    owned = _owned_baseline_index(baseline)
    changed_masters = {
        e["id"]
        for e in plan["entities"]
        if e["kind"] in {"measure", "dimension"} and e["action"] in {"create", "update"}
    }
    _require_managed_references(live, owned, changed_masters)
    _require_plan_applies(state, plan, live, owned)


async def _verify_layout(doc: EngineDocument, entity: dict[str, Any], expected_type: str) -> None:
    handle = await _handle(doc, entity["kind"], entity["id"])
    layout = await handle.get_layout()
    if not isinstance(layout, dict) or _info(layout.get("qInfo")) != (entity["id"], expected_type):
        raise ApplyError(f"Engine layout identity differs: {entity['id']}.")

    # Deliberately inspect metadata only; never store qDataPages/resolved taxpayer values.
    def check(value: Any) -> None:
        if isinstance(value, dict):
            error = value.get("qError")
            if isinstance(error, dict) and error.get("qErrorCode", 0) != 0:
                raise ApplyError(f"Engine layout reports an error: {entity['id']}.")
            for key, item in value.items():
                if key not in {"qDataPages", "qPivotDataPages", "qStackedDataPages"}:
                    check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(layout)


async def _bind_entity_write(
    doc: EngineDocument,
    kind: str,
    key: str,
    props: dict[str, Any],
    state: dict[str, Any],
    indexed: dict[str, Any],
    *,
    create: bool,
    parent: str | None,
) -> tuple[Callable[[], Awaitable[str | None]], dict[str, Any] | None]:
    """Resolve handles and child cell edits without issuing the mutation."""
    if not create:
        handle = await _handle(doc, kind, key)
        return partial(handle.set_properties, props), None
    if kind == "dimension":
        return partial(doc.create_library_dimension, props), None
    if kind == "measure":
        return partial(doc.create_library_measure, props), None
    if kind == "sheet":

        async def create_sheet() -> str:
            return await (await doc.create_object(props)).resolved_id()

        return create_sheet, None
    if kind != "object" or parent is None:
        raise ApplyError("Child creation requires a reviewed parent.")
    parent_properties = None
    parent_props = state["objects"].get(parent)
    if parent_props and parent_props.get("qInfo", {}).get("qType") == "sheet":
        parent_properties = copy.deepcopy(parent_props)
        cells = parent_properties.get("cells")
        planned_cells = indexed[parent]["properties"].get("cells")
        if not isinstance(cells, list) or not isinstance(planned_cells, list):
            raise ApplyError(f"Sheet cell properties are unavailable: {parent}.")
        additions = [cell for cell in planned_cells if cell.get("name") == key]
        if len(additions) != 1 or any(cell.get("name") == key for cell in cells):
            raise ApplyError(f"Expected one new sheet cell for child: {key}.")
        parent_properties["cells"] = [*cells, copy.deepcopy(additions[0])]
    handle = await doc.get_object(parent)
    return partial(handle.create_child, props, parent_properties), parent_properties


def _object_inventory_codes(roots: object) -> dict[str, str]:
    if not isinstance(roots, list):
        raise ApplyError("Missing persistent object inventory.")
    codes: dict[str, str] = {}
    for item in roots:
        if not isinstance(item, dict):
            raise ApplyError("Invalid generic inventory entry.")
        key, kind = _info(item.get("qInfo"))
        if key in codes:
            raise ApplyError(f"Duplicate generic inventory ID: {key}.")
        codes[key] = kind
    return codes


def _master_inventory_ids(inventory: object) -> dict[str, list[str]]:
    if not isinstance(inventory, dict) or not (
        {"dimension", "measure"} <= set(inventory) <= {"dimension", "measure", "masterobject"}
    ):
        raise ApplyError("Incomplete master inventory.")
    result: dict[str, list[str]] = {}
    for kind in ("dimension", "measure"):
        ids = inventory[kind]
        if (
            not isinstance(ids, list)
            or any(not isinstance(item, str) or not item for item in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ApplyError("Invalid master inventory.")
        result[kind] = sorted(ids)
    return result


def _expected_object_codes(
    state: dict[str, Any], create_key: str | None = None, create_type: str | None = None
) -> dict[str, str]:
    codes = {name: props["qInfo"]["qType"] for name, props in state["objects"].items()}
    if create_key is not None and create_type is not None:
        codes[create_key] = create_type
    return codes


def _expected_master_ids(
    state: dict[str, Any], create_key: str | None = None, create_type: str | None = None
) -> dict[str, list[str]]:
    result = {
        master_kind: sorted(
            name
            for name, props in state["masters"].items()
            if props["qInfo"]["qType"] == master_kind
        )
        for master_kind in ("dimension", "measure")
    }
    if create_key is not None and create_type in {"dimension", "measure"}:
        result[create_type] = sorted({*result[create_type], create_key})
    return result


async def _verify_live_state(
    doc: EngineDocument,
    state: dict[str, Any],
    *,
    kind: str,
    key: str,
    create: bool,
    parent: str | None,
    include_metadata: bool = False,
) -> None:
    """Verify drift cheaply before a mutation without re-reading every object.

    The full object graph was captured once at preflight. Before each write we
    check the inventory, masters, model fields, and any existing object this
    write can overwrite. The full capture before save still checks every
    unrelated property and child edge.
    """
    actual_codes = _object_inventory_codes(await doc.list_objects())
    expected_codes = _expected_object_codes(state)
    if actual_codes != expected_codes:
        synthetic: dict[str, Any] = {}
        for name, object_type in actual_codes.items():
            props = state["objects"].get(name)
            if props is not None and props["qInfo"]["qType"] == object_type:
                synthetic[name] = props
            else:
                synthetic[name] = {"qInfo": {"qId": name, "qType": object_type}}
        _raise_state_drift(
            "Live state changed between reviewed mutations.",
            state,
            {**state, "objects": synthetic},
        )
    if include_metadata:
        actual_masters = _master_inventory_ids(await doc.list_master_ids())
        expected_masters = _expected_master_ids(state)
        if actual_masters != expected_masters:
            synthetic_masters: dict[str, Any] = {}
            for master_kind, ids in actual_masters.items():
                for master_id in ids:
                    props = state["masters"].get(master_id)
                    if props is not None and props["qInfo"]["qType"] == master_kind:
                        synthetic_masters[master_id] = props
                    else:
                        synthetic_masters[master_id] = {
                            "qInfo": {"qId": master_id, "qType": master_kind}
                        }
            _raise_state_drift(
                "Live state changed between reviewed mutations.",
                state,
                {**state, "masters": synthetic_masters},
            )
        fields = await _read_model_fields(doc)
        if sorted(fields) != state["modelFields"]:
            _raise_state_drift(
                "Model field inventory changed during frontend mutation.",
                state,
                {**state, "modelFields": sorted(fields)},
            )
    group = "masters" if kind in {"dimension", "measure"} else "objects"
    if not create:
        expected = state[group].get(key)
        if expected is None:
            raise ApplyError(f"Managed live object is missing: {key}.")
        actual = await (await _handle(doc, kind, key)).get_properties()
        if not isinstance(actual, dict) or canonical_json(actual) != canonical_json(expected):
            synthetic_group = dict(state[group])
            if isinstance(actual, dict):
                synthetic_group[key] = actual
            else:
                synthetic_group.pop(key, None)
            _raise_state_drift(
                "Live state changed between reviewed mutations.",
                state,
                {**state, group: synthetic_group},
            )
    if parent is not None and parent in state["objects"]:
        parent_actual = await (await _handle(doc, "object", parent)).get_properties()
        if not isinstance(parent_actual, dict) or canonical_json(parent_actual) != canonical_json(
            state["objects"][parent]
        ):
            synthetic_objects = dict(state["objects"])
            if isinstance(parent_actual, dict):
                synthetic_objects[parent] = parent_actual
            else:
                synthetic_objects.pop(parent, None)
            _raise_state_drift(
                "Live state changed between reviewed mutations.",
                state,
                {**state, "objects": synthetic_objects},
            )


async def _verify_entity_transition(
    doc: EngineDocument,
    state: dict[str, Any],
    *,
    kind: str,
    key: str,
    desired: dict[str, Any],
    create: bool,
    parent: str | None,
    parent_properties: dict[str, Any] | None,
    reviewed_before: dict[str, Any] | None,
) -> dict[str, Any]:
    """Read back only the touched object and graph, returning the updated state."""
    group = "masters" if kind in {"dimension", "measure"} else "objects"
    handle = await _handle(doc, kind, key)
    actual = await handle.get_properties()
    expected_type = desired["qInfo"]["qType"]
    if not isinstance(actual, dict) or _info(actual.get("qInfo")) != (key, expected_type):
        raise ApplyError(f"Engine layout identity differs: {key}.")
    if not matches_reviewed_write(desired, actual, before=reviewed_before):
        raise ApplyError(f"Engine did not retain intended properties: {key}.")
    fields = await _read_model_fields(doc)
    if sorted(fields) != state["modelFields"]:
        raise ApplyError("Model field inventory changed during frontend mutation.")
    actual_codes = _object_inventory_codes(await doc.list_objects())
    if actual_codes != _expected_object_codes(
        state,
        key if create and kind in {"sheet", "object"} else None,
        expected_type if create and kind in {"sheet", "object"} else None,
    ):
        raise ApplyError("Global inventory changed during mutation.")
    if kind in {"dimension", "measure"}:
        actual_masters = _master_inventory_ids(await doc.list_master_ids())
        if actual_masters != _expected_master_ids(
            state,
            key if create else None,
            expected_type if create else None,
        ):
            raise ApplyError("Global inventory changed during mutation.")
    parent_actual = None
    if parent_properties is not None and parent is not None:
        parent_actual = await (await _handle(doc, "object", parent)).get_properties()
        if not isinstance(parent_actual, dict) or not matches_declared(
            parent_properties, parent_actual
        ):
            raise ApplyError(f"Engine did not retain intended parent properties: {parent}.")
    expected_children = copy.deepcopy(state["children"])
    if create and group == "objects":
        expected_children[key] = []
        if parent is not None:
            expected_children[parent] = sorted(expected_children.get(parent, []) + [key])
    if kind in {"sheet", "object"}:
        infos = await handle.get_child_infos()
        if not isinstance(infos, list):
            raise ApplyError("Missing child inventory.")
        child_ids = sorted(_info(info)[0] for info in infos)
        if child_ids != expected_children.get(key, []):
            raise ApplyError("Live child graph changed unexpectedly during mutation.")
        if parent_properties is not None and parent is not None:
            parent_infos = await (await _handle(doc, "object", parent)).get_child_infos()
            if not isinstance(parent_infos, list):
                raise ApplyError("Missing child inventory.")
            parent_child_ids = sorted(_info(info)[0] for info in parent_infos)
            if parent_child_ids != expected_children.get(parent, []):
                raise ApplyError("Live child graph changed unexpectedly during mutation.")
    new_state: dict[str, Any] = {
        "objects": dict(state["objects"]),
        "masters": dict(state["masters"]),
        "children": {name: list(items) for name, items in state["children"].items()},
        "parents": dict(state["parents"]),
        "modelFields": list(state["modelFields"]),
    }
    new_state[group][key] = copy.deepcopy(actual)
    if parent_actual is not None and parent is not None:
        new_state["objects"][parent] = copy.deepcopy(parent_actual)
    if create and group == "objects":
        new_state["children"][key] = []
        if parent is not None:
            new_state["parents"][key] = parent
            new_state["children"][parent] = sorted(new_state["children"].get(parent, []) + [key])
    return new_state


async def _apply_scheduled_entity(
    doc: EngineDocument,
    entity: dict[str, Any],
    final_sheet: bool,
    state: dict[str, Any],
    indexed: dict[str, Any],
    record: dict[str, Any],
    checkpoint: Callable[[dict[str, Any]], None],
    verify_target: Callable[[], Awaitable[None]] | None,
) -> dict[str, Any]:
    """Apply one planned entity and return the verified live state.

    Entities that need no write (an existing sheet's cell pass, or a second
    operation already matching the declared properties) return the state
    unchanged.
    """
    key, kind = entity["id"], entity["kind"]
    group = "masters" if kind in {"dimension", "measure"} else "objects"
    reviewed_before = record["backup"][group].get(key)
    parent = entity.get("parentId", entity["sheetId"])
    create = entity["action"] == "create" and key not in {
        **state["objects"],
        **state["masters"],
    }
    if kind == "sheet" and not final_sheet and not create:
        return state
    props = copy.deepcopy(entity["properties"])
    if kind == "sheet" and create:
        props["cells"] = []
    # A second sheet operation installs its final cells; duplicate final writes are no-ops.
    if not create and matches_reviewed_write(props, state[group][key], before=reviewed_before):
        return state
    await _verify_live_state(
        doc,
        state,
        kind=kind,
        key=key,
        create=create,
        parent=parent,
    )
    attempt = {
        "id": key,
        "kind": kind,
        "action": "create" if create else "update",
        "status": "attempted",
    }
    record["attempts"].append(attempt)
    record["status"] = "mutating"
    try:
        checkpoint(copy.deepcopy(record))
        await _verify_live_state(
            doc,
            state,
            kind=kind,
            key=key,
            create=create,
            parent=parent,
            include_metadata=True,
        )
        write, parent_properties = await _bind_entity_write(
            doc, kind, key, props, state, indexed, create=create, parent=parent
        )
        if verify_target is not None:
            await verify_target()
    except BaseException:
        # The failure checkpoint can distinguish a refused intent from a lost reply.
        attempt["status"] = "not-sent"
        raise
    actual_id = await write()
    if create:
        attempt["actualId"] = actual_id
        checkpoint(copy.deepcopy(record))
        if actual_id != key:
            raise ApplyError(f"Engine substituted a requested stable ID: {key}.")
    new_state = await _verify_entity_transition(
        doc,
        state,
        kind=kind,
        key=key,
        desired=props,
        create=create,
        parent=parent,
        parent_properties=parent_properties,
        reviewed_before=reviewed_before,
    )
    attempt["status"] = "verified"
    checkpoint(copy.deepcopy(record))
    return new_state


def _check_retire_transition(
    before: dict[str, Any], after: dict[str, Any], sheet_id: str, retired: set[str]
) -> None:
    """Require an exact retire transition: only the reviewed subtree disappeared."""
    if after["modelFields"] != before["modelFields"]:
        raise ApplyError("Model field inventory changed during retirement.")
    expected_objects = set(before["objects"]) - retired
    if set(after["objects"]) != expected_objects:
        raise ApplyError(f"Retired sheet inventory differs from reviewed plan: {sheet_id}.")
    if canonical_json(before["masters"]) != canonical_json(after["masters"]):
        raise ApplyError(f"Unrelated master inventory changed during retirement: {sheet_id}.")
    for key in expected_objects:
        if canonical_json(before["objects"][key]) != canonical_json(after["objects"][key]):
            raise ApplyError(f"Unrelated live properties changed during retirement: {key}.")
    remaining = expected_objects
    if set(after["parents"]) - remaining or set(after["children"]) - remaining:
        raise ApplyError(f"Live graph retains retired objects unexpectedly: {sheet_id}.")
    before_parents = {k: v for k, v in before["parents"].items() if k in remaining}
    if after["parents"] != before_parents:
        raise ApplyError(f"Live parent graph changed unexpectedly during retirement: {sheet_id}.")
    before_children = {
        key: sorted(child for child in before["children"].get(key, []) if child in remaining)
        for key in remaining
    }
    after_children = {key: sorted(after["children"].get(key, [])) for key in remaining}
    if after_children != before_children:
        raise ApplyError(f"Live child graph changed unexpectedly during retirement: {sheet_id}.")
    if retired & (set(after["objects"]) | set(after["masters"])):
        raise ApplyError(f"Engine did not remove every retired object: {sheet_id}.")


def _depth_under(parents: dict[str, str], key: str, sheet_id: str) -> int:
    depth = 0
    node = key
    while node != sheet_id:
        parent = parents.get(node)
        if parent is None:
            raise ApplyError(f"Retired object is not beneath its sheet: {key}.")
        node = parent
        depth += 1
    return depth


async def _apply_retire_entity(
    doc: EngineDocument,
    entity: dict[str, Any],
    state: dict[str, Any],
    record: dict[str, Any],
    checkpoint: Callable[[dict[str, Any]], None],
    verify_target: Callable[[], Awaitable[None]] | None,
) -> dict[str, Any]:
    """Destroy one reviewed sheet and its reviewed descendants, verifying removal."""
    key = entity["id"]
    descendants = list(entity.get("descendants", []))
    retired = {key, *descendants}
    if _object_subtree(state, key) != retired:
        raise ApplyError(f"Retired sheet subtree differs from reviewed plan: {key}.")
    ordered = sorted(
        descendants, key=lambda item: (-_depth_under(state["parents"], item, key), item)
    ) + [key]
    fresh = await capture_live(doc)
    if canonical_json(fresh) != canonical_json(state):
        _raise_state_drift("Live state changed between reviewed mutations.", state, fresh)
    attempt = {
        "id": key,
        "kind": "sheet",
        "action": "retire",
        "status": "attempted",
        "targets": [],
    }
    record["attempts"].append(attempt)
    record["status"] = "mutating"
    try:
        checkpoint(copy.deepcopy(record))
        for target in ordered:
            attempt["targets"].append(target)
            checkpoint(copy.deepcopy(record))
            if verify_target is not None:
                await verify_target()
            await doc.destroy_object(target)
    except BaseException:
        if not attempt["targets"]:
            attempt["status"] = "not-sent"
        raise
    after = await capture_live(doc)
    _check_retire_transition(state, after, key, retired)
    attempt["status"] = "verified"
    checkpoint(copy.deepcopy(record))
    return after


def _unmanaged_descendants(state: dict[str, Any], roots: set[str]) -> set[str]:
    """Extend declared-unmanaged IDs with their live descendants.

    The Engine state carries the parent map, so a nested child of an unmanaged object
    (a filter pane's listbox) is expected without being declared separately.
    """
    closure = set(roots)
    changed = True
    while changed:
        changed = False
        for key, parent in state["parents"].items():
            if key not in closure and parent in closure:
                closure.add(key)
                changed = True
    return closure


async def _require_final_target(
    doc: EngineDocument,
    state: dict[str, Any],
    declared: dict[str, Any],
    entities: list[dict[str, Any]],
    spec: FrontendSpec,
) -> None:
    """Refuse a final target whose child graph or properties differ from the plan.

    A sheet that declares unmanaged objects legitimately keeps live children and cells
    the specification never describes. Those are expected exactly where the spec says
    so; anything else is still refused.
    """
    live = {**state["objects"], **state["masters"]}
    unmanaged = unmanaged_sheet_ids(spec)
    retired = {entity["id"] for entity in entities if entity["action"] == "retire"}
    if retired & set(live):
        raise ApplyError("Retired sheet objects are still present in the final target.")
    for key, entity in declared.items():
        if entity["kind"] in {"sheet", "object"}:
            expected_children = {
                k
                for k, e in declared.items()
                if e["kind"] == "object" and e.get("parentId", e["sheetId"]) == key
            }
            allowed_unmanaged = (
                _unmanaged_descendants(state, unmanaged.get(key, set()))
                if entity["kind"] == "sheet"
                else set()
            )
            live_children = set(state["children"][key])
            unexpected = live_children - expected_children - allowed_unmanaged
            if unexpected or not expected_children <= live_children:
                raise ApplyError(f"Final target child graph differs: {key}.")
            if entity["kind"] == "sheet":
                # Preserved cells and Engine-owned geometry are part of the expected
                # target, not a difference.
                declared[key]["properties"] = preserve_unmanaged_cells(
                    declared[key]["properties"], live[key], unmanaged.get(key, set())
                )
    for entity in entities:
        if entity["action"] == "retire":
            continue
        if not matches_declared(declared[entity["id"]]["properties"], live[entity["id"]]):
            raise ApplyError(f"Final target properties differ: {entity['id']}.")
        await _verify_layout(doc, entity, declared[entity["id"]]["properties"]["qInfo"]["qType"])


def require_live_supported(spec: FrontendSpec) -> None:
    """Refuse offline-only declarations before opening or using an Engine session."""
    types = {obj.type for sheet in spec.sheets.values() for obj in sheet.objects.values()}
    if "map" in types:
        raise ApplyError(
            "Maps are offline-only: live apply requires native layer and network acceptance."
        )
    if "date_picker" in types:
        raise ApplyError(
            "Date picker is offline-only: live apply requires date-tag, cardinality, and span checks."
        )


async def apply_frontend(
    doc: EngineDocument,
    spec: FrontendSpec,
    snapshot: dict[str, Any],
    *,
    app_id: str,
    reviewed_plan: dict[str, Any],
    confirm_plan: str,
    checkpoint: Callable[[dict[str, Any]], None],
    baseline: dict[str, Any] | None = None,
    library_snapshot: dict[str, Any] | None = None,
    progress: Callable[[str], None] | None = None,
    before_save: Callable[[], Awaitable[None]] | None = None,
    verify_target: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Apply ONLY a regenerated conflict-free plan explicitly confirmed by its hash.

    checkpoint MUST durably write the complete recovery record or raise. The
    optional read-only verify_target checks the review after preflight and before
    every persistent write, including save. before_save remains a save-only hook.
    There is no automatic destructive rollback and no global Qlik transaction/lock.
    """
    computed = plan_frontend(
        spec, snapshot, app_id=app_id, baseline=baseline, library_snapshot=library_snapshot
    )
    if (
        canonical_json(computed) != canonical_json(reviewed_plan)
        or confirm_plan != computed["planHash"]
    ):
        raise ApplyError("Reviewed plan/confirmation hash differs from current inputs.")
    if computed["status"] != "reviewable" or doc.app_id != app_id:
        raise ApplyError("Apply requires a conflict-free plan and the bound app.")
    require_live_supported(spec)
    legacy_baseline = False
    if baseline is not None and "observedProperties" in baseline:
        try:
            ownership_baseline(parse_spec(baseline["spec"]), app_id, baseline["observedProperties"])
        except PlanningError:
            # plan_frontend already validated the released compiler evidence.
            legacy_baseline = True
    preserve_legacy = (
        legacy_baseline
        and baseline is not None
        and canonical_json(parse_spec(baseline["spec"]).model_dump())
        == canonical_json({**spec.model_dump(), "retire_sheets": []})
    )
    if preserve_legacy and any(e["action"] != "noop" for e in computed["entities"]):
        raise ApplyError(
            "Historical baselines support no-op verification only; no write attempted."
        )
    try:
        state = await capture_live(doc, progress=progress)
    except ApplyError as exc:
        raise PreflightError(
            "Live frontend inventory is incomplete or inconsistent; inspect the app before retrying. "
            "No persistent write attempted.",
            exc,
        ) from exc
    try:
        _preflight(state, spec, computed, snapshot, library_snapshot, baseline, app_id)
    except ApplyError as exc:
        raise PreflightError(
            "Live frontend does not match the reviewed plan or snapshot; inspect the app and review a new plan. "
            "No persistent write attempted.",
            exc,
        ) from exc
    if verify_target is not None:
        await verify_target()
    record: dict[str, Any] = {
        "schemaVersion": 1,
        "appId": app_id,
        "planHash": computed["planHash"],
        "status": "prepared",
        "backup": copy.deepcopy(state),
        "plan": computed,
        "attempts": [],
        "saveAttempted": False,
        "saved": False,
    }
    checkpoint(copy.deepcopy(record))  # recovery backup exists BEFORE the first write
    entities = computed["entities"]
    work = [e for e in entities if e["action"] in {"create", "update"}]
    indexed = {e["id"]: e for e in entities}

    def operation_order(entity: dict[str, Any]) -> tuple[int, int, str]:
        depth = 0
        parent = entity.get("parentId", entity["sheetId"])
        while parent is not None:
            depth += 1
            ancestor = indexed[parent]
            parent = ancestor.get("parentId", ancestor["sheetId"])
        return (
            {"dimension": 0, "measure": 1, "sheet": 2, "object": 3}[entity["kind"]],
            depth,
            entity["id"],
        )

    operations = sorted(work, key=operation_order)
    try:
        initial = await capture_live(doc, progress=progress)
        if canonical_json(initial) != canonical_json(state):
            _raise_state_drift(
                "Live state changed while writing the recovery backup.", state, initial
            )
        scheduled = [(e, False) for e in operations] + [
            (e, True) for e in operations if e["kind"] == "sheet"
        ]
        for entity, final_sheet in scheduled:
            state = await _apply_scheduled_entity(
                doc, entity, final_sheet, state, indexed, record, checkpoint, verify_target
            )
        for entity in sorted(
            (row for row in entities if row["action"] == "retire"), key=lambda row: row["id"]
        ):
            state = await _apply_retire_entity(
                doc, entity, state, record, checkpoint, verify_target
            )
        declared = _target_index(compile_spec(spec))
        if preserve_legacy:
            _resolve_baseline(baseline, app_id, spec, declared)
        await _require_final_target(doc, state, declared, entities, spec)
        record["status"] = "pending-save"
        record["saveAttempted"] = bool(record["attempts"])
        try:
            checkpoint(copy.deepcopy(record))
            pre_save = await capture_live(doc, progress=progress)
            if canonical_json(pre_save) != canonical_json(state):
                _raise_state_drift("Live state changed immediately before save.", state, pre_save)
            if record["attempts"]:
                if before_save is not None:
                    await before_save()
                if verify_target is not None:
                    await verify_target()
        except BaseException:
            record["saveAttempted"] = False  # Our DoSave has not been dispatched.
            raise
        if record["attempts"]:
            await doc.do_save()
            record["saved"] = True
        post = await capture_live(doc, progress=progress)
        if canonical_json(post) != canonical_json(state):
            _raise_state_drift("Properties/inventory changed across DoSave.", state, post)
        for entity in entities:
            if entity["action"] == "retire":
                continue
            await _verify_layout(
                doc, entity, declared[entity["id"]]["properties"]["qInfo"]["qType"]
            )
        live = {**post["objects"], **post["masters"]}
        record.update(
            status="verified",
            post=copy.deepcopy(post),
            baseline=(
                copy.deepcopy(baseline)
                if preserve_legacy
                else ownership_baseline(spec, app_id, {key: live[key] for key in declared})
            ),
        )
        checkpoint(copy.deepcopy(record))
        return record
    except BaseException as exc:  # includes cancellation by SIGTERM/SIGINT mid-write
        if record["saved"]:
            outcome = "Save acknowledged."
        elif record["saveAttempted"]:
            outcome = "Save outcome unknown."
        elif any(a["status"] != "not-sent" for a in record["attempts"]):
            outcome = "No save was sent; object changes may remain."
        else:
            outcome = "No persistent write was sent by this apply."
        record.update(
            status="failed",
            errorType=type(exc).__name__,
            errorMessage=str(exc)[:1000],
            recovery=f"{outcome} Inspect the journal and live app; do not assume rollback.",
        )
        try:
            checkpoint(copy.deepcopy(record))
        except Exception as journal_error:
            raise ApplyError(
                "Apply failed and recovery journal update also failed; inspect existing backup and live app."
            ) from journal_error
        raise
