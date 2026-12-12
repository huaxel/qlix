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

import copy
import json
from typing import Any

from .dsl.compiler import FORMAT_MAP, compile_spec
from .dsl.planner import (
    GENERATED_OBJECT_KEYS,
    _cell_type_matches,
    _same_property_value,
    matches_declared_preserving_atomic_lists,
    without_generated_ids,
)
from .dsl.spec import QlikSpecError, parse_spec

#: Engine visualization type -> DSL object type, for shapes this converter handles.
_DECLARABLE = {
    "barchart": "bar",
    "linechart": "line",
    "piechart": "pie",
    "text-image": "text",
    "action-button": "button",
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
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise _Skip("number format contains unsupported properties")
    override = dict(raw)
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
            label_expression = measure.get("qLabelExpression")
            if isinstance(label_expression, str) and label_expression:
                specification["label_expression"] = label_expression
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
        slug = "_".join(part for part in slug.split("_") if part)[:40].rstrip("_") or prefix
        if slug[0].isdigit():
            slug = f"{prefix}_{slug}"
        key, suffix = slug, 2
        while key in self.dimensions or key in self.measures or key in used:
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
    for field in ("subtitle", "footnote"):
        value = properties.get(field)
        if isinstance(value, str) and value:
            declaration[field] = value
        elif isinstance(value, dict):
            expression = (value.get("qStringExpression") or {}).get("qExpr")
            if isinstance(expression, str) and expression:
                declaration[f"{field}_expression"] = expression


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
        field_labels = definition.get("qFieldLabels")
        if "qFieldLabels" in definition and (
            not isinstance(field_labels, list)
            or not all(isinstance(label, str) for label in field_labels)
        ):
            raise _Skip("child listbox field labels are not a string list")

        field_defs = definition.get("qFieldDefs") or []
        if library_id:
            master = library.get(library_id) or {}
            master_dim = (master.get("properties") or {}).get("qDim") or {}
            field_defs = master_dim.get("qFieldDefs") or field_defs
        field_count = max(1, len(field_defs))
        if field_count > 1:
            raise _Skip("grouped master dimensions are not supported by the scaffold")
        if field_labels and len(field_labels) != field_count:
            raise _Skip("child listbox field-label count differs from its dimension")

        key = builder.dimension(entry, library)
        if key in dimensions:
            raise _Skip("filter pane has multiple children for the same dimension")
        dimensions.append(key)
        # The child can override the master dimension's field labels. Preserve that
        # per-object value rather than silently inheriting the master's mirror.
        if "qFieldLabels" in definition:
            listbox_options.setdefault(key, {})["field_labels"] = field_labels
        else:
            listbox_options.setdefault(key, {})["omit_field_labels"] = True
        expression = definition.get("qLabelExpression")
        if isinstance(expression, str) and expression.strip():
            listbox_options.setdefault(key, {})["label_expression"] = expression
        criteria = definition.get("qSortCriterias")
        if criteria:
            listbox_options.setdefault(key, {})["sort_criterion"] = _sort_criterion(
                {"qDef": definition}
            )
        for property_name, option_name in (
            ("showDetails", "show_details"),
            ("showDetailsExpression", "show_details_expression"),
        ):
            if property_name in child_properties:
                value = child_properties[property_name]
                if not isinstance(value, bool):
                    raise _Skip(f"child listbox {property_name} is not boolean")
                listbox_options.setdefault(key, {})[option_name] = value

        frequency_mode = list_object.get("qFrequencyMode")
        frequency_enabled = list_object.get("frequencyEnabled")
        if frequency_enabled is not None and not isinstance(frequency_enabled, bool):
            raise _Skip("child listbox frequencyEnabled is not boolean")
        if frequency_mode in ("N", "V", "P") and frequency_enabled is not None:
            frequency = {"N": "none", "V": "count", "P": "percent"}[frequency_mode]
            listbox_options.setdefault(key, {})["frequency"] = frequency

        title = child_properties.get("title")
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


def _table_sort_keys(cube: dict[str, Any], column_keys: list[str]) -> list[dict[str, str]]:
    order = cube.get("qInterColumnSortOrder")
    natural = list(range(len(column_keys)))
    if order is None:
        return []
    if not isinstance(order, list) or any(type(index) is not int for index in order):
        raise _Skip("table inter-column sort order is not an integer list")
    if sorted(order) != natural:
        raise _Skip("table inter-column sort order is not a column permutation")
    if len(order) > 100:
        raise _Skip("table has more than 100 sortable columns")

    dimensions = cube.get("qDimensions") or []
    measures = cube.get("qMeasures") or []
    keys: list[dict[str, str]] = []
    for index in order:
        is_dimension = index < len(dimensions)
        if is_dimension:
            definition = dimensions[index].get("qDef") or {}
            criteria = definition.get("qSortCriterias") or []
            criterion = criteria[0] if criteria else {}
        else:
            criterion = measures[index - len(dimensions)].get("qSortBy") or {}
        directions = [
            value
            for name in ("qSortByNumeric", "qSortByAscii", "qSortByFrequency")
            if (value := criterion.get(name)) is not None
        ]
        if any(type(value) is not int or value not in (-1, 1) for value in directions):
            raise _Skip("table sort direction cannot be represented by one DSL direction")
        if len(set(directions)) > 1:
            raise _Skip("table sort direction cannot be represented by one DSL direction")
        load_order = criterion.get("qSortByLoadOrder")
        if load_order is not None and (type(load_order) is not int or load_order not in (-1, 1)):
            raise _Skip("table load-order direction cannot be represented")
        if directions and load_order not in (None, 1):
            raise _Skip("table sort combines an unsupported load-order direction")
        direction = (
            directions[0]
            if directions
            else (
                load_order
                if is_dimension and load_order is not None
                else (-1 if not is_dimension else 1)
            )
        )
        sort_key = {"column": column_keys[index], "direction": "desc" if direction == -1 else "asc"}
        if is_dimension:
            modes = {
                "qSortByNumeric": "numeric",
                "qSortByAscii": "ascii",
                "qSortByFrequency": "frequency",
            }
            active_modes = [mode for key, mode in modes.items() if key in criterion]
            if len(active_modes) == 1:
                sort_key["mode"] = active_modes[0]
            elif not active_modes and load_order is not None:
                sort_key["mode"] = "load_order"
        keys.append(sort_key)
    return keys


def _table_declaration(
    builder: ObjectBuilder, properties: dict[str, Any], library: dict[str, Any]
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    declaration: dict[str, Any] = {"type": "table", "dimensions": dimensions}
    if len(measures) == 1:
        declaration["measure"] = measures[0]
    elif measures:
        declaration["measures"] = measures
    column_keys = [*dimensions, *measures]
    widths = cube.get("columnWidths")
    has_styled_widths = isinstance(widths, list) and any(width != -1 for width in widths)
    if len(set(column_keys)) != len(column_keys) and (
        cube.get("qInterColumnSortOrder") is not None or has_styled_widths
    ):
        raise _Skip("table repeats columns that cannot be styled or sorted independently")
    sort_keys = _table_sort_keys(cube, column_keys)
    if sort_keys:
        declaration["sort_keys"] = sort_keys
    if isinstance(widths, list) and len(widths) == len(column_keys):
        styled_widths = sum(width != -1 for width in widths)
        if styled_widths > 40:
            raise _Skip("table has more than 40 styled columns")
        for key, width in zip(column_keys, widths, strict=True):
            if width == -1:
                continue
            if type(width) is not int or not 20 <= width <= 2000:
                raise _Skip("table column width is outside the DSL pixel range")
            declaration.setdefault("columns", {})[key] = {"width": width}
    totals = properties.get("totals") or {}
    if totals.get("label"):
        declaration["table_totals_label"] = totals["label"]
    if totals.get("position") and totals["position"] != "noTotals":
        declaration["table_totals_position"] = totals["position"]
    _common(declaration, properties, emits_show_details=True)
    return declaration


_KPI_FONT = {"S": "small", "M": "medium", "L": "large"}


def _bar_declaration(
    builder: ObjectBuilder, properties: dict[str, Any], library: dict[str, Any]
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    if len(dimensions) != 1:
        raise _Skip("bar chart without exactly one dimension")
    if not measures:
        raise _Skip("bar chart without measures")
    title = properties.get("title")
    if isinstance(title, dict):
        expression = (title.get("qStringExpression") or {}).get("qExpr")
        if isinstance(expression, str) and expression != expression.strip():
            raise _Skip("bar title expression contains surrounding whitespace")
    bar_grouping = properties.get("barGrouping") or {}
    if not isinstance(bar_grouping, dict):
        raise _Skip("bar grouping is not a mapping")
    raw_grouping = bar_grouping.get("grouping")
    if raw_grouping is None:
        grouping = "stacked" if cube.get("qMode") == "S" else "grouped"
    elif isinstance(raw_grouping, str) and raw_grouping in _BAR_GROUPING:
        grouping = _BAR_GROUPING[raw_grouping]
    else:
        raise _Skip(f"unsupported bar grouping {raw_grouping!r}")
    if grouping in ("stacked", "percent") and len(measures) < 2:
        raise _Skip("stacked bar chart without multiple measures")
    data_point = properties.get("dataPoint") or {}
    if not isinstance(data_point, dict):
        raise _Skip("bar dataPoint is not a mapping")
    show_labels = data_point.get("showLabels") is True
    show_segment_labels = data_point.get("showSegmentLabels") is True
    if show_segment_labels and (grouping not in ("stacked", "percent") or not show_labels):
        raise _Skip("bar label settings do not match the grouping")
    declaration: dict[str, Any] = {
        "type": "bar",
        "dimensions": dimensions,
        "measures": measures,
        "grouping": grouping,
    }
    orientation = properties.get("orientation")
    if orientation in ("horizontal", "vertical"):
        declaration["orientation"] = orientation
    if isinstance(data_point.get("showLabels"), bool):
        declaration["show_labels"] = data_point["showLabels"]
    # The compiler emits true even on grouped bars when the option is absent.
    if data_point.get("showTotalLabels") is False:
        declaration["bar_show_total_labels"] = False
    if isinstance(data_point.get("showSegmentLabels"), bool):
        declaration["bar_show_segment_labels"] = data_point["showSegmentLabels"]
    version = properties.get("version")
    if isinstance(version, str) and version:
        declaration["renderer_version"] = version
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _axis_chart_declaration(
    builder: ObjectBuilder,
    properties: dict[str, Any],
    library: dict[str, Any],
    chart_type: str,
) -> dict[str, Any]:
    cube = properties.get("qHyperCubeDef") or {}
    dimensions, measures = _cube_arguments(builder, cube, library)
    if chart_type == "pie" and len(dimensions) != 1:
        raise _Skip("pie chart without exactly one dimension")
    if chart_type == "line" and not 1 <= len(dimensions) <= 2:
        raise _Skip("line chart without one or two dimensions")
    if chart_type == "line" and len(dimensions) == 2 and len(measures) != 1:
        raise _Skip("a two-dimension line chart requires exactly one measure")
    if not measures or (chart_type == "pie" and len(measures) != 1):
        raise _Skip(f"{chart_type} chart has unsupported measure arity")

    declaration: dict[str, Any] = {
        "type": chart_type,
        "dimensions": dimensions,
        **({"measure": measures[0]} if len(measures) == 1 else {"measures": measures}),
    }
    version = properties.get("version")
    if isinstance(version, str) and version:
        declaration["renderer_version"] = version
    legend = properties.get("legend")
    if isinstance(legend, dict):
        show, dock, show_title = legend.get("show"), legend.get("dock"), legend.get("showTitle")
        if (
            isinstance(show, bool)
            and dock in ("auto", "right", "left", "bottom", "top")
            and isinstance(show_title, bool)
        ):
            declaration["legend"] = {
                "show": show,
                "dock": dock,
                "show_title": show_title,
            }

    if chart_type == "pie":
        data_point = properties.get("dataPoint") or {}
        donut = properties.get("donut") or {}
        if not isinstance(data_point, dict) or not isinstance(data_point.get("auto"), bool):
            raise _Skip("pie data-point auto mode is not a boolean")
        if data_point.get("labelMode") not in ("none", "share", "value"):
            raise _Skip("pie label mode is not represented by the DSL")
        if not isinstance(donut, dict) or not isinstance(donut.get("showAsDonut"), bool):
            raise _Skip("pie donut setting is not a boolean")
        declaration["pie_label_mode"] = data_point["labelMode"]
        declaration["pie_auto"] = data_point["auto"]
        declaration["pie_as_donut"] = donut["showAsDonut"]
    else:
        line_type = properties.get("lineType")
        if line_type is not None:
            if line_type not in ("line", "area"):
                raise _Skip("line style is not represented by the DSL")
            declaration["line_style"] = line_type
        data_point = properties.get("dataPoint") or {}
        if not isinstance(data_point, dict):
            raise _Skip("line dataPoint is not a mapping")
        if isinstance(data_point.get("show"), bool):
            declaration["line_show_points"] = data_point["show"]
        if isinstance(data_point.get("showLabels"), bool):
            declaration["line_show_labels"] = data_point["showLabels"]
        null_mode = properties.get("nullMode")
        if null_mode in ("gap", "connect", "zero"):
            declaration["null_mode"] = null_mode
        prefer_continuous = properties.get("preferContinuousAxis")
        if isinstance(prefer_continuous, bool):
            declaration["line_prefer_continuous_axis"] = prefer_continuous
        dimension_axis = properties.get("dimensionAxis") or {}
        measure_axis = properties.get("measureAxis") or {}
        if isinstance(dimension_axis, dict):
            axis_display = dimension_axis.get("show")
            if axis_display in ("all", "labels", "title", "none"):
                declaration["dimension_axis_display"] = axis_display
            label = dimension_axis.get("label")
            if isinstance(label, str) and label != "auto":
                declaration["x_axis_label"] = label
        if isinstance(measure_axis, dict):
            axis_display = measure_axis.get("show")
            if axis_display in ("all", "labels", "title", "none"):
                declaration["measure_axis_display"] = axis_display
            label = measure_axis.get("label")
            if isinstance(label, str) and label != "auto":
                declaration["y_axis_label"] = label
        if properties.get("stackedArea") is True:
            if line_type != "area":
                raise _Skip("stackedArea is enabled without an area line style")
            declaration["line_stacked_area"] = True
        if properties.get("separateStacking") is True:
            declaration["line_separate_stacking"] = True

    show_details = properties.get("showDetails")
    if chart_type == "line" and isinstance(show_details, bool):
        declaration["chart_show_details"] = show_details
    _common(declaration, properties, emits_show_details=False)
    return declaration


def _button_declaration(properties: dict[str, Any]) -> dict[str, Any]:
    style = properties.get("style") or {}
    if not isinstance(style, dict) or not isinstance(style.get("label"), str):
        raise _Skip("button without a literal label")
    if style.get("showLabel") is not True:
        raise _Skip("button label visibility is not explicitly enabled")
    if properties.get("useEnabledCondition") is True:
        raise _Skip("button with a calculated enabled condition")
    navigation = properties.get("navigation") or {}
    if not isinstance(navigation, dict) or navigation.get("action") != "none":
        raise _Skip("button with navigation is not handled by this converter")
    actions = properties.get("actions")
    if not isinstance(actions, list) or not actions:
        raise _Skip("button without supported actions")
    button_actions: list[dict[str, Any]] = []
    for action in actions:
        if not isinstance(action, dict) or action.get("actionType") != "setVariable":
            raise _Skip("button with an unsupported action type")
        variable, value = action.get("variable"), action.get("value")
        label, show_system = action.get("actionLabel"), action.get("showSystemVariables")
        if not isinstance(variable, str) or not isinstance(value, str):
            raise _Skip("setVariable action without string variable and value")
        if not isinstance(label, str) or not isinstance(show_system, bool):
            raise _Skip("setVariable action without label and system-variable settings")
        button_actions.append(
            {
                "variable": variable,
                "value": value,
                "action_label": label,
                "show_system_variables": show_system,
            }
        )
    declaration: dict[str, Any] = {
        "type": "button",
        "button_label": style["label"],
        "button_actions": button_actions,
    }
    version = properties.get("version")
    if isinstance(version, str) and version:
        declaration["renderer_version"] = version
    _common(declaration, properties, emits_show_details=False)
    return declaration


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
    if dsl_type == "text":
        declaration = _text_properties(properties)
    elif dsl_type == "button":
        declaration = _button_declaration(properties)
    elif dsl_type == "filter":
        declaration = _filter_declaration(builder, properties, live.get("children") or [], library)
    elif dsl_type == "pivot":
        declaration = _pivot_declaration(builder, properties, library)
    elif dsl_type == "kpi":
        declaration = _kpi_declaration(builder, properties, library)
    elif dsl_type == "bar":
        declaration = _bar_declaration(builder, properties, library)
    elif dsl_type in ("line", "pie"):
        declaration = _axis_chart_declaration(builder, properties, library, dsl_type)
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
            # A cell's stored type is state too: an auto-chart cell keeps "auto-chart"
            # while its object resolves to a concrete type, and no DSL type reproduces
            # that cell. Refuse rather than claim a cell that would be rewritten.
            cell_type = cell.get("type")
            live_properties = live.get("properties") or {}
            object_type = (live_properties.get("qInfo") or {}).get("qType")
            auto_chart_kpi = (
                cell_type == "auto-chart"
                and object_type == "kpi"
                and live_properties.get("visualization") == "kpi"
            )
            if (
                isinstance(cell_type, str)
                and isinstance(object_type, str)
                and not _cell_type_matches(cell_type, object_type)
                and not auto_chart_kpi
            ):
                raise _Skip(f"cell type {cell_type!r} differs from object type {object_type!r}")
            declaration = _declaration_for(builder, cell, live, library)
            if auto_chart_kpi:
                declaration["cell_type"] = "auto-chart"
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


def _live_child_ids(index: dict[str, dict[str, Any]]) -> dict[str, set[str]]:
    """Return direct nested-object IDs for each live parent."""
    result: dict[str, set[str]] = {}
    for parent_id, node in index.items():
        children = node.get("children") or []
        result[parent_id] = {
            child_id
            for child in children
            if isinstance(child, dict) and isinstance((child_id := child.get("id")), str)
        }
    return result


def _compiled_objects(
    spec: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, dict[str, Any]]]]:
    compiled = compile_spec(parse_spec(spec))
    objects: dict[str, dict[str, Any]] = {}
    children: dict[str, dict[str, dict[str, Any]]] = {}

    def collect(node: dict[str, Any], parent_id: str | None = None) -> None:
        object_id = node["id"]
        properties = node["properties"]
        objects[object_id] = properties
        if parent_id is not None:
            children.setdefault(parent_id, {})[object_id] = properties
        for nested in node.get("children") or []:
            collect(nested, object_id)

    for sheet in compiled["sheets"]:
        for child in sheet["children"]:
            collect(child)
    return objects, children


def _invalid_declarations(
    spec: dict[str, Any],
    declarations: list[tuple[str, str, dict[str, Any]]],
) -> list[tuple[str, str, dict[str, Any], QlikSpecError | ValueError]]:
    """Retain declarations incrementally and isolate individual or interaction failures."""
    invalid: list[tuple[str, str, dict[str, Any], QlikSpecError | ValueError]] = []

    def compiles(
        subset: list[tuple[str, str, dict[str, Any]]],
    ) -> QlikSpecError | ValueError | None:
        candidate = copy.deepcopy(spec)
        for sheet in candidate["sheets"].values():
            sheet["objects"] = {}
        for sheet_key, object_key, declaration in subset:
            candidate["sheets"][sheet_key]["objects"][object_key] = declaration
        _prune(candidate)
        try:
            _compiled_objects(candidate)
        except (QlikSpecError, ValueError) as error:
            return error
        return None

    def isolate(
        subset: list[tuple[str, str, dict[str, Any]]],
    ) -> tuple[
        list[tuple[str, str, dict[str, Any]]],
        list[tuple[str, str, dict[str, Any], QlikSpecError | ValueError]],
    ]:
        if not subset:
            return [], []
        error = compiles(subset)
        if error is None:
            return subset, []
        if len(subset) == 1:
            sheet_key, object_key, declaration = subset[0]
            return [], [(sheet_key, object_key, declaration, error)]
        midpoint = len(subset) // 2
        left, left_invalid = isolate(subset[:midpoint])
        right, right_invalid = isolate(subset[midpoint:])
        if compiles([*left, *right]) is None:
            return [*left, *right], [*left_invalid, *right_invalid]

        # Each half is valid alone, so the remaining failure is an interaction
        # across the split. Keep the left side and admit right-side objects one by
        # one; conflicting right-side objects are demoted in deterministic order.
        accepted = list(left)
        cross_invalid = []
        for sheet_key, object_key, declaration in right:
            error = compiles([*accepted, (sheet_key, object_key, declaration)])
            if error is None:
                accepted.append((sheet_key, object_key, declaration))
            else:
                cross_invalid.append((sheet_key, object_key, declaration, error))
        return accepted, [*left_invalid, *right_invalid, *cross_invalid]

    _, invalid = isolate(declarations)
    return invalid


def _mismatch_paths(expected: Any, actual: Any, *, limit: int = 4) -> list[str]:
    """Return bounded property paths without exposing live property values."""
    paths: list[str] = []

    def pointer(path: str, part: str | int) -> str:
        escaped = str(part).replace("~", "~0").replace("/", "~1")
        return f"{path}/{escaped}"

    def add(path: str) -> None:
        if len(paths) < limit:
            paths.append(path or "/")

    def visit(left: Any, right: Any, path: str = "", *, in_list: bool = False) -> None:
        if len(paths) >= limit:
            return
        if isinstance(left, dict):
            if not isinstance(right, dict):
                add(path)
                return
            left_keys = set(left) - GENERATED_OBJECT_KEYS
            right_keys = set(right) - GENERATED_OBJECT_KEYS
            if in_list:
                for key in sorted(left_keys - right_keys):
                    add(pointer(path, key))
                for key in sorted(right_keys - left_keys):
                    add(pointer(path, key))
            for key in sorted(left_keys & right_keys):
                visit(left[key], right[key], pointer(path, key), in_list=in_list)
                if len(paths) >= limit:
                    return
            if not in_list:
                for key in sorted(left_keys - right_keys):
                    add(pointer(path, key))
        elif isinstance(left, list):
            if not isinstance(right, list):
                add(path)
            elif len(left) != len(right):
                add(pointer(path, "length"))
            else:
                for index, (left_item, right_item) in enumerate(zip(left, right, strict=True)):
                    visit(left_item, right_item, pointer(path, index), in_list=True)
                    if len(paths) >= limit:
                        return
        elif not _same_property_value(left, right):
            add(path)

    visit(expected, actual)
    return paths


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
    live_children: dict[str, set[str]] | None = None,
) -> bool:
    """Move every declaration that does not reproduce its live object to unmanaged."""
    # Builders may register a master before a later guard rejects its object. Such
    # orphaned masters are not part of the desired spec and must not block survivors.
    _prune(spec)
    try:
        compiled, nested_by_parent = _compiled_objects(spec)
    except (QlikSpecError, ValueError) as exc:
        declarations = [
            (sheet_key, object_key, declaration)
            for sheet_key, sheet in spec["sheets"].items()
            for object_key, declaration in sheet["objects"].items()
        ]
        invalid = _invalid_declarations(spec, declarations)
        if not invalid:
            raise ScaffoldError(
                f"The scaffolded specification is invalid for interacting declarations: {exc}"
            ) from exc
        for sheet_key, object_key, declaration, error in invalid:
            sheet = spec["sheets"][sheet_key]
            sheet["unmanaged"].append(_unmanaged_entry(declaration["id"], live))
            report[declaration["id"]] = f"invalid: {error}"
            del sheet["objects"][object_key]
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
            elif not matches_declared_preserving_atomic_lists(
                without_generated_ids(expected), actual
            ):
                paths = _mismatch_paths(without_generated_ids(expected), actual)
                reason = "does not reproduce the live object"
                if paths:
                    reason += f" at {', '.join(paths)}"
            else:
                reason = None
            if reason is None and live_children is not None:
                declared_child_ids = set(nested_by_parent.get(object_id, {}))
                observed_child_ids = live_children.get(object_id, set())
                if declared_child_ids != observed_child_ids:
                    reason = "nested child inventory differs from the live object"
            if reason is None:
                for child_id, child_expected in nested_by_parent.get(object_id, {}).items():
                    child_actual = live.get(child_id)
                    if child_actual is None:
                        reason = f"nested child {child_id!r} is not in the export"
                        break
                    if not matches_declared_preserving_atomic_lists(
                        without_generated_ids(child_expected), child_actual
                    ):
                        paths = _mismatch_paths(without_generated_ids(child_expected), child_actual)
                        reason = f"nested child {child_id!r} does not reproduce the live object"
                        if paths:
                            reason += f" at {', '.join(paths)}"
                        break
            if reason is None:
                continue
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
    live_children = _live_child_ids(index)
    report: dict[str, str] = {}
    while _demote_failures(spec, live, report, live_children):
        _prune(spec)
    _prune(spec)
    for sheet in spec["sheets"].values():
        for declaration in sheet["objects"].values():
            report.setdefault(declaration["id"], "declared")
    return spec, report


__all__ = ["ObjectBuilder", "declare_sheet_objects", "reconcile"]
