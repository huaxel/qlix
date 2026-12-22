"""Offline ownership-aware planning; never an executable patch or live approval."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .compiler import compile_spec, reference_mirrors
from .spec import FrontendSpec, QlikSpecError, parse_spec


class PlanningError(QlikSpecError):
    """Invalid or inconsistent planning input."""


def canonical_json(value: Any) -> str:
    """Canonical JSON for reproducible offline fingerprints and strict comparisons."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise PlanningError(f"Input is not finite, acyclic JSON: {exc}") from exc


def _hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def decode_plan_json(text: str, *, label: str = "input") -> Any:
    """Decode strict JSON, refusing duplicate keys and non-finite numeric constants."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise PlanningError(f"Duplicate JSON key: {key!r}")
            result[key] = value
        return result

    def invalid_constant(value: str) -> Any:
        raise PlanningError(f"Non-finite JSON value: {value}")

    try:
        value = json.loads(
            text,
            object_pairs_hook=unique,
            parse_constant=invalid_constant,
        )
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PlanningError(f"Invalid JSON in {label}: {exc}") from exc
    canonical_json(value)
    return value


def load_plan_json(path: Path) -> dict[str, Any]:
    return _mapping(decode_plan_json(path.read_text(encoding="utf-8"), label=str(path)), str(path))


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise PlanningError(f"{label} must be a JSON object with string keys.")
    return value


def _list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise PlanningError(f"{label} must be a list.")
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise PlanningError(f"{label} must be a non-empty string.")
    return value


def _bind(value: dict[str, Any], app_id: str, label: str) -> None:
    if value.get("appId") != app_id:
        raise PlanningError(f"{label} belongs to a different app (expected {app_id}).")


#: Keys the Engine assigns and qlix cannot reproduce: ``cId`` is the client cell ID.
#: Cell ``bounds`` stay compared, because on a plain grid they must follow from
#: col/row/colspan/rowspan; a responsive or large-grid sheet is handled separately
#: by :func:`adopt_engine_bounds`.
GENERATED_OBJECT_KEYS = frozenset({"cId"})


def without_generated_ids(value: Any) -> Any:
    """Return a copy with Engine-assigned identity fields removed.

    ``cId`` is a client cell ID the Engine assigns per object. qlix generates its own
    deterministic value, so it can never equal the live one on an object qlix did not
    create. It is not a semantic property: ownership compares everything else, and a
    merge leaves the live value in place.
    """
    if isinstance(value, dict):
        return {
            key: without_generated_ids(item)
            for key, item in value.items()
            if key not in GENERATED_OBJECT_KEYS
        }
    if isinstance(value, list):
        return [without_generated_ids(item) for item in value]
    return copy.deepcopy(value)


#: Floats round-trip through JSON and the browser, so bit equality is not a contract.
#: Integral values still compare exactly; anything larger than this is a real change.
FLOAT_TOLERANCE = 1e-12


def numbers_equivalent(left: Any, right: Any) -> bool:
    """Compare two numbers allowing only float round-trip noise."""
    if type(left) not in (int, float) or type(right) not in (int, float):
        return False
    if isinstance(left, float) and isinstance(right, float) and not left.is_integer():
        scale = max(abs(left), abs(right), 1.0)
        return abs(left - right) <= FLOAT_TOLERANCE * scale
    return left == right


#: Properties the Engine recalculates when it saves an object. Pagination follows the
#: object's pixel geometry and column ordering follows the rendered layout, so a
#: declared value cannot survive a save and is never part of an ownership claim.
#: Measured on a deployed app (2026-12-21): every cube and list object came back with a
#: different ``qInitialDataFetch`` page size, and six pivots gained sort entries.
ENGINE_LAYOUT_KEYS = frozenset({"qInitialDataFetch", "qInterColumnSortOrder"})

#: Properties the Engine adds to list members on save, or omits when the value it would
#: store is the documented default. Presence is therefore not a claim: a value the
#: Engine did store is still compared, and a different one fails.
#: Measured on a deployed app (2026-12-21): 86 cube dimensions returned ``qOtherLabel``,
#: ``qTotalLabel``, ``qDef.othersLabel`` and ``qDef.qSortCriterias.qSortByAscii`` that
#: were never declared; 180 table measures dropped ``qMiniChartDef.qNullSuppression``
#: and ``qMiniChartDef.qOtherTotalSpec.qSuppressOther``; 10 filter-pane children dropped
#: every presentation default.
#: Mini-chart defaults belong here too, but only inside ``qMiniChartDef``: the same names
#: on a chart object are an author's null-suppression setting, which stays a claim.
ENGINE_DEFAULT_KEYS = frozenset(
    {
        "qOtherLabel",
        "qTotalLabel",
        "othersLabel",
        "qSortByAscii",
        "autoSort",
        "numFormatFromTemplate",
        "quarantine",
    }
)

#: Properties a library master supplies, so the Engine drops the inline mirror when it
#: saves the object. The mirror is compared for the keys both sides carry; the master is
#: owned as its own target and compared in full.
#: Measured on a deployed app (2026-12-21): five KPI measures lost the inline
#: ``qNumFormat``, ``measureAxis``, ``conditionalColoring`` and ``isCustomFormatted``
#: that duplicated their master, and ten filter-pane children lost their title settings.
LIBRARY_MIRROR_KEYS = frozenset(
    {
        "qOtherTotalSpec",
        "measureAxis",
        "conditionalColoring",
        "isCustomFormatted",
        "qNumFormat",
        "showTitles",
        "showDetails",
        "subtitle",
        "footnote",
        "disableNavMenu",
    }
)


def _is_library_mirror(value: dict[str, Any]) -> bool:
    """True when a property dict renders a master instead of declaring itself."""
    if value.get("qLibraryId"):
        return True
    list_object = value.get("qListObjectDef")
    return isinstance(list_object, dict) and bool(list_object.get("qLibraryId"))


def _engine_default_keys(path: tuple[str, ...]) -> frozenset[str]:
    """Properties the Engine may omit at this property path, on top of the shared set.

    The per-member defaults belong to the cube: the Engine adds ``othersLabel`` to a
    cube dimension and ``numFormatFromTemplate`` to a cube measure, and the same names
    elsewhere are the author's. ``color.formatting.numFormatFromTemplate`` measured on
    2026-12-21 is exactly that case — an object-level setting that shares a name with a
    measure default, so a name-only rule made 77 object properties uncomparable.
    """
    if path[-1:] == ("qMiniChartDef",):
        return _MINI_CHART_DEFAULTS
    if path[-2:] == ("qMiniChartDef", "qOtherTotalSpec"):
        return _MINI_CHART_TOTAL_DEFAULTS
    if _CUBE_CONTAINERS.intersection(path):
        return ENGINE_DEFAULT_KEYS
    return frozenset()


#: Containers whose members the Engine decorates with its own defaults at save time.
_CUBE_CONTAINERS = frozenset({"qHyperCubeDef", "qListObjectDef"})


#: The 180 table measures measured on 2026-12-21 returned ``qMiniChartDef`` without the
#: suppression defaults the compiler writes, so the saved sparkline is not the declared
#: one. The Engine keeps the author's ``qDef`` and drops only these two defaults.
_MINI_CHART_DEFAULTS = frozenset({"qNullSuppression"})
_MINI_CHART_TOTAL_DEFAULTS = frozenset({"qSuppressOther"})


def _matches_declared(
    expected: Any,
    actual: Any,
    *,
    strict_arrays: bool,
    in_list: bool = False,
    property_name: str | None = None,
    library_mirror: bool = False,
    path: tuple[str, ...] = (),
) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        mirror = library_mirror or _is_library_mirror(expected)
        optional = _engine_default_keys(path) | (LIBRARY_MIRROR_KEYS if mirror else frozenset())
        uncompared = GENERATED_OBJECT_KEYS | ENGINE_LAYOUT_KEYS | optional
        keys = expected.keys() - uncompared
        # Qlik may omit the documented false default when returning a counted
        # dimension limit. A missing value is not equivalent to true or null.
        if (
            property_name == "qOtherTotalSpec"
            and expected.get("qOtherMode") == "OTHER_COUNTED"
            and expected.get("qSuppressOther") is False
            and "qSuppressOther" not in actual
        ):
            keys.discard("qSuppressOther")
        if strict_arrays and in_list and keys != actual.keys() - uncompared:
            return False
        declared_values_hold = all(
            key in actual
            and _matches_declared(
                expected[key],
                actual[key],
                strict_arrays=strict_arrays,
                in_list=in_list,
                property_name=key,
                library_mirror=mirror,
                path=path + (key,),
            )
            for key in keys
        )
        # A property the Engine skipped, or one only the Engine stores, is not a claim;
        # a value present on both sides still has to agree.
        shared_optional = (expected.keys() & optional) & actual.keys()
        return declared_values_hold and all(
            _matches_declared(
                expected[key],
                actual[key],
                strict_arrays=strict_arrays,
                in_list=in_list,
                property_name=key,
                library_mirror=mirror,
                path=path + (key,),
            )
            for key in shared_optional
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(
                _matches_declared(
                    left,
                    right,
                    strict_arrays=strict_arrays,
                    in_list=True,
                    library_mirror=library_mirror,
                    path=path,
                )
                for left, right in zip(expected, actual, strict=True)
            )
        )
    if type(expected) in (int, float) and type(actual) in (int, float):
        canonical_json(actual)  # No NaN/Infinity equivalence.
        return numbers_equivalent(expected, actual)
    return canonical_json(expected) == canonical_json(actual)


def matches_declared(expected: Any, actual: Any) -> bool:
    """Allow additive Engine defaults without changing declared values or list membership."""
    return _matches_declared(expected, actual, strict_arrays=False)


def matches_declared_preserving_atomic_lists(expected: Any, actual: Any) -> bool:
    """Require exact list-member dictionaries for conservative adoption.

    Additive dictionary defaults remain acceptable outside lists, where recursive
    writes preserve undeclared keys. Inside a list, every non-generated member must
    be declared before adoption; this avoids accepting a partial claim whose later
    structural edit may require atomic replacement.
    """
    return _matches_declared(expected, actual, strict_arrays=True)


def _project_owned(declared: Any, observed: Any) -> Any:
    if isinstance(declared, dict):
        # Called only after the observed values match; keep the bytes the Engine
        # returned rather than inventing values for omitted defaults.
        return {
            key: _project_owned(value, observed[key])
            for key, value in declared.items()
            if key in observed
        }
    return copy.deepcopy(observed)  # arrays are atomic, including normalized defaults


def _matches_stacked_mode_migration(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Accept the earlier compiler's K mode only for the declared stacked-bar shape."""
    expected_cube = expected.get("qHyperCubeDef")
    actual_cube = actual.get("qHyperCubeDef")
    if not isinstance(expected_cube, dict) or not isinstance(actual_cube, dict):
        return False
    if (
        expected.get("barGrouping") != {"grouping": "stacked"}
        or actual.get("barGrouping") != {"grouping": "stacked"}
        or expected_cube.get("qMode") != "S"
        or actual_cube.get("qMode") != "K"
    ):
        return False
    expected_without_mode = copy.deepcopy(expected)
    actual_without_mode = copy.deepcopy(actual)
    del expected_without_mode["qHyperCubeDef"]["qMode"]
    del actual_without_mode["qHyperCubeDef"]["qMode"]
    return matches_declared(expected_without_mode, actual_without_mode)


def _normalized_target(desired: Any, declared: Any, observed: Any) -> Any:
    if (
        isinstance(desired, dict)
        and isinstance(declared, dict)
        and isinstance(observed, dict)
        and _matches_stacked_mode_migration(declared, observed)
    ):
        observed = copy.deepcopy(observed)
        observed["qHyperCubeDef"]["qMode"] = "S"
    if canonical_json(desired) == canonical_json(declared):
        return copy.deepcopy(observed)
    if isinstance(desired, dict) and isinstance(declared, dict) and isinstance(observed, dict):
        return {
            key: _normalized_target(value, declared[key], observed[key])
            if key in declared and key in observed
            else copy.deepcopy(value)
            for key, value in desired.items()
        }
    return copy.deepcopy(desired)


def ownership_baseline(
    spec: FrontendSpec,
    app_id: str,
    observed_properties: dict[str, dict[str, Any]] | None = None,
    *,
    strict_arrays: bool = False,
) -> dict[str, Any]:
    """Create an explicit REVIEWED ownership claim, not proof of application/approval.

    Only use the previous specification that a human has verified against the
    app. A desired specification alone does not establish ownership.
    """
    app_id = _identifier(app_id, "app_id")
    validated = parse_spec(spec.model_dump())
    baseline_spec = validated.model_copy(update={"retire_sheets": []})
    result: dict[str, Any] = {
        "schemaVersion": 1,
        "appId": app_id,
        "spec": baseline_spec.model_dump(),
        # Referenced library items are never owned, created, or written. Recording them
        # separately lets a later plan prove apply never touched them.
        "references": [
            {"id": item_id, "kind": kind}
            for kind, items in reference_mirrors(validated).items()
            for item_id in sorted(items)
        ],
    }
    if observed_properties is not None:
        canonical_json(observed_properties)
        declared = _target_index(compile_spec(validated))
        if set(observed_properties) != set(declared):
            raise PlanningError("Observed baseline IDs differ from specification IDs.")
        projected = {}
        unmanaged = unmanaged_sheet_ids(validated)
        for key, entity in declared.items():
            actual = observed_properties[key]
            expected = entity["properties"]
            if entity["kind"] == "sheet":
                expected = preserve_unmanaged_cells(expected, actual, unmanaged.get(key, set()))
            matches = (
                matches_declared_preserving_atomic_lists if strict_arrays else matches_declared
            )
            if not matches(without_generated_ids(expected), actual) and not (
                entity["kind"] == "object"
                and _matches_stacked_mode_migration(entity["properties"], actual)
            ):
                raise PlanningError(f"Observed properties do not match declared target for {key}.")
            projected[key] = _project_owned(expected, actual)
            if entity["kind"] == "sheet":
                # A baseline is compared against itself later, so it must keep the
                # layout facts that decide whether the Engine owns cell geometry.
                for marker in ("layoutOptions", "gridResolution", "height"):
                    if marker in actual:
                        projected[key][marker] = copy.deepcopy(actual[marker])
        result["observedProperties"] = projected
    return result


def _entity(kind: str, properties: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
    info = _mapping(properties.get("qInfo"), "properties.qInfo")
    object_id = _identifier(info.get("qId"), "properties.qInfo.qId")
    object_type = _identifier(info.get("qType"), "properties.qInfo.qType")
    if kind != "object" and object_type != kind:
        raise PlanningError(f"Object {object_id} has type {object_type}, expected {kind}.")
    return {"kind": kind, "id": object_id, "sheetId": parent, "properties": properties}


def _add(index: dict[str, dict[str, Any]], entity: dict[str, Any]) -> None:
    key = entity["id"]
    if key in index:
        raise PlanningError(f"Duplicate or cross-kind object ID: {key}.")
    index[key] = entity


def _parent(entity: dict[str, Any]) -> str | None:
    return entity.get("parentId", entity["sheetId"])


def _cell_type_matches(cell_type: str, object_type: str) -> bool:
    """Compare Qlik sheet-cell aliases with the Engine object's qInfo type."""

    def normalize(value: str) -> str:
        return "".join(char.casefold() for char in value if char.isalnum())

    return normalize(cell_type) == normalize(object_type)


def _add_descendants(
    index: dict[str, dict[str, Any]],
    children: Any,
    sheet_id: str | None,
    parent_id: str,
    depth: int = 0,
) -> None:
    if depth > 100:
        raise PlanningError("Nested object depth exceeds 100 levels.")
    for raw in _list(children, "nested children"):
        child = _mapping(raw, "nested child")
        if "error" in child:
            raise PlanningError("Snapshot contains an unreadable nested object.")
        entity = _entity("object", _mapping(child.get("properties"), "child.properties"), sheet_id)
        key = entity["id"]
        if child.get("id") != key or entity["properties"]["qInfo"]["qType"] == "sheet":
            raise PlanningError("Nested object ID/type is inconsistent.")
        if "parentId" in child and child["parentId"] != parent_id:
            raise PlanningError("Nested object parent is inconsistent.")
        if "type" in child and child["type"] != entity["properties"]["qInfo"]["qType"]:
            raise PlanningError("Nested object type is inconsistent.")
        entity["parentId"] = parent_id
        _add(index, entity)
        _add_descendants(index, child.get("children", []), sheet_id, key, depth + 1)


def _target_index(target: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for key, kind in (("masterDimensions", "dimension"), ("masterMeasures", "measure")):
        for properties in target[key]:
            _add(index, _entity(kind, properties))
    for sheet in target["sheets"]:
        _add(index, _entity("sheet", sheet["properties"]))
        for child in sheet["children"]:
            _add(index, _entity("object", child["properties"], sheet["id"]))
            _add_descendants(index, child.get("children", []), sheet["id"], child["id"])
    return index


def _snapshot_index(
    snapshot: dict[str, Any],
    library: dict[str, Any] | None,
    app_id: str,
    inspection_conflicts: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    _bind(snapshot, app_id, "Snapshot")
    index: dict[str, dict[str, Any]] = {}
    for raw_sheet in _list(snapshot.get("sheets"), "snapshot.sheets"):
        sheet = _mapping(raw_sheet, "sheet")
        if "error" in sheet:
            raise PlanningError("Snapshot contains an unreadable sheet.")
        properties = _mapping(sheet.get("properties"), "sheet.properties")
        entity = _entity("sheet", properties)
        if sheet.get("id") != entity["id"]:
            raise PlanningError("Sheet ID differs from properties.qInfo.qId.")
        _add(index, entity)
        cells: dict[str, str] = {}
        for raw_cell in _list(properties.get("cells"), "sheet.properties.cells"):
            cell = _mapping(raw_cell, "cell")
            key = _identifier(cell.get("name"), "cell.name")
            if key in cells:
                raise PlanningError(f"Duplicate sheet cell: {key}.")
            cells[key] = _identifier(cell.get("type"), "cell.type")
        seen: set[str] = set()
        for raw_child in _list(sheet.get("visualizations"), "sheet.visualizations"):
            child = _mapping(raw_child, "visualization")
            if "error" in child:
                raise PlanningError("Snapshot contains an unreadable visualization.")
            child_entity = _entity(
                "object",
                _mapping(child.get("properties"), "visualization.properties"),
                entity["id"],
            )
            key = child_entity["id"]
            properties = child_entity["properties"]
            resolved_type = properties["qInfo"]["qType"]
            cell_type = cells.get(key)
            if cell_type is None:
                raise PlanningError(f"Visualization {key} has no matching sheet cell.")
            compatible_type = _cell_type_matches(cell_type, resolved_type) or (
                cell_type == "auto-chart" and properties.get("visualization") == resolved_type
            )
            declared_conflict = next(
                (
                    conflict
                    for conflict in inspection_conflicts or []
                    if conflict["objectId"] == key
                    and conflict["declaredCellSheetId"] == entity["id"]
                    and conflict.get("declaredCellType") == cell_type
                    and conflict.get("observedEngineType") == resolved_type
                ),
                None,
            )
            compatible_type = compatible_type or declared_conflict is not None
            if child.get("id") != key or not compatible_type:
                raise PlanningError(f"Visualization {key} is inconsistent with its cell/ID/type.")
            if "type" in child and child["type"] != cells[key]:
                raise PlanningError(f"Visualization {key} has inconsistent declared type.")
            _add(index, child_entity)
            _add_descendants(index, child.get("children", []), entity["id"], key)
            seen.add(key)
        if set(cells) != seen:
            raise PlanningError(f"Sheet {entity['id']} cells and visualizations differ.")
        _add_descendants(index, sheet.get("children", []), entity["id"], entity["id"])

    for raw in _list(snapshot.get("objects", []), "snapshot.objects"):
        item = _mapping(raw, "orphan object")
        if "error" in item or item.get("parentId") is not None:
            raise PlanningError("Orphan object has an error or a parent.")
        entity = _entity("object", _mapping(item.get("properties"), "object.properties"))
        if item.get("id") != entity["id"] or entity["properties"]["qInfo"]["qType"] == "sheet":
            raise PlanningError("Orphan object ID/type is inconsistent.")
        _add(index, entity)
        _add_descendants(index, item.get("children", []), None, entity["id"])

    for raw_item in _list(snapshot.get("libraryObjects"), "snapshot.libraryObjects"):
        item = _mapping(raw_item, "library object")
        _add_library_item(index, item.get("id"), item)

    if library is None:
        return index, False
    _bind(library, app_id, "Full library snapshot")
    if library.get("masterLibraryComplete") is not True:
        raise PlanningError("Full library snapshot does not attest complete enumeration.")
    masters = _mapping(library.get("masters"), "library.masters")
    full: dict[str, dict[str, Any]] = {}
    for key, raw_item in masters.items():
        _add_library_item(full, key, _mapping(raw_item, "full library item"))
    for key, entity in index.items():
        if entity["kind"] in {"measure", "dimension"}:
            if key not in full or canonical_json(full[key]) != canonical_json(entity):
                raise PlanningError(f"Referenced and full library snapshots disagree for {key}.")
    for key, entity in full.items():
        if key in index and index[key]["kind"] not in {"measure", "dimension"}:
            raise PlanningError(f"Library ID collides with a sheet/visualization: {key}.")
        index[key] = entity
    return index, True


def _add_library_item(index: dict[str, dict[str, Any]], key: Any, item: dict[str, Any]) -> None:
    if "error" in item:
        raise PlanningError(f"Library snapshot contains unreadable item {key}.")
    kind = _identifier(item.get("type"), "library.type")
    if kind not in {"dimension", "measure"}:
        raise PlanningError(f"Unsupported library kind for {key}: {kind}.")
    entity = _entity(kind, _mapping(item.get("properties"), "library.properties"))
    if key != entity["id"]:
        raise PlanningError(f"Library ID differs from properties.qInfo.qId: {key}.")
    _add(index, entity)


def _pointer(path: str, key: str) -> str:
    return path + "/" + key.replace("~", "~0").replace("/", "~1")


def _change(path: str, before: Any, after: Any, bp: bool, ap: bool) -> dict[str, Any]:
    return {
        "path": path,
        "beforePresent": bp,
        "afterPresent": ap,
        "before": before if bp else None,
        "after": after if ap else None,
    }


def _same_property_value(left: Any, right: Any) -> bool:
    """Compare complete property values, allowing only equivalent JSON numbers.

    Browser JSON round-trips may encode 0.0 as 0. Keep dictionary keys, array
    order and membership, and nonnumeric types exact. Do not use this for
    fingerprints or reviewed-document comparisons.
    """
    if isinstance(left, dict) and isinstance(right, dict):
        comparable = {key: value for key, value in left.items() if key not in GENERATED_OBJECT_KEYS}
        return comparable.keys() == (set(right) - GENERATED_OBJECT_KEYS) and all(
            _same_property_value(value, right[key]) for key, value in comparable.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_property_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if type(left) in (int, float) and type(right) in (int, float):
        # Integers stay exact; floats tolerate JSON/browser round-trip noise only.
        return numbers_equivalent(left, right)
    return canonical_json(left) == canonical_json(right)


def _owned_differences(
    expected: Any, actual: Any, present: bool = True, path: str = ""
) -> list[dict[str, Any]]:
    """Compare baseline-owned dictionary leaves; arrays are atomic, missing != null."""
    if isinstance(expected, dict) and isinstance(actual, dict) and present:
        differences: list[dict[str, Any]] = []
        for key in sorted(set(expected) - GENERATED_OBJECT_KEYS):
            differences.extend(
                _owned_differences(
                    expected[key], actual.get(key), key in actual, _pointer(path, key)
                )
            )
        return differences
    if not present or not _same_property_value(expected, actual):
        return [_change(path, expected, actual, True, present)]
    return []


def _list_member_identity(value: Any) -> tuple[str, ...] | None:
    """Return a stable identity for an ordered Engine object-array member."""
    if not isinstance(value, dict):
        return None
    library_id = value.get("qLibraryId")
    if isinstance(library_id, str) and library_id:
        return ("library", library_id)
    info = value.get("qInfo")
    object_id = info.get("qId") if isinstance(info, dict) else None
    if isinstance(object_id, str) and object_id:
        return ("object", object_id)
    action_type = value.get("actionType")
    if isinstance(action_type, str) and action_type:
        discriminator = next(
            (
                value[key]
                for key in ("variable", "field", "bookmark")
                if isinstance(value.get(key), str) and value[key]
            ),
            "",
        )
        return ("action", action_type, discriminator)
    definition = value.get("qDef")
    if isinstance(definition, dict):
        fields = definition.get("qFieldDefs")
        if isinstance(fields, list) and all(isinstance(field, str) for field in fields):
            return ("dimension", canonical_json(fields))
        expression = definition.get("qDef")
        if isinstance(expression, str) and expression:
            return ("measure", expression)
    return None


def _same_ordered_members(first: list[Any], *others: list[Any]) -> bool:
    identities = [_list_member_identity(item) for item in first]
    return (
        None not in identities
        and len(set(identities)) == len(identities)
        and all(identities == [_list_member_identity(item) for item in items] for items in others)
    )


def _member_sources(
    desired: list[Any], current: list[Any], previous: list[Any], observed: list[Any]
) -> list[int | None] | None:
    """Map each desired member to the live member it continues, or None for a new one.

    Adoption tolerates member settings the declaration does not state, so replacing the
    list on an add, removal, or reorder would erase them unseen. Returns None when the
    members cannot be identified safely and the list must stay atomic.
    """
    identities = [_list_member_identity(item) for item in desired]
    if (
        None in identities
        or len(set(identities)) != len(identities)
        or not _same_ordered_members(previous, current, observed)
    ):
        return None
    old = [_list_member_identity(item) for item in previous]
    positions = {identity: index for index, identity in enumerate(old)}
    sources = [positions.get(identity) for identity in identities]
    if len(desired) == len(previous):
        # An inline measure is identified by its formula, so an edited formula looks like
        # a new member. In an unchanged slot it is the same column. A different field or
        # master in that slot is a different column and inherits nothing.
        for index, (new, before) in enumerate(zip(identities, old, strict=True)):
            if (
                sources[index] is None
                and before not in identities
                and new is not None
                and before is not None
                and new[0] == before[0] == "measure"
            ):
                sources[index] = index
    return sources


def _client_ids(value: Any) -> set[str]:
    if isinstance(value, dict):
        own = {value["cId"]} if isinstance(value.get("cId"), str) else set()
        return own.union(*(_client_ids(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_client_ids(item) for item in value))
    return set()


def _with_unused_client_ids(value: Any, used: set[str]) -> Any:
    """Copy a new member, replacing any client ID a kept member already holds.

    The compiler derives ``cId`` from the position, so a column inserted before a kept
    one would otherwise share its ID.
    """
    if isinstance(value, list):
        return [_with_unused_client_ids(item, used) for item in value]
    if not isinstance(value, dict):
        return copy.deepcopy(value)
    result = {key: _with_unused_client_ids(item, used) for key, item in value.items()}
    client_id = result.get("cId")
    if isinstance(client_id, str):
        while client_id in used:
            client_id = hashlib.sha256(client_id.encode()).hexdigest()[:7]
        used.add(client_id)
        result["cId"] = client_id
    return result


def matches_reviewed_write(desired: Any, actual: Any, *, before: Any) -> bool:
    """Check intended values and removals, allowing genuinely additive Engine defaults."""

    def retains_removed(old: Any, target: Any, live: Any) -> bool:
        if isinstance(old, dict) and isinstance(target, dict) and isinstance(live, dict):
            return any(
                key not in target or retains_removed(old[key], target[key], live[key])
                for key in old.keys() & live.keys() - GENERATED_OBJECT_KEYS
            )
        if (
            isinstance(old, list)
            and isinstance(target, list)
            and isinstance(live, list)
            and (sources := _member_sources(target, old, old, old)) is not None
        ):
            # matches_declared already verified the length of every target array.
            return any(
                retains_removed(old[source], want, got)
                for source, want, got in zip(sources, target, live, strict=True)
                if source is not None
            )
        return False

    return matches_declared(desired, actual) and not retains_removed(before, desired, actual)


def _merge_target(
    desired: Any,
    current: Any,
    previous: Any,
    cp: bool = True,
    pp: bool = True,
    path: str = "",
    *,
    previous_observed: Any | None = None,
    retire_missing: bool = False,
    library_mirror: bool = False,
) -> tuple[Any, list[dict[str, Any]]]:
    """Preserve unmanaged siblings and refuse newly-owned incompatible existing values."""
    if previous_observed is None:
        previous_observed = previous
    library_mirror = library_mirror or (isinstance(desired, dict) and _is_library_mirror(desired))
    if isinstance(desired, dict) and (not cp or isinstance(current, dict)):
        merged = copy.deepcopy(current) if cp else {}
        conflicts: list[dict[str, Any]] = []
        old = previous if pp and isinstance(previous, dict) else {}
        observed = previous_observed if isinstance(previous_observed, dict) else {}
        if retire_missing:
            for key in sorted(set(old) - set(desired) - GENERATED_OBJECT_KEYS):
                if key not in merged or key not in observed:
                    continue
                live_value, old_value, observed_value = merged[key], old[key], observed[key]
                key_path = _pointer(path, key)
                if (
                    isinstance(live_value, dict)
                    and isinstance(old_value, dict)
                    and isinstance(observed_value, dict)
                ):
                    # A dropped dictionary can contain Engine-owned leaves at any depth.
                    remainder, issues = _merge_target(
                        {},
                        live_value,
                        old_value,
                        path=key_path,
                        previous_observed=observed_value,
                        retire_missing=True,
                    )
                    conflicts.extend(issues)
                    if remainder:
                        merged[key] = remainder
                    else:
                        merged.pop(key)
                elif _same_property_value(live_value, observed_value):
                    merged.pop(key)
                else:
                    conflicts.append(_change(key_path, observed_value, live_value, True, True))
        for key in sorted(desired):
            if key in GENERATED_OBJECT_KEYS and key in merged:
                # Keep the Engine's own value: qlix does not own client cell IDs.
                continue
            merged[key], issues = _merge_target(
                desired[key],
                merged.get(key),
                old.get(key),
                key in merged,
                key in old,
                _pointer(path, key),
                previous_observed=observed.get(key),
                retire_missing=retire_missing,
                library_mirror=library_mirror,
            )
            conflicts.extend(issues)
        return merged, conflicts
    if (
        isinstance(current, list)
        and isinstance(previous, list)
        and _same_property_value(desired, previous)
        and _same_property_value(current, previous_observed)
        and _matches_declared(
            desired,
            current,
            strict_arrays=False,
            library_mirror=library_mirror,
            path=tuple(part for part in path.split("/") if part and not part.isdigit()),
        )
    ):
        # The edit is elsewhere in this object. Rewriting an untouched list would drop
        # settings adoption accepted without a declaration, such as a sort tie-breaker.
        # A list that no longer satisfies the declaration (an older compiler wrote it)
        # still needs the write.
        return copy.deepcopy(current), []
    if (
        isinstance(desired, list)
        and isinstance(current, list)
        and isinstance(previous, list)
        and isinstance(previous_observed, list)
        and (sources := _member_sources(desired, current, previous, previous_observed)) is not None
    ):
        merged_items = []
        conflicts = []
        used = _client_ids([current[source] for source in sources if source is not None])
        for index, (want_item, source) in enumerate(zip(desired, sources, strict=True)):
            if source is None:
                merged_items.append(_with_unused_client_ids(want_item, used))
                continue
            merged_item, issues = _merge_target(
                want_item,
                current[source],
                previous[source],
                True,
                True,
                _pointer(path, str(index)),
                previous_observed=previous_observed[source],
                retire_missing=True,
                library_mirror=library_mirror,
            )
            merged_items.append(merged_item)
            conflicts.extend(issues)
        return merged_items, conflicts
    if cp:
        if _same_property_value(current, desired):
            return copy.deepcopy(current), []
        if not pp:
            return copy.deepcopy(current), [_change(path, current, desired, True, True)]
    return copy.deepcopy(desired), []


def _retire_named_button_target(
    desired: dict[str, Any], previous: dict[str, Any], merged: dict[str, Any]
) -> None:
    """Drop previously owned named-target fields after switching to a relative action."""
    if desired["qInfo"]["qType"] != "action-button":
        return
    target = desired.get("navigation")
    old = previous.get("navigation")
    if (
        isinstance(target, dict)
        and target.get("action") in ("nextSheet", "prevSheet", "firstSheet", "lastSheet")
        and isinstance(old, dict)
        and old.get("action") == "goToSheet"
    ):
        for key in ("sheet", "chartId"):
            if key in old:
                merged["navigation"].pop(key, None)


def _changes(
    before: Any, after: Any, bp: bool = True, ap: bool = True, path: str = ""
) -> list[dict[str, Any]]:
    if bp and ap and isinstance(before, dict) and isinstance(after, dict):
        result: list[dict[str, Any]] = []
        for key in sorted(before.keys() | after.keys()):
            result.extend(
                _changes(
                    before.get(key),
                    after.get(key),
                    key in before,
                    key in after,
                    _pointer(path, key),
                )
            )
        return result
    if path.rsplit("/", 1)[-1] in GENERATED_OBJECT_KEYS:
        # A client cell ID is not a reviewed property: ignore it so a no-op stays a
        # no-op even though qlix and the Engine generated different values.
        return []
    if bp != ap or not _same_property_value(before, after):
        return [_change(path, before, after, bp, ap)]
    return []


def _unmanaged_consumers(
    master_id: str,
    actual: dict[str, dict[str, Any]],
    previous: dict[str, dict[str, Any]],
) -> list[str]:
    consumers: list[str] = []
    for key in sorted(actual.keys() - previous.keys()):
        entity = actual[key]
        if entity["kind"] != "object":
            continue
        cube = entity["properties"].get("qHyperCubeDef")
        refs = []
        if cube is not None:
            cube = _mapping(cube, f"{key}.qHyperCubeDef")
            for group in ("qDimensions", "qMeasures"):
                for entry in _list(cube.get(group, []), f"{key}.{group}"):
                    refs.append(_mapping(entry, "hypercube entry").get("qLibraryId"))
        listing = entity["properties"].get("qListObjectDef")
        if listing is not None:
            refs.append(_mapping(listing, f"{key}.qListObjectDef").get("qLibraryId"))
        if master_id in refs:
            consumers.append(key)
    return consumers


def _validate_released_baseline(
    raw_spec: dict[str, Any],
    observations: dict[str, Any],
    current: dict[str, dict[str, Any]],
) -> bool:
    """Validate 0.5.2 evidence using only its released compiler, never for writes."""
    from .released.v0_5_2.compiler import compile_spec as compile_released
    from .released.v0_5_2.spec import QlikSpecError as ReleasedSpecError
    from .released.v0_5_2.spec import parse_spec as parse_released

    try:
        released = _target_index(compile_released(parse_released(raw_spec)))
        if set(released) != set(current) or set(observations) != set(released):
            return False
        for key, old in released.items():
            now = current[key]
            if (old["kind"], old["sheetId"], _parent(old)) != (
                now["kind"],
                now["sheetId"],
                _parent(now),
            ):
                return False
            expected, actual = old["properties"], observations[key]
            if not matches_declared(expected, actual) and not (
                old["kind"] == "object" and _matches_stacked_mode_migration(expected, actual)
            ):
                return False
            if canonical_json(_project_owned(expected, actual)) != canonical_json(actual):
                return False
    except (ReleasedSpecError, PlanningError, KeyError, TypeError, ValueError):
        return False
    return True


def _resolve_baseline(
    baseline: dict[str, Any] | None,
    app_id: str,
    spec: FrontendSpec,
    desired: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Validate the explicit baseline and return its previously-owned target index.

    ``desired`` is adjusted in place where the baseline observed properties apply.
    """
    previous: dict[str, dict[str, Any]] = {}
    if baseline is not None:
        baseline = _mapping(baseline, "baseline")
        if (
            not {"schemaVersion", "appId", "spec"}.issubset(baseline)
            or not set(baseline).issubset(
                {"schemaVersion", "appId", "spec", "observedProperties", "references"}
            )
            or type(baseline["schemaVersion"]) is not int
            or baseline["schemaVersion"] != 1
        ):
            raise PlanningError(
                "Baseline must contain schemaVersion:1, appId, and previous spec only."
            )
        _bind(baseline, app_id, "Baseline")
        old_spec = parse_spec(_mapping(baseline["spec"], "baseline.spec"))
        if old_spec.retire_sheets:
            raise PlanningError("Baseline spec cannot declare retire_sheets.")
        if old_spec.app != spec.app:
            raise PlanningError("Baseline logical app differs from desired specification.")
        previous = _target_index(compile_spec(old_spec))
        if "references" in baseline:
            # Recorded references must still be exactly the spec's declared references:
            # the list is evidence for review, never a source of ownership.
            recorded = _list(baseline["references"], "baseline.references")
            declared = ownership_baseline(old_spec, app_id)["references"]
            if canonical_json(recorded) != canonical_json(declared):
                raise PlanningError("Baseline references differ from the previous spec.")
        if "observedProperties" in baseline:
            observations = _mapping(baseline["observedProperties"], "observedProperties")
            upgrading = False
            try:
                # Previously observed Engine-added array keys are not newly owned.
                verified = ownership_baseline(old_spec, app_id, observations, strict_arrays=False)[
                    "observedProperties"
                ]
            except PlanningError as exc:
                if not _validate_released_baseline(baseline["spec"], observations, previous):
                    raise PlanningError(
                        f"{exc} The baseline may be invalid or may have been produced by a "
                        "different compiler version; verify it with the original qlix version "
                        "before proceeding."
                    ) from exc
                upgrading = canonical_json(old_spec.model_dump()) != canonical_json(
                    spec.model_dump()
                )
                # Upgrade property edits only. Moving, reordering, or taking ownership
                # of entities is a different operation and needs separate evidence.
                if (
                    previous.keys() != desired.keys()
                    or any(
                        (old["kind"], _parent(old), old["sheetId"], old["properties"]["qInfo"])
                        != (
                            desired[k]["kind"],
                            _parent(desired[k]),
                            desired[k]["sheetId"],
                            desired[k]["properties"]["qInfo"],
                        )
                        or (
                            old["kind"] == "sheet"
                            and [c["name"] for c in old["properties"]["cells"]]
                            != [c["name"] for c in desired[k]["properties"]["cells"]]
                        )
                        for k, old in previous.items()
                    )
                    or unmanaged_sheet_ids(spec) != unmanaged_sheet_ids(old_spec)
                    or reference_mirrors(spec) != reference_mirrors(old_spec)
                ):
                    raise PlanningError(
                        "A released baseline upgrade must preserve ownership and sheet cell order."
                    ) from exc
                verified = observations
            if canonical_json(observations) != canonical_json(verified):
                raise PlanningError("Observed baseline widens dictionary ownership.")
            for key, entity in previous.items():
                observed = copy.deepcopy(observations[key])
                if entity["kind"] == "sheet":
                    # These markers can be required to revalidate recorded Engine
                    # bounds, but are not owned unless the old spec declared them.
                    for marker in ("layoutOptions", "gridResolution", "height"):
                        declared_marker = entity["properties"].get(marker)
                        if marker not in entity["properties"]:
                            observed.pop(marker, None)
                        elif isinstance(declared_marker, dict) and isinstance(
                            observed.get(marker), dict
                        ):
                            observed[marker] = _project_owned(declared_marker, observed[marker])
                if key in desired and not upgrading:
                    desired[key]["properties"] = _normalized_target(
                        desired[key]["properties"], entity["properties"], observed
                    )
                entity["ownedProperties"] = copy.deepcopy(entity["properties"])
                entity["properties"] = observed
    return previous


def _normalize_inspection_conflicts(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the snapshot's Engine/sheet ownership conflicts, refusing malformed rows."""
    inspection_conflicts = _list(
        snapshot.get("inspectionConflicts", []), "snapshot.inspectionConflicts"
    )
    normalized_inspection_conflicts = []
    seen_conflicts: set[str] = set()
    for raw_conflict in inspection_conflicts:
        conflict = _mapping(raw_conflict, "snapshot inspection conflict")
        if not set(conflict).issubset(
            {
                "objectId",
                "declaredCellSheetId",
                "observedEngineParentId",
                "declaredCellType",
                "observedEngineType",
            }
        ):
            raise PlanningError("Snapshot inspection conflict has unexpected fields.")
        object_id = _identifier(conflict.get("objectId"), "inspection conflict objectId")
        sheet_id = _identifier(
            conflict.get("declaredCellSheetId"), "inspection conflict declaredCellSheetId"
        )
        observed_parent = conflict.get("observedEngineParentId")
        if observed_parent is not None and not isinstance(observed_parent, str):
            raise PlanningError(
                "Inspection conflict observedEngineParentId must be a string or null."
            )
        declared_type = conflict.get("declaredCellType")
        observed_type = conflict.get("observedEngineType")
        if (declared_type is None) != (observed_type is None) or (
            declared_type is not None
            and (not isinstance(declared_type, str) or not isinstance(observed_type, str))
        ):
            raise PlanningError("Inspection conflict cell types must both be strings or absent.")
        if object_id in seen_conflicts:
            raise PlanningError(f"Duplicate inspection ownership conflict: {object_id}.")
        seen_conflicts.add(object_id)
        normalized = {
            "objectId": object_id,
            "declaredCellSheetId": sheet_id,
            "observedEngineParentId": observed_parent,
        }
        if declared_type is not None:
            normalized["declaredCellType"] = declared_type
            normalized["observedEngineType"] = observed_type
        normalized_inspection_conflicts.append(normalized)
    return normalized_inspection_conflicts


def reference_conflicts(
    spec: FrontendSpec, library_snapshot: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Report declared mirrors that do not describe the live library item.

    A referenced item is never owned, so a difference between the declared mirror and
    the live definition cannot be reconciled by writing: it is a review conflict.
    """
    mirrors = reference_mirrors(spec)
    if not any(mirrors.values()) or library_snapshot is None:
        return []
    library = _mapping(library_snapshot, "library snapshot")
    if library.get("masterLibraryComplete") is not True:
        raise PlanningError("Full library snapshot does not attest complete enumeration.")
    masters = _mapping(library.get("masters"), "library.masters")
    conflicts: list[dict[str, Any]] = []
    for kind, items in sorted(mirrors.items()):
        for item_id, mirror in sorted(items.items()):
            live = masters.get(item_id)
            if live is None:
                conflicts.append(
                    {
                        "id": item_id,
                        "kind": kind,
                        "reason": "referenced library item is missing from the live library",
                    }
                )
                continue
            entry = _mapping(live, "library item")
            live_kind = entry.get("type")
            if live_kind != kind:
                conflicts.append(
                    {
                        "id": item_id,
                        "kind": kind,
                        "reason": (
                            f"referenced library item is a {live_kind!r} in the app, "
                            f"declared as {kind!r}"
                        ),
                    }
                )
                continue
            observed = _mapping(entry.get("properties"), "library item properties")
            if not matches_declared(mirror, observed):
                conflicts.append(
                    {
                        "id": item_id,
                        "kind": kind,
                        "reason": "declared mirror differs from the live library item",
                    }
                )
    return conflicts


def unmanaged_sheet_ids(spec: FrontendSpec) -> dict[str, set[str]]:
    """Map each managed sheet ID to the object IDs it declares as unmanaged."""
    validated = parse_spec(spec.model_dump())
    result: dict[str, set[str]] = {}
    for sheet_key, sheet in validated.resolved_sheets():
        if not sheet.unmanaged:
            continue
        sheet_id = sheet.id or f"{validated.app}__sheet__{sheet_key}"
        result[sheet_id] = {entry.id for entry in sheet.unmanaged}
    return result


def sheet_bounds_are_engine_owned(live_properties: dict[str, Any]) -> bool:
    """Whether the sheet's layout makes a cell's percent bounds non-derivable.

    A responsive sheet with its own height, or one using the large grid resolution,
    maps rows to percentages its own way: a cell with ``rowspan: 1`` can be 6.55% tall
    where ``100 / rows`` says 3.03%. The specification still owns col/row/colspan and
    rowspan, so those stay compared; only the projection is taken from live.
    """
    layout = live_properties.get("layoutOptions")
    if isinstance(layout, dict) and (
        layout.get("sheetMode") == "RESPONSIVE" or layout.get("gridResolution")
    ):
        return True
    return "gridResolution" in live_properties or "height" in live_properties


def adopt_engine_bounds(
    declared_cells: list[Any], live_cells: list[Any], live_properties: dict[str, Any]
) -> None:
    """Copy live percent bounds onto declared cells that the Engine re-projects."""
    if not sheet_bounds_are_engine_owned(live_properties):
        return
    live_by_name = {
        cell.get("name"): cell
        for cell in live_cells
        if isinstance(cell, dict) and isinstance(cell.get("bounds"), dict)
    }
    for cell in declared_cells:
        if not isinstance(cell, dict):
            continue
        live = live_by_name.get(cell.get("name"))
        if live is not None and all(
            field in cell and field in live and cell[field] == live[field]
            for field in ("col", "row", "colspan", "rowspan")
        ):
            cell["bounds"] = copy.deepcopy(live["bounds"])


def preserve_unmanaged_cells(
    desired_properties: dict[str, Any],
    live_properties: dict[str, Any],
    unmanaged_ids: set[str],
) -> dict[str, Any]:
    """Return sheet properties whose cells keep declared-unmanaged objects verbatim.

    Cell arrays are atomic ownership units, so replacing them would silently drop an
    object qlix never owned. Preserved cells come from live unchanged; everything else
    is exactly what the specification declares.
    """
    cells = desired_properties.get("cells")
    live_cells = live_properties.get("cells")
    if not isinstance(cells, list) or not isinstance(live_cells, list):
        return desired_properties
    if not unmanaged_ids:
        # No preserved cells to interleave; only the Engine's own geometry applies.
        geometry_adjusted = copy.deepcopy(cells)
        adopt_engine_bounds(geometry_adjusted, live_cells, live_properties)
        if geometry_adjusted == cells:
            return desired_properties
        merged_geometry = dict(desired_properties)
        merged_geometry["cells"] = geometry_adjusted
        return merged_geometry
    declared = {cell["name"]: cell for cell in cells if isinstance(cell, dict) and "name" in cell}
    preserved = 0
    ordered: list[dict[str, Any]] = []
    for live_cell in live_cells:
        if not isinstance(live_cell, dict):
            return desired_properties
        name = live_cell.get("name")
        if name in declared:
            ordered.append(copy.deepcopy(declared.pop(name)))
        elif name in unmanaged_ids:
            # Cells are an ordered, atomic ownership unit: a preserved cell keeps its
            # live slot so the live order survives the merge.
            ordered.append(copy.deepcopy(live_cell))
            preserved += 1
    if not preserved:
        # Unmanaged sheet children need not have a cell, but declared cells may
        # still carry engine-owned geometry.
        return preserve_unmanaged_cells(desired_properties, live_properties, set())
    ordered.extend(
        declared[cell["name"]]
        for cell in cells
        if isinstance(cell, dict) and cell.get("name") in declared
    )
    adopt_engine_bounds(ordered, live_cells, live_properties)
    merged = dict(desired_properties)
    merged["cells"] = ordered
    return merged


def _apply_unmanaged_cells(
    desired: dict[str, dict[str, Any]], actual: dict[str, Any], ids_by_sheet: dict[str, set[str]]
) -> None:
    """Apply preserved cells and Engine-owned geometry to every declared sheet."""
    for sheet_id, want in desired.items():
        if want["kind"] != "sheet":
            continue
        live = actual.get(sheet_id)
        if live is None:
            continue
        want["properties"] = preserve_unmanaged_cells(
            want["properties"], live["properties"], ids_by_sheet.get(sheet_id, set())
        )


def _unmanaged_closure(actual: dict[str, Any], roots: set[str]) -> set[str]:
    """Extend declared-unmanaged IDs with their live descendants.

    A nested child (a filter pane's listbox, a container's chart) is owned by whoever
    owns its parent: declaring the parent unmanaged cannot leave the child looking
    undeclared.
    """
    if not roots:
        return set()
    closure = set(roots)
    changed = True
    while changed:
        changed = False
        for key, entity in actual.items():
            if key in closure:
                continue
            if _parent(entity) in closure:
                closure.add(key)
                changed = True
    return closure


def _sheet_subtree(index: dict[str, dict[str, Any]], sheet_id: str) -> set[str]:
    """Return a sheet ID and every entity nested anywhere beneath it."""
    return {
        key for key, entity in index.items() if key == sheet_id or entity.get("sheetId") == sheet_id
    }


def _mentions_retired_id(text: str, target: str) -> bool:
    """Whether an Engine property string names a retiring ID as a token."""
    if text == target:
        return True
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(target)}(?![A-Za-z0-9_-])", text) is not None


def _retire_reference_paths(value: Any, targets: set[str], path: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.extend(_retire_reference_paths(item, targets, _pointer(path, str(key))))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_retire_reference_paths(item, targets, _pointer(path, str(index))))
    elif isinstance(value, str):
        for target in sorted(targets):
            if _mentions_retired_id(value, target):
                found.append((path, target))
    return found


def _retire_inbound_references(
    actual: dict[str, dict[str, Any]],
    retired_subtree: set[str],
    retiring_subtrees: set[str],
) -> list[dict[str, Any]]:
    """Report live objects outside the retiring set that name a retiring ID."""
    targets = {key for key in retired_subtree}
    references: list[dict[str, Any]] = []
    for key in sorted(actual):
        if key in retiring_subtrees:
            continue
        entity = actual[key]
        seen: set[tuple[str, str]] = set()
        for path, target in _retire_reference_paths(entity["properties"], targets):
            if (path, target) in seen:
                continue
            seen.add((path, target))
            references.append(
                {
                    "id": key,
                    "kind": entity["kind"],
                    "sheetId": entity.get("sheetId"),
                    "path": path,
                    "target": target,
                }
            )
    return references


def _plan_entities(
    desired: dict[str, dict[str, Any]],
    previous: dict[str, dict[str, Any]],
    actual: dict[str, Any],
    complete_library: bool,
    unmanaged: dict[str, set[str]] | None = None,
    retire_sheets: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Plan one entry per desired, previously-owned, or explicitly retired entity."""
    retire_ids = set(retire_sheets or ())
    retired_previous_subtrees: dict[str, set[str]] = {}
    retired_previous_ids: set[str] = set()
    for sheet_id in sorted(retire_ids):
        old = previous.get(sheet_id)
        if old is not None and old["kind"] == "sheet":
            subtree = _sheet_subtree(previous, sheet_id)
            retired_previous_subtrees[sheet_id] = subtree
            retired_previous_ids |= subtree
    normal_previous = {
        key: entity for key, entity in previous.items() if key not in retired_previous_ids
    }
    entities: list[dict[str, Any]] = []
    for key in sorted(desired.keys() | normal_previous.keys() | retire_ids):
        if key in retire_ids:
            old = previous.get(key)
            live = actual.get(key)
            if old is None and live is None:
                continue
            item: dict[str, Any] = {
                "id": key,
                "kind": "sheet",
                "sheetId": None,
                "action": "conflict",
                "changes": [],
                "reasons": [],
            }
            if old is None:
                item["reasons"].append("retired sheet is not owned by the explicit baseline")
            elif old["kind"] != "sheet":
                item["kind"] = old["kind"]
                item["reasons"].append("retire_sheets target is not a sheet in the baseline")
            elif live is None:
                item["reasons"].append(
                    "previously-owned retired sheet is missing from snapshot (drift)"
                )
            elif live["kind"] != "sheet" or live.get("sheetId") is not None:
                item["reasons"].append("live retirement target is not a top-level sheet")
            else:
                drift = _owned_differences(old["properties"], live["properties"])
                if drift:
                    item["reasons"].append("baseline-owned properties changed in snapshot (drift)")
                    item["drift"] = drift
                else:
                    old_children = retired_previous_subtrees[key] - {key}
                    live_subtree = _sheet_subtree(actual, key)
                    live_children = live_subtree - {key}
                    missing = sorted(old_children - live_children)
                    extra = sorted(live_children - old_children)
                    changed = sorted(
                        child
                        for child in old_children & live_children
                        if previous[child]["kind"] != actual[child]["kind"]
                        or _parent(previous[child]) != _parent(actual[child])
                    )
                    child_drift = {
                        child: drift
                        for child in sorted(old_children & live_children)
                        if (
                            drift := _owned_differences(
                                previous[child]["properties"], actual[child]["properties"]
                            )
                        )
                    }
                    if missing:
                        item["reasons"].append("retired sheet baseline children are missing")
                        item["missingChildren"] = missing
                    if extra:
                        item["reasons"].append(
                            "retired sheet contains children not declared by the baseline"
                        )
                        item["unmanagedChildren"] = extra
                    if changed:
                        item["reasons"].append(
                            "retired sheet child kinds or parents differ from the baseline"
                        )
                        item["changedChildren"] = changed
                    if child_drift:
                        item["reasons"].append(
                            "baseline-owned descendant properties changed in snapshot (drift)"
                        )
                        item["descendantDrift"] = child_drift
                    if not (missing or extra or changed or child_drift):
                        retiring_subtrees: set[str] = set()
                        for other_id in retire_ids:
                            other = actual.get(other_id)
                            if (
                                other is not None
                                and other["kind"] == "sheet"
                                and other.get("sheetId") is None
                            ):
                                retiring_subtrees |= _sheet_subtree(actual, other_id)
                        references = _retire_inbound_references(
                            actual, live_subtree, retiring_subtrees
                        )
                        if references:
                            item["reasons"].append(
                                "retired sheet is referenced by other live objects"
                            )
                            item["references"] = references
                        else:
                            item["action"] = "retire"
                            item["descendants"] = sorted(live_children)
            entities.append(item)
            continue
        want, old, live = desired.get(key), previous.get(key), actual.get(key)
        identity = want or old
        if identity is None:
            raise PlanningError(f"Missing target/baseline entity for {key}.")
        item = {k: identity[k] for k in ("id", "kind", "sheetId")}
        if "parentId" in identity:
            item["parentId"] = identity["parentId"]
        item.update(action="conflict", changes=[], reasons=[])
        if want is None:
            item["reasons"].append(
                "previously-owned entity removed from spec; deletion is not supported"
            )
        elif live is None:
            if old is not None:
                item["reasons"].append("previously-owned entity missing from snapshot (drift)")
            elif want["kind"] in {"measure", "dimension"} and not complete_library:
                item["reasons"].append(
                    "library inventory incomplete; absence cannot be established"
                )
            else:
                item.update(action="create", properties=copy.deepcopy(want["properties"]))
                item["changes"] = _changes(None, want["properties"], False, True)
        elif old is None:
            item["reasons"].append("existing ID is not owned by the explicit baseline")
        elif (live["kind"], live["sheetId"], _parent(live)) != (
            want["kind"],
            want["sheetId"],
            _parent(want),
        ):
            item["reasons"].append("existing ID has a different kind or parent sheet/object")
        elif {live["properties"]["qInfo"]["qType"], want["properties"]["qInfo"]["qType"]} == {
            "table",
            "sn-table",
        }:
            item["reasons"].append(
                "in-place conversion between legacy and native tables is not supported"
            )
        else:
            drift = _owned_differences(old["properties"], live["properties"])
            if drift:
                item["reasons"].append("baseline-owned properties changed in snapshot (drift)")
                item["drift"] = drift
            else:
                merged, conflicts = _merge_target(
                    want["properties"],
                    live["properties"],
                    old.get("ownedProperties", old["properties"]),
                    previous_observed=old["properties"],
                )
                if conflicts:
                    item["reasons"].append(
                        "desired properties would overwrite previously-unmanaged values"
                    )
                    item["collisions"] = conflicts
                else:
                    _retire_named_button_target(
                        want["properties"], old.get("ownedProperties", old["properties"]), merged
                    )
                    changes = _changes(live["properties"], merged)
                    item.update(action="update" if changes else "noop", changes=changes)
                    if changes:
                        item["properties"] = merged
        if want is not None and want["kind"] == "sheet" and live is not None:
            desired_children = {k for k, e in desired.items() if e["sheetId"] == key}
            declared_unmanaged = _unmanaged_closure(actual, (unmanaged or {}).get(key, set()))
            extra_children = sorted(
                k
                for k, e in actual.items()
                if e["sheetId"] == key and k not in desired_children and k not in declared_unmanaged
            )
            if extra_children:
                item.update(action="conflict")
                item.pop("properties", None)
                item["reasons"].append(
                    "target sheet contains children not declared by desired spec"
                )
                item["unmanagedChildren"] = extra_children
            live_cells = {cell["name"] for cell in live["properties"].get("cells", [])}
            hidden_children = sorted(
                child_id
                for child_id, child in actual.items()
                if child["kind"] == "object"
                and _parent(child) == key
                and child_id not in live_cells
            )
            if hidden_children:
                item.update(action="conflict")
                item.pop("properties", None)
                item["reasons"].append(
                    "target sheet has hidden/non-cell children; apply refuses it"
                )
                item["hiddenChildren"] = hidden_children
        if want is not None and want["kind"] == "object" and live is not None:
            declared_children = {k for k, e in desired.items() if _parent(e) == key}
            extra_children = sorted(
                k for k, e in actual.items() if _parent(e) == key and k not in declared_children
            )
            if extra_children:
                item.update(action="conflict")
                item.pop("properties", None)
                item["reasons"].append("target object contains undeclared children")
                item["unmanagedChildren"] = extra_children
        if item["action"] == "update" and item["kind"] in {"measure", "dimension"}:
            consumers = _unmanaged_consumers(key, actual, previous)
            if consumers:
                item.update(action="conflict")
                item.pop("properties", None)
                item["reasons"].append("owned master is referenced by unmanaged visualizations")
                item["referencedBy"] = consumers
        entities.append(item)
    return entities


def _apply_ancestor_blocks(entities: list[dict[str, Any]]) -> None:
    """Record, per entity, the conflicting ancestors that block it."""
    by_id = {item["id"]: item for item in entities}
    for item in entities:
        blocked = []
        seen = {item["id"]}
        parent = _parent(item)
        while parent is not None:
            if parent in seen:
                raise PlanningError("Cycle in planned ancestor graph.")
            seen.add(parent)
            ancestor = by_id.get(parent)
            if ancestor is None:
                break
            if ancestor["action"] == "conflict":
                blocked.append(parent)
            parent = _parent(ancestor)
        if blocked:
            item["blockedBy"] = blocked


def _block_unresolved_conflicts(
    entities: list[dict[str, Any]], normalized_inspection_conflicts: list[dict[str, Any]]
) -> None:
    """Refuse partial writes while an Engine/sheet ownership conflict is unresolved."""
    if normalized_inspection_conflicts:
        # The app-wide mutation preflight relies on a complete, unambiguous ownership
        # graph. Preserve the inventory for review, but do not permit partial writes.
        for item in entities:
            if item["action"] in {"create", "update", "retire"}:
                item["action"] = "conflict"
                item.pop("properties", None)
                item.pop("descendants", None)
                item["reasons"].append(
                    "unresolved Engine/sheet ownership conflict blocks app-wide changes"
                )


def plan_frontend(
    spec: FrontendSpec,
    snapshot: dict[str, Any],
    *,
    app_id: str,
    baseline: dict[str, Any] | None = None,
    library_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a deterministic offline review plan. No live safety claim or implicit deletion.

    A baseline is explicitly bound to the physical app and previous YAML spec.
    IDs/prefixes alone NEVER establish ownership. Only IDs listed in ``retire_sheets``
    can produce an explicit retire action; omitting a previously owned sheet still
    conflicts. A conflict-free plan still requires complete live enumeration and
    guards before any future write.
    """
    app_id = _identifier(app_id, "app_id")
    snapshot = _mapping(snapshot, "snapshot")
    # Validate JSON representations before traversing potentially cyclic input.
    input_hashes = {
        "snapshot": _hash(snapshot),
        "baseline": _hash(baseline),
        "library": _hash(library_snapshot),
    }
    target = compile_spec(spec)
    desired = _target_index(target)
    previous = _resolve_baseline(baseline, app_id, spec, desired)
    if library_snapshot is not None:
        library_snapshot = _mapping(library_snapshot, "library snapshot")
    normalized_inspection_conflicts = _normalize_inspection_conflicts(snapshot)
    actual, complete_library = _snapshot_index(
        snapshot, library_snapshot, app_id, normalized_inspection_conflicts
    )
    reference_issues = reference_conflicts(spec, library_snapshot)
    _apply_unmanaged_cells(desired, actual, unmanaged_sheet_ids(spec))
    entities = _plan_entities(
        desired,
        previous,
        actual,
        complete_library,
        unmanaged_sheet_ids(spec),
        retire_sheets=set(spec.retire_sheets),
    )
    _apply_ancestor_blocks(entities)
    _block_unresolved_conflicts(entities, normalized_inspection_conflicts)
    conflicts = sum(item["action"] == "conflict" for item in entities)
    plan: dict[str, Any] = {
        "schemaVersion": 1,
        "appId": app_id,
        "app": spec.app,
        "status": (
            "conflicts"
            if conflicts or normalized_inspection_conflicts or reference_issues
            else "reviewable"
        ),
        "offlineOnly": True,
        "hashes": {**input_hashes, "target": _hash(target)},
        "entities": entities,
        "summary": {
            action: sum(item["action"] == action for item in entities)
            for action in ("create", "update", "retire", "noop", "conflict")
        },
        "unmanaged": [
            {k: actual[key][k] for k in ("id", "kind", "sheetId", "parentId") if k in actual[key]}
            for key in sorted(actual.keys() - previous.keys())
        ],
        "inspectionConflicts": normalized_inspection_conflicts,
        "referenceConflicts": reference_issues,
        "limitations": [
            *(
                [
                    "Referenced library items were not compared: no library inventory "
                    "was supplied, so a missing or drifted reference cannot be detected."
                ]
                if reference_mirrors(spec) and library_snapshot is None
                else []
            ),
            "Offline snapshots and ownership claims are not live verification or approval.",
            "inspect_app enumerates cells, not hidden/non-cell children or every generic object ID.",
            "Future apply must enumerate live global IDs/children/masters and recheck all preconditions.",
            "Only ordered arrays with unique stable member identities are recursively merged; structural or unidentified arrays remain atomic.",
            "Retirement is limited to explicitly listed, previously owned sheets with no unowned children or inbound references from listed generic objects and masters; bookmarks and variables are not scanned.",
        ],
    }
    plan["planHash"] = _hash(plan)
    return plan


def explain_update_causes(review: dict[str, Any]) -> dict[str, str]:
    """Explain updates from an already generated review; never modify its hashed plan.

    Compare two transitions: live -> current compiler with old YAML -> reviewed result.
    Reuse planning's ownership-aware merge rather than diffing raw compiler defaults.
    """
    updates = [row for row in review["plan"]["entities"] if row["action"] == "update"]
    if not updates:
        return {}
    baseline = review["baseline"]
    app = review["plan"]["appId"]
    spec = parse_spec(baseline["spec"])
    compiled = _target_index(compile_spec(spec))
    # Validation overlays historical observations on the target for unchanged YAML.
    # Keep a separate, unmodified current target for the upgrade counterfactual.
    normalized = copy.deepcopy(compiled)
    previous = _resolve_baseline(baseline, app, spec, normalized)
    historical = False
    if "observedProperties" in baseline:
        try:
            ownership_baseline(spec, app, baseline["observedProperties"])
        except PlanningError:
            # _resolve_baseline accepted this evidence via the frozen compiler.
            historical = True
    intermediate = compiled if historical else normalized
    live, complete = _snapshot_index(review["snapshot"], review["library"], app)
    unmanaged = unmanaged_sheet_ids(spec)
    _apply_unmanaged_cells(intermediate, live, unmanaged)
    rows = {e["id"]: e for e in _plan_entities(intermediate, previous, live, complete, unmanaged)}
    causes = {}
    for update in updates:
        key = update["id"]
        old = rows.get(key, {})
        if old.get("action") == "noop":
            cause = "YAML edit"
        elif old.get("action") == "update":
            cause = "compiler upgrade" if historical else "baseline reconciliation"
            if _changes(old["properties"], update["properties"]):
                cause += " + YAML edit"
        else:
            cause = "cannot isolate cause; inspect the review"
        causes[key] = cause
    return causes
