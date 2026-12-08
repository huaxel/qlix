"""Declare live objects in a scaffolded specification when qlix can reproduce them.

The scaffold starts from a saved ``qlix app export``. For each object this module
builds the closest DSL declaration, compiles it, and compares the compiled
properties with what the app actually holds. Only a declaration that reproduces
the live object is kept; anything else is demoted to ``unmanaged`` and reported.

That comparison is the contract: this converter never claims an object it cannot
reproduce exactly, so a scaffolded specification is either adoptable as written or
honest about what stayed unmanaged. Nothing here connects to Qlik.
"""

from __future__ import annotations

import json
from typing import Any

from .dsl.compiler import FORMAT_MAP, compile_spec
from .dsl.planner import matches_declared, without_generated_ids
from .dsl.spec import QlikSpecError, parse_spec

#: Engine visualization type -> DSL object type, for shapes this converter handles.
_DECLARABLE = {
    "barchart": "bar",
    "linechart": "line",
    "piechart": "pie",
    "text-image": "text",
    "table": "table",
    "filterpane": "filter",
    "pivot-table": "pivot",
    "kpi": "kpi",
}

#: Bar grouping as stored by the compiler/native client -> DSL grouping preset.
_BAR_GROUPING = {"grouped": "grouped", "stacked": "stacked", "percentStacked": "percent"}

#: qlix preset number formats, keyed by the qType/decimal/shape it produces.
_FORMAT_BY_VALUE = {json.dumps(value, sort_keys=True): name for name, value in FORMAT_MAP.items()}

_CARDINAL = ("col", "row", "colspan", "rowspan")


def _label(entry: dict[str, Any]) -> str:
    labels = entry.get("qDef", {}).get("qFieldLabels") or []
    return labels[0] if labels and isinstance(labels[0], str) else ""


def _definition(entry: dict[str, Any]) -> tuple[str, str]:
    """Return ('field'|'expression', value) for one cube dimension or measure."""
    definition = entry.get("qDef") or {}
    fields = definition.get("qFieldDefs") or []
    if definition.get("qDef"):
        return "expression", definition["qDef"]
    if fields and isinstance(fields[0], str) and fields[0]:
        return ("expression", fields[0]) if fields[0].startswith("=") else ("field", fields[0])
    raise _Skip("no field or expression")


class ScaffoldError(ValueError):
    """The specification cannot be produced at all."""


class _Skip(Exception):
    """This object cannot be reproduced; report it rather than guess."""


def _number_format(definition: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return a qlix format preset plus a verbatim override when the live one differs."""
    raw = definition.get("qNumFormat") or {}
    if not raw:
        return "decimal", None
    matched = _FORMAT_BY_VALUE.get(json.dumps(raw, sort_keys=True))
    if matched is not None:
        return matched, None
    allowed = {"qType", "qnDec", "qUseThou", "qFmt", "qDec", "qThou"}
    override = {key: value for key, value in raw.items() if key in allowed}
    if "qType" not in override:
        raise _Skip("unrecognised number format")
    return "decimal", override


class ObjectBuilder:
    """Accumulate dimensions and measures once, keyed by what they declare."""

    def __init__(self, app: str) -> None:
        self.app = app
        self.dimensions: dict[str, dict[str, Any]] = {}
        self.measures: dict[str, dict[str, Any]] = {}
        self._dimension_keys: dict[str, str] = {}
        self._measure_keys: dict[str, str] = {}

    def dimension(
        self, entry: dict[str, Any], library: dict[str, Any], label_override: str | None = None
    ) -> str:
        library_id = entry.get("qLibraryId")
        if library_id:
            master = library.get(library_id) or {}
            properties = master.get("properties") or {}
            meta = properties.get("qMetaDef") or {}
            dim = properties.get("qDim") or {}
            specification: dict[str, Any] = {
                "library_id": library_id,
                "label": label_override or meta.get("title") or _label(entry),
            }
            kind, value = _definition({"qDef": dim})
            specification[kind] = value
            if dim.get("qLabelExpression"):
                specification["label_expression"] = dim["qLabelExpression"]
            if meta.get("description") is not None:
                specification["description"] = meta["description"]
            if meta.get("tags"):
                specification["tags"] = meta["tags"]
            if kind == "expression":
                specification["field_dependencies"] = []
            cache_key = json.dumps(specification, sort_keys=True)
            if cache_key in self._dimension_keys:
                return self._dimension_keys[cache_key]
            key = self.unique("dim", specification["label"] or "dimension", self.dimensions)
            self.dimensions[key] = specification
            self._dimension_keys[cache_key] = key
            return key
        kind, value = _definition(entry)
        specification = {kind: value, "label": label_override or _label(entry), "inline": True}
        if kind == "expression":
            specification["field_dependencies"] = []
        if (entry.get("qDef") or {}).get("qLabelExpression"):
            specification["label_expression"] = entry["qDef"]["qLabelExpression"]
        cache_key = json.dumps(specification, sort_keys=True)
        if cache_key in self._dimension_keys:
            return self._dimension_keys[cache_key]
        key = self.unique("dim", _label(entry) or value.lstrip("="), self.dimensions)
        self.dimensions[key] = specification
        self._dimension_keys[cache_key] = key
        return key

    def measure(self, entry: dict[str, Any], library: dict[str, Any]) -> str:
        definition = entry.get("qDef") or {}
        library_id = entry.get("qLibraryId")
        if library_id:
            master = library.get(library_id) or {}
            properties = master.get("properties") or {}
            meta = properties.get("qMetaDef") or {}
            measure = properties.get("qMeasure") or {}
            preset, override = _number_format(measure)
            # Keep custom master formats verbatim. Reconciliation demotes the chart
            # if its local representation cannot express the same format.
            if definition.get("qNumFormat") and measure.get("qNumFormat"):
                override = measure["qNumFormat"]
            specification = {
                "library_id": library_id,
                "label": meta.get("title") or measure.get("qLabel") or "",
                "expression": measure.get("qDef") or "1",
                "format": preset,
            }
            if override is not None:
                specification["number_format"] = override
            cache_key = json.dumps(specification, sort_keys=True)
            if cache_key in self._measure_keys:
                return self._measure_keys[cache_key]
            key = self.unique("meas", specification["label"] or "measure", self.measures)
            self.measures[key] = specification
            self._measure_keys[cache_key] = key
            return key
        preset, override = _number_format(definition)
        specification = {
            "expression": definition.get("qDef") or "1",
            "label": definition.get("qLabel") or "",
            "format": preset,
            "inline": True,
        }
        if override is not None:
            specification["number_format"] = override
        cache_key = json.dumps(specification, sort_keys=True)
        if cache_key in self._measure_keys:
            return self._measure_keys[cache_key]
        key = self.unique("meas", specification["label"] or "measure", self.measures)
        self.measures[key] = specification
        self._measure_keys[cache_key] = key
        return key

    def unique(self, prefix: str, hint: str, used: dict[str, Any]) -> str:
        slug = "".join(
            character if character.isascii() and character.isalnum() else "_"
            for character in hint.casefold()
        ).strip("_")
        slug = "_".join(part for part in slug.split("_") if part)[:40] or prefix
        if slug[0].isdigit():
            slug = f"{prefix}_{slug}"
        key, suffix = slug, 2
        while key in used:
            key = f"{slug}_{suffix}"
            suffix += 1
        return key


def _text_properties(properties: dict[str, Any]) -> dict[str, Any]:
    declaration: dict[str, Any] = {"type": "text"}
    markdown = properties.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise _Skip("text tile without markdown")
    declaration["markdown"] = markdown
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _common(
    declaration: dict[str, Any], properties: dict[str, Any], *, emits_show_details: bool
) -> None:
    """Copy the flags a declarable object declares, per type.

    Only the table and pivot compilers emit ``showDetails``; declaring it elsewhere is
    refused, so it is copied only where it is written.
    """
    if emits_show_details:
        declaration["show_details"] = bool(properties.get("showDetails", True))
    declaration["show_titles"] = bool(properties.get("showTitles", False))
    title = properties.get("title")
    if isinstance(title, dict) and title.get("qStringExpression"):
        declaration["title_expression"] = title["qStringExpression"]["qExpr"]
    elif isinstance(title, str) and title:
        declaration["title"] = title


def _cube_arguments(
    builder: ObjectBuilder, cube: dict[str, Any], library: dict[str, Any]
) -> tuple[list[str], list[str]]:
    dimensions = [builder.dimension(entry, library) for entry in cube.get("qDimensions") or []]
    measures = [builder.measure(entry, library) for entry in cube.get("qMeasures") or []]
    if not dimensions:
        raise _Skip("object without dimensions")
    return dimensions, measures


def _sort_criterion(entry: dict[str, Any]) -> dict[str, Any]:
    """Translate one live sort criterion into the declared form."""
    criteria = (entry.get("qDef") or {}).get("qSortCriterias") or []
    criterion = criteria[0] if criteria else {}
    direction = "desc" if criterion.get("qSortByLoadOrder") == -1 else None
    for key in ("qSortByNumeric", "qSortByAscii", "qSortByFrequency", "qSortByExpression"):
        if key in criterion:
            direction = "desc" if criterion[key] == -1 else "asc"
            break
    if "qSortByExpression" in criterion:
        expression = (criterion.get("qExpression") or {}).get("qv")
        if not isinstance(expression, str):
            raise _Skip("expression criterion without a value")
        declared: dict[str, Any] = {"expression": expression}
        if direction:
            declared["direction"] = direction
        return declared
    keys = {"qSortByNumeric", "qSortByAscii", "qSortByFrequency"}
    present = keys & set(criterion)
    if present == {"qSortByNumeric", "qSortByAscii"}:
        mode = "auto"
    elif present == {"qSortByNumeric"}:
        mode = "numeric"
    elif present == {"qSortByAscii"}:
        mode = "ascii"
    elif present == {"qSortByFrequency"}:
        mode = "frequency"
    elif not present:
        mode = "load_order"
    else:
        raise _Skip("unrecognised sort criterion")
    declared = {"mode": mode}
    if direction:
        declared["direction"] = direction
    return declared


def _filter_declaration(
    builder: ObjectBuilder,
    properties: dict[str, Any],
    children: list[dict[str, Any]],
    library: dict[str, Any],
) -> dict[str, Any]:
    if not children:
        raise _Skip("filter pane without child listboxes")
    dimensions: list[str] = []
    listbox_ids: dict[str, str] = {}
    listbox_options: dict[str, dict[str, Any]] = {}
    for child in children:
        child_properties = child.get("properties") or {}
        list_object = child_properties.get("qListObjectDef") or {}
        library_id = list_object.get("qLibraryId")
        definition = list_object.get("qDef") or {}
        entry: dict[str, Any] = {"qLibraryId": library_id, "qDef": definition}
        if not library_id and not definition.get("qFieldDefs"):
            raise _Skip("child listbox without a field or library ID")
        title = child_properties.get("title")
        key = builder.dimension(entry, library)
        dimensions.append(key)
        if isinstance(title, dict):
            expression = (title.get("qStringExpression") or {}).get("qExpr")
            if isinstance(expression, str) and expression:
                listbox_options.setdefault(key, {})["title_expression"] = expression
        elif isinstance(title, str) and title.strip():
            # The child's own title, independent of the dimension's field labels.
            listbox_options.setdefault(key, {})["title"] = title
        child_id = (child_properties.get("qInfo") or {}).get("qId")
        if not isinstance(child_id, str) or not child_id:
            raise _Skip("child listbox without an ID")
        listbox_ids[key] = child_id
    declaration: dict[str, Any] = {
        "type": "filter",
        "dimensions": dimensions,
        "listbox_ids": listbox_ids,
    }
    if listbox_options:
        declaration["listbox_options"] = listbox_options
    version = properties.get("version")
    if isinstance(version, str) and version:
        declaration["renderer_version"] = version
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _pivot_declaration(
    builder: ObjectBuilder, properties: dict[str, Any], library: dict[str, Any]
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    if not measures:
        raise _Skip("pivot without a measure")
    left = cube.get("qNoOfLeftDims")
    if not isinstance(left, int) or left < 1 or left >= len(dimensions):
        raise _Skip("pivot without a column dimension")
    declaration: dict[str, Any] = {
        "type": "pivot",
        "row_dimensions": dimensions[:left],
        "column_dimensions": dimensions[left:],
        "measure": measures[0],
    }
    if len(measures) > 1:
        raise _Skip("pivot with more than one measure")
    entries = cube.get("qDimensions") or []
    auto_sort = {}
    criteria = {}
    for key, entry in zip(dimensions, entries, strict=True):
        auto_sort[key] = bool((entry.get("qDef") or {}).get("autoSort", True))
        criteria[key] = _sort_criterion(entry)
    declaration["dimension_auto_sort"] = auto_sort
    declaration["pivot_sort_criterion"] = criteria
    _common(declaration, properties, emits_show_details=True)
    return declaration


def _table_declaration(
    builder: ObjectBuilder, properties: dict[str, Any], library: dict[str, Any]
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    declaration: dict[str, Any] = {"type": "table", "dimensions": dimensions}
    if measures:
        if len(measures) > 1:
            raise _Skip("table with more than one measure")
        declaration["measure"] = measures[0]
    totals = properties.get("totals") or {}
    if totals.get("label"):
        declaration["table_totals_label"] = totals["label"]
    if totals.get("position") and totals["position"] != "noTotals":
        declaration["table_totals_position"] = totals["position"]
    _common(declaration, properties, emits_show_details=True)
    return declaration


_KPI_FONT = {"S": "small", "M": "medium", "L": "large"}


def _kpi_declaration(
    builder: ObjectBuilder, properties: dict[str, Any], library: dict[str, Any]
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    if cube.get("qDimensions"):
        raise _Skip("KPI with dimensions")
    entries = cube.get("qMeasures") or []
    if len(entries) != 1:
        raise _Skip("KPI without exactly one measure")
    if properties.get("useLink"):
        # A sheet link is a reference into this app's sheet IDs; declaring it would
        # claim a target this converter does not resolve.
        raise _Skip("KPI with a sheet link")
    declaration: dict[str, Any] = {
        "type": "kpi",
        "measure": builder.measure(entries[0], library),
    }
    version = properties.get("version")
    if isinstance(version, str) and version:
        declaration["renderer_version"] = version
    behavior = properties.get("layoutBehavior")
    if behavior in ("relative", "responsive"):
        declaration["layout_behavior"] = behavior
    align = properties.get("textAlign")
    if align in ("left", "center", "right"):
        declaration["kpi_text_align"] = align
    if isinstance(properties.get("showMeasureTitle"), bool):
        declaration["kpi_show_measure_title"] = properties["showMeasureTitle"]
    font = properties.get("fontSize")
    if font in _KPI_FONT:
        declaration["kpi_font_size"] = _KPI_FONT[font]
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _axis_declaration(
    dsl_type: str,
    builder: ObjectBuilder,
    properties: dict[str, Any],
    library: dict[str, Any],
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    if dsl_type == "bar":
        if len(dimensions) != 1 or not measures:
            raise _Skip(
                f"bar chart shape ({len(dimensions)} dimensions, {len(measures)} measures) "
                "is not representable"
            )
    elif dsl_type == "line":
        if not 1 <= len(dimensions) <= 2 or not measures:
            raise _Skip(
                f"line chart shape ({len(dimensions)} dimensions, {len(measures)} measures) "
                "is not representable"
            )
        if len(dimensions) == 2 and len(measures) != 1:
            raise _Skip("a two-dimension line chart requires exactly one measure")
    elif dsl_type == "pie" and (len(dimensions) != 1 or len(measures) != 1):
        raise _Skip(
            f"pie chart shape ({len(dimensions)} dimensions, {len(measures)} measures) "
            "is not representable"
        )
    declaration: dict[str, Any] = {"type": dsl_type}
    if len(dimensions) == 1:
        declaration["dimension"] = dimensions[0]
    else:
        declaration["dimensions"] = dimensions
    if len(measures) == 1:
        declaration["measure"] = measures[0]
    else:
        declaration["measures"] = measures
    if dsl_type == "bar" and len(measures) >= 2:
        declared = properties.get("barGrouping")
        raw = declared.get("grouping") if isinstance(declared, dict) else None
        grouping = _BAR_GROUPING.get(raw) if isinstance(raw, str) else None
        if grouping is None and cube.get("qMode") == "S":
            grouping = "stacked"
        if grouping is not None:
            declaration["grouping"] = grouping
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _declaration_for(
    builder: ObjectBuilder,
    cell: dict[str, Any],
    live: dict[str, Any],
    library: dict[str, Any],
) -> dict[str, Any]:
    properties = live.get("properties") or {}
    info = properties.get("qInfo") or {}
    kind = info.get("qType")
    dsl_type = _DECLARABLE.get(kind) if isinstance(kind, str) else None
    if dsl_type is None:
        raise _Skip(f"unsupported object type {kind!r}")
    if dsl_type in ("bar", "line", "pie"):
        declaration = _axis_declaration(dsl_type, builder, properties, library)
    elif dsl_type == "text":
        declaration = _text_properties(properties)
    elif dsl_type == "filter":
        declaration = _filter_declaration(builder, properties, live.get("children") or [], library)
    elif dsl_type == "pivot":
        declaration = _pivot_declaration(builder, properties, library)
    elif dsl_type == "kpi":
        declaration = _kpi_declaration(builder, properties, library)
    else:
        declaration = _table_declaration(builder, properties, library)
    declaration["id"] = cell["name"]
    declaration["position"] = [cell[key] for key in _CARDINAL]
    return declaration


def _position(cell: dict[str, Any]) -> list[int]:
    try:
        return [int(cell[key]) for key in _CARDINAL]
    except (KeyError, TypeError, ValueError):
        raise _Skip("cell without integer geometry") from None


def declare_sheet_objects(
    sheet: dict[str, Any],
    index: dict[str, dict[str, Any]],
    library: dict[str, Any],
    builder: ObjectBuilder,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Return declared objects for one sheet plus one report row per attempt."""
    cells = ((sheet.get("properties") or {}).get("cells")) or []
    declared: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for cell in cells:
        if not isinstance(cell, dict) or not isinstance(cell.get("name"), str):
            raise _Skip("cell without a name")
        object_id = cell["name"]
        live = index.get(object_id) or {}
        try:
            _position(cell)
            declaration = _declaration_for(builder, cell, live, library)
            key = builder.unique("obj", object_id, declared)
            declared[key] = declaration
        except _Skip as exc:
            rows.append({"id": object_id, "status": str(exc)})
    return declared, rows


def _live_properties(index: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Flatten the export's object index to ``id -> properties``."""
    return {
        key: (value.get("properties") or {})
        for key, value in index.items()
        if isinstance(value, dict)
    }


def _compiled_objects(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    compiled = compile_spec(parse_spec(spec))
    objects: dict[str, dict[str, Any]] = {}
    for sheet in compiled["sheets"]:
        for child in sheet["children"]:
            objects[child["id"]] = child["properties"]
            for nested in child.get("children") or []:
                objects[nested["id"]] = nested["properties"]
    return objects


def _unmanaged_entry(object_id: str, live: dict[str, dict[str, Any]]) -> dict[str, str]:
    entry: dict[str, str] = {"id": object_id}
    actual = live.get(object_id)
    if isinstance(actual, dict):
        info = actual.get("qInfo")
        kind = info.get("qType") if isinstance(info, dict) else None
        if isinstance(kind, str) and kind:
            entry["type"] = kind
    return entry


def _demote_failures(
    spec: dict[str, Any],
    live: dict[str, dict[str, Any]],
    report: dict[str, str],
) -> bool:
    """Move every declaration that does not reproduce its live object to unmanaged."""
    try:
        compiled = _compiled_objects(spec)
    except (QlikSpecError, ValueError) as exc:
        # A specification that does not parse cannot be adopted. Demote everything once;
        # if nothing was left to demote, the failure is not about a single object.
        demoted_any = False
        for sheet in spec["sheets"].values():
            for key, declaration in list(sheet["objects"].items()):
                sheet["unmanaged"].append(_unmanaged_entry(declaration["id"], live))
                report[declaration["id"]] = f"invalid: {exc}"
                del sheet["objects"][key]
                demoted_any = True
        if not demoted_any:
            raise ScaffoldError(f"The scaffolded specification is invalid: {exc}") from exc
        return True
    demoted = False
    for sheet in spec["sheets"].values():
        for key, declaration in list(sheet["objects"].items()):
            object_id = declaration["id"]
            expected = compiled.get(object_id)
            actual = live.get(object_id)
            if expected is None:
                reason = "not compiled"
            elif actual is None:
                reason = "not in the export"
            elif matches_declared(without_generated_ids(expected), actual):
                continue
            else:
                reason = "does not reproduce the live object"
            sheet["unmanaged"].append(_unmanaged_entry(object_id, live))
            report[object_id] = reason
            del sheet["objects"][key]
            demoted = True
    return demoted


def _prune(spec: dict[str, Any]) -> None:
    """Drop dimensions and measures that no surviving declaration references."""
    used_dimensions: set[str] = set()
    used_measures: set[str] = set()
    for sheet in spec["sheets"].values():
        for declaration in sheet["objects"].values():
            if isinstance(declaration.get("dimension"), str):
                used_dimensions.add(declaration["dimension"])
            if isinstance(declaration.get("measure"), str):
                used_measures.add(declaration["measure"])
            used_measures.update(declaration.get("measures") or [])
            for field in ("dimensions", "row_dimensions", "column_dimensions"):
                used_dimensions.update(declaration.get(field) or [])
            for field in (
                "pivot_sort_criterion",
                "dimension_auto_sort",
                "listbox_ids",
                "listbox_options",
            ):
                used_dimensions.update(declaration.get(field) or {})
    spec["dimensions"] = {
        key: value for key, value in spec["dimensions"].items() if key in used_dimensions
    }
    spec["measures"] = {
        key: value for key, value in spec["measures"].items() if key in used_measures
    }


def reconcile(
    spec: dict[str, Any], index: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Keep only declarations that reproduce their live objects; demote the rest.

    The comparison is the contract: a scaffolded specification claims an object only
    if compiling the claim produces what the app actually holds. Demotion repeats
    until stable, because dropping a declaration can leave a shared dimension unused.
    """
    live = _live_properties(index)
    report: dict[str, str] = {}
    while _demote_failures(spec, live, report):
        _prune(spec)
    _prune(spec)
    for sheet in spec["sheets"].values():
        for declaration in sheet["objects"].values():
            report.setdefault(declaration["id"], "declared")
    return spec, report


__all__ = ["ObjectBuilder", "declare_sheet_objects", "reconcile"]
