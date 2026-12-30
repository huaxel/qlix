"""Declarative Qlik frontend compiler.

Compiles validated FrontendSpec specifications into deterministic, offline
Qlik Sense JSON properties payloads for master dimensions, master measures,
sheets, and child visualization objects.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .native_contract import validate_native_chart, validate_native_sheet
from .spec import (
    TABLE_OBJECT_TYPES,
    AllFieldLockActionSpec,
    ApplyBookmarkActionSpec,
    BoxplotOptionsSpec,
    ChartTooltipSpec,
    ClearAllActionSpec,
    ClearFieldActionSpec,
    DimensionReferenceLineSpec,
    DimensionSpec,
    FieldSearchActionSpec,
    FieldSelectionActionSpec,
    FrontendSpec,
    KpiBackgroundExpressionSpec,
    ListboxOptionsSpec,
    MapAreaLayerSpec,
    MapDensityLayerSpec,
    MapLineLayerSpec,
    MapPointLayerSpec,
    MapStyledLayerSpec,
    MeasureFormat,
    ObjectSpec,
    ReferenceLineSpec,
    RelativeSheetNavigationSpec,
    ReloadActionSpec,
    SelectionHistoryActionSpec,
    SelectValuesActionSpec,
    SetVariableActionSpec,
    SheetNavigationSpec,
    SheetSpec,
    ThresholdExpressionSpec,
    effective_object_id,
    effective_sheet_id,
    parse_spec,
)


def _cid(seed: str) -> str:
    """Generate a deterministic 7-character hexadecimal cId matching Qlik conventions."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:7]


FORMAT_MAP: dict[MeasureFormat, dict[str, Any]] = {
    "integer": {
        "qType": "F",
        "qnDec": 0,
        "qUseThou": 0,
        "qFmt": "# ##0",
        "qDec": ",",
        "qThou": " ",
    },
    "decimal": {
        "qType": "F",
        "qnDec": 2,
        "qUseThou": 0,
        "qFmt": "# ##0,00",
        "qDec": ",",
        "qThou": " ",
    },
    "currency": {
        "qType": "M",
        "qnDec": 2,
        "qUseThou": 0,
        "qFmt": "# ##0,00 €;-# ##0,00 €",
        "qDec": ",",
        "qThou": " ",
    },
    "percent": {
        "qType": "F",
        "qnDec": 1,
        "qUseThou": 0,
        "qFmt": "0,0%",
        "qDec": ",",
        "qThou": " ",
    },
    "percent_3": {
        "qType": "F",
        "qnDec": 3,
        "qUseThou": 0,
        "qFmt": "0,000%",
        "qDec": ",",
        "qThou": " ",
    },
    "datetime": {
        "qType": "D",
        "qnDec": 0,
        "qUseThou": 0,
        "qFmt": "DD/MM/YYYY hh:mm",
        "qDec": ",",
        "qThou": " ",
    },
}


def _format_for(fmt: MeasureFormat) -> dict[str, Any]:
    """Map logical measure format to standard Qlik qNumFormat property structure."""
    if fmt in FORMAT_MAP:
        return FORMAT_MAP[fmt]
    raise ValueError(f"Unsupported format: {fmt}")


#: Logical number-format family to Qlik ``qType``. Qlik date and timestamp
#: patterns share ``D``; the pattern string distinguishes them.
NUM_FORMAT_QTYPE: dict[str, str] = {
    "fixed": "F",
    "money": "M",
    "date": "D",
    "timestamp": "D",
}


def _num_format_for(spec: Any) -> dict[str, Any]:
    """Compile an explicit column number format into a Qlik qNumFormat structure."""
    decimals = spec.decimals
    if decimals is None:
        decimals = 0 if spec.type in ("date", "timestamp") else 2
    return {
        "qType": NUM_FORMAT_QTYPE[spec.type],
        "qnDec": decimals,
        "qUseThou": 1 if spec.use_thousands else 0,
        "qFmt": spec.pattern,
        "qDec": spec.decimal_separator,
        "qThou": spec.thousands_separator,
    }


def _label_expression_property(key: str, expression: str | None) -> dict[str, str]:
    """Return an optional Qlik dynamic-label property."""
    return {key: expression} if expression else {}


def _string_expression(expression: str | None, fallback: str) -> str | dict[str, Any]:
    """Compile a literal or Qlik string expression for a visualization text property.

    The expression is emitted exactly as declared: Qlik apps differ on whether the
    stored ``qExpr`` keeps a leading ``=`` (a qlix-created object keeps it, a
    hand-built one usually does not), so an adopted object declares the live form.
    """
    if expression is None:
        return fallback
    return {"qStringExpression": {"qExpr": expression}}


def _master_base_color(color: str | None) -> dict[str, Any]:
    """Give a master dimension or measure its declared library base colour.

    ``index: -1`` means the colour is a literal rather than a palette slot, which
    is what the native client writes for a hand-picked master colour.
    """
    if color is None:
        return {}
    return {"coloring": {"baseColor": {"color": color, "index": -1}}}


def _is_descending(direction: str) -> bool:
    """Treat both 'desc'/'asc' and 'descending'/'ascending' vocabularies."""
    return direction in ("desc", "descending")


def _sort_dimension_by_measure(
    dimension: dict[str, Any], obj_spec: Any, measure_expressions: dict[str, str]
) -> None:
    """Apply a stable numeric-expression sort to an object's first dimension."""
    if obj_spec.sort_by_measure is None:
        return
    expression = measure_expressions[obj_spec.sort_by_measure]
    if _is_descending(obj_spec.sort_direction):
        expression = f"-({expression})"
    dimension["qDef"]["autoSort"] = False
    dimension["qDef"]["qSortCriterias"] = [
        {"qSortByExpression": 1, "qExpression": {"qv": expression}}
    ]


def _measure_expression(measure: Any, spec: FrontendSpec) -> str:
    """Expand a current-period set token and suppress ambiguous multi-year aggregates."""
    if measure.period_scope == "annual":
        return measure.expression
    policy = spec.selection_policy
    if policy is None:  # guarded by FrontendSpec validation
        raise ValueError("Current-period measures require a selection policy.")
    field = spec.dimensions[policy.role_year_dimension].field
    if field is None:
        raise ValueError("The role-year dimension must be field-backed.")
    qlik_field = f"[{field.replace(']', ']]')}]"
    role_year_set = (
        f'{{<{qlik_field}={{"$(=If(GetSelectedCount({qlik_field})=1,'
        f'Only({qlik_field}),$({policy.latest_complete_variable})))"}}>}}'
    )
    expression = measure.expression.replace("{{role_year_set}}", role_year_set)
    return f"If(GetSelectedCount({qlik_field}) > 1, Null(), {expression})"


def _dimension_sort_criteria(spec: DimensionSpec, mode: str | None = None) -> list[dict[str, Any]]:
    """Build qSortCriterias respecting the dimension or table's declared sort mode.

    Modes map to the first non-zero Qlik sort criterion: ``numeric`` sorts by
    numeric value, ``ascii`` by text, ``frequency`` by value frequency,
    ``load_order`` by load order, and the default ``expression`` mode keeps
    Qlik's ascending auto-sort (numeric then ascii, both driven by
    ``sort_direction``).
    """
    sort_mode = spec.sort if mode is None else mode
    direction = 1 if not _is_descending(spec.sort_direction) else -1
    # Criterion keys that Qlik does not use are omitted, which is what the Engine
    # returns on property readback; only the active key and its tie-breaker appear.
    if sort_mode == "numeric":
        return [
            {
                "qSortByNumeric": direction,
                "qSortByLoadOrder": 1,
                "qExpression": {},
            }
        ]
    if sort_mode == "ascii":
        return [
            {
                "qSortByAscii": direction,
                "qSortByLoadOrder": 1,
                "qExpression": {},
            }
        ]
    if sort_mode == "frequency":
        return [
            {
                "qSortByFrequency": direction,
                "qSortByLoadOrder": 1,
                "qExpression": {},
            }
        ]
    if sort_mode == "load_order":
        return [
            {
                "qSortByLoadOrder": direction,
                "qExpression": {},
            }
        ]
    # Default auto-sort. Qlik's own objects write numeric plus load order for the
    # ascending case and rely on its built-in text fallback, so an explicit ascending
    # qSortByAscii only made adopted dimensions differ from the live definition. A
    # declared descending order still needs it, otherwise text sorts stay ascending.
    criterion: dict[str, Any] = {
        "qSortByNumeric": direction,
        "qSortByLoadOrder": 1,
        "qExpression": {},
    }
    if direction < 0:
        criterion["qSortByAscii"] = direction
    return [criterion]


def _apply_axis_range(axis: dict[str, Any], minimum: float | None, maximum: float | None) -> None:
    """Apply numeric bounds in native minMax form."""
    if minimum is None and maximum is None:
        return
    axis["autoMinMax"] = False
    if minimum is not None and maximum is not None:
        axis["minMax"] = "minMax"
        axis["min"] = minimum
        axis["max"] = maximum
    elif minimum is not None:
        axis["minMax"] = "min"
        axis["min"] = minimum
    else:
        axis["minMax"] = "max"
        axis["max"] = maximum


def _apply_measure_axis_range(axis: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Apply y_axis_min/y_axis_max to a measure axis in native minMax form."""
    _apply_axis_range(axis, obj_spec.y_axis_min, obj_spec.y_axis_max)


_GRID_SPACING = {"auto": 2, "none": 0, "wide": 1, "medium": 2, "narrow": 3}


def _grid_line(spacing: str) -> dict[str, Any]:
    """Translate a declared grid spacing into the native gridLine block."""
    return {"auto": spacing == "auto", "spacing": _GRID_SPACING[spacing]}


def _line_series_style(obj_spec: Any, measure_key: str) -> dict[str, Any]:
    """Translate one declared per-series line style into the native measure style block."""
    style = (obj_spec.line_series_styles or {}).get(measure_key)
    if obj_spec.type != "line" or style is None:
        return {}
    return {
        "style": {
            "lineCurve": style.curve,
            "lineThickness": style.thickness,
            "lineType": style.line_type,
            "dataPointSize": style.point_size if style.point_size is not None else 6,
        }
    }


def _chart_color() -> dict[str, Any]:
    """Native Qlik color schema expected by chart renderers."""
    return {
        "auto": True,
        "mode": "primary",
        "formatting": {"numFormatFromTemplate": True},
        "useBaseColors": "off",
        "paletteColor": {"index": 6},
        "useDimColVal": True,
        "useMeasureGradient": True,
        "persistent": False,
        "expressionIsColor": True,
        "expressionLabel": "",
        "measureScheme": "sg",
        "reverseScheme": False,
        "dimensionScheme": "12",
        "autoMinMax": True,
        "measureMin": 0,
        "measureMax": 10,
    }


@dataclass(frozen=True)
class _ObjectContext:
    """Per-object inputs shared by the object compilers."""

    obj_id: str
    vis_type: str
    show_titles: bool
    title: str | dict[str, Any]
    subtitle: str | dict[str, Any]
    footnote: str | dict[str, Any]
    spec_copy: FrontendSpec
    dim_id_map: dict[str, str]
    meas_id_map: dict[str, str]
    app: str
    measure_expression_map: dict[str, str]
    meas_format_map: dict[str, dict[str, Any]]
    sheet_children: list[dict[str, Any]]
    sheet_cells: list[dict[str, Any]]
    sheet_id: str
    sheet_spec: SheetSpec
    sheet_ids: dict[str, str]
    object_ids: dict[tuple[str, str], str]
    sheet_key: str


_FIELD_SELECTION_ACTIONS = {
    "select_all": "selectAll",
    "select_possible": "selectPossible",
    "select_excluded": "selectExcluded",
    "select_alternative": "selectAlternative",
    "clear_all_but_field": "clearAllButThis",
    "lock_field": "lockField",
    "unlock_field": "unlockField",
}


def _button_action(action: Any) -> dict[str, Any]:
    """Translate one declared button action into the native action block."""
    if isinstance(action, SetVariableActionSpec):
        return {
            "actionType": "setVariable",
            "actionLabel": action.action_label,
            "automation": "",
            "automationId": "",
            "automationNotificationDuration": 4,
            "automationOpenLinkSameWindow": False,
            "automationPostData": False,
            "automationShowNotification": False,
            "automationTriggered": False,
            "bookmark": "",
            "cyclicDimensionId": "",
            "field": "",
            "indexStepper": 1,
            "partial": False,
            "showSystemVariables": action.show_system_variables,
            "softLock": False,
            "variable": action.variable,
            "value": action.value,
        }
    if isinstance(action, SelectValuesActionSpec):
        return {
            "actionType": "selectValues",
            "field": action.field,
            "value": ";".join(action.values),
            "softLock": False,
        }
    if isinstance(action, ClearFieldActionSpec):
        return {"actionType": "clearField", "field": action.field, "softLock": False}
    if isinstance(action, ClearAllActionSpec):
        return {"actionType": "clearAll", "softLock": False}
    if isinstance(action, AllFieldLockActionSpec):
        return {"actionType": "lockAll" if action.action == "lock_all" else "unlockAll"}
    if isinstance(action, SelectionHistoryActionSpec):
        return {"actionType": "back" if action.action == "selection_back" else "forward"}
    if isinstance(action, FieldSelectionActionSpec):
        return {
            "actionType": _FIELD_SELECTION_ACTIONS[action.action],
            "field": action.field,
            **({} if action.action in {"lock_field", "unlock_field"} else {"softLock": False}),
        }
    if isinstance(action, FieldSearchActionSpec):
        return {
            "actionType": (
                "selectMatchingValues" if action.action == "select_matching" else "toggleSelect"
            ),
            "field": action.field,
            "value": action.search,
            "softLock": False,
        }
    if isinstance(action, ApplyBookmarkActionSpec):
        return {"actionType": "applyBookmark", "bookmark": action.bookmark_id, "softLock": False}
    if isinstance(action, ReloadActionSpec):
        return {"actionType": "doReload", "partial": action.partial}
    raise TypeError(f"Unsupported button action: {type(action).__name__}")


def _button_navigation(
    sheet_ids: dict[str, str],
    navigation: SheetNavigationSpec | RelativeSheetNavigationSpec | None,
) -> dict[str, str]:
    if isinstance(navigation, SheetNavigationSpec):
        return {"action": "goToSheet", "sheet": sheet_ids[navigation.sheet], "chartId": ""}
    if navigation is None:
        return {"action": "none"}
    return {
        "action": {
            "next": "nextSheet",
            "previous": "prevSheet",
            "first": "firstSheet",
            "last": "lastSheet",
        }[navigation.relative]
    }


def _compile_button_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a button object into its Engine child properties."""
    assert obj_spec.button_label is not None
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "action-button"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "action-button",
        "useEnabledCondition": obj_spec.enable_condition is not None,
        # Client-managed buttons evaluate numerically; a string "0" stays truthy.
        "enabledCondition": (
            {"qValueExpression": {"qExpr": obj_spec.enable_condition[1:]}}
            if obj_spec.enable_condition is not None
            else 1
        ),
        "actions": [
            {**_button_action(action), "cId": _cid(f"{ctx.obj_id}:action:{idx}")}
            for idx, action in enumerate(obj_spec.button_actions or [])
        ],
        "runtimeExpressionEvaluation": False,
        "navigation": _button_navigation(ctx.sheet_ids, obj_spec.navigation),
        "style": {"label": obj_spec.button_label, "showLabel": True},
    }
    if obj_spec.renderer_version is not None:
        child_props["version"] = obj_spec.renderer_version
    return child_props


def _literal_field_expression(field: str) -> str:
    return "[" + field.replace("]", "]]") + "]"


def _map_layer_dimension(
    identity: str,
    location: str | None,
    longitude: str | None,
    seed: str,
    *,
    suppress_nulls: bool,
    calculated_location: bool = False,
) -> dict[str, Any]:
    attributes = (
        [
            {
                "qExpression": location
                if calculated_location
                else _literal_field_expression(location),
                "id": "locationOrLatitude",
            },
        ]
        if location is not None
        else []
    )
    if longitude is not None:
        attributes.append({"qExpression": _literal_field_expression(longitude), "id": "longitude"})
    return {
        "qDef": {
            "qGrouping": "N",
            "qFieldDefs": [identity],
            "qFieldLabels": [identity],
            "cId": _cid(seed),
        },
        **({"qAttributeExpressions": attributes} if attributes else {}),
        **({"qNullSuppression": True} if suppress_nulls else {}),
    }


def _compile_map_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile explicit local map cubes without a background service."""
    layers = []
    for index, layer in enumerate(obj_spec.map_layers or []):
        seed = f"{ctx.obj_id}:layer:{index}"
        suppress_nulls = layer.include_null_values is False
        compiled: dict[str, Any] = {
            "type": {
                "point": "PointLayer",
                "area": "AreaLayer",
                "line": "LineLayer",
                "density": "DensityLayer",
            }[layer.type],
            "id": _cid(seed),
        }
        if not isinstance(layer, MapDensityLayerSpec):
            compiled["color"] = {
                "mode": "primary",
                "paletteColor": {"index": -1, "color": layer.color},
            }
        geometry = (
            layer.geometry_expression
            if isinstance(layer, (MapAreaLayerSpec, MapLineLayerSpec))
            else None
        )
        if isinstance(layer, MapDensityLayerSpec):
            dimensions = [
                _map_layer_dimension(
                    layer.location_field,
                    None,
                    None,
                    f"{seed}:dimension",
                    suppress_nulls=suppress_nulls,
                )
            ]
            compiled["locationOrLatitude"] = {"key": layer.location_field, "type": "field"}
        elif (
            isinstance(layer, MapLineLayerSpec)
            and layer.geometry_field is None
            and geometry is None
        ):
            assert (
                layer.start_latitude_field is not None and layer.start_longitude_field is not None
            )
            assert layer.end_location_field is not None
            assert layer.end_latitude_field is not None and layer.end_longitude_field is not None
            dimensions = [
                _map_layer_dimension(
                    layer.location_field,
                    layer.start_latitude_field,
                    layer.start_longitude_field,
                    f"{seed}:dimension",
                    suppress_nulls=suppress_nulls,
                ),
                _map_layer_dimension(
                    layer.end_location_field,
                    layer.end_latitude_field,
                    layer.end_longitude_field,
                    f"{seed}:end-dimension",
                    suppress_nulls=suppress_nulls,
                ),
            ]
            compiled["isLatLong"] = True
        else:
            if isinstance(layer, MapPointLayerSpec):
                location, longitude = layer.latitude_field, layer.longitude_field
                compiled["isLatLong"] = True
            elif geometry is not None:
                location, longitude = geometry.expression, None
            else:
                assert layer.geometry_field is not None
                location, longitude = layer.geometry_field, None
            dimensions = [
                _map_layer_dimension(
                    layer.location_field,
                    location,
                    longitude,
                    f"{seed}:dimension",
                    suppress_nulls=suppress_nulls,
                    calculated_location=geometry is not None,
                )
            ]
            compiled["locationOrLatitude"] = {"key": location, "type": "expression"}
        if layer.sort_expression is not None:
            dimensions[0]["qDef"].update(
                autoSort=False,
                qSortCriterias=[
                    {
                        "qSortByExpression": -1 if layer.sort_direction == "desc" else 1,
                        "qExpression": {"qv": layer.sort_expression[1:]},
                    }
                ],
            )
        measures: dict[str, str] = {}
        for _, measure in layer.styling_measures():
            measures.setdefault(measure.expression, measure.label)
        if isinstance(layer, MapPointLayerSpec) and layer.size_by is not None:
            compiled.update(useSize=True, autoMinMax=True)
            if layer.size_by.range_bubble_sizes is not None:
                compiled["rangeBubbleSizes"] = list(layer.size_by.range_bubble_sizes)
        if isinstance(layer, MapStyledLayerSpec) and (color := layer.color_by_measure) is not None:
            compiled["color"] = {
                "auto": False,
                "mode": "byMeasure",
                "measureScheme": color.scheme,
                "reverseScheme": color.reverse_scheme,
                "autoMinMax": True,
                "byMeasureDef": {
                    "label": color.label,
                    "key": color.expression,
                    "type": "expression",
                },
            }
        compiled["qHyperCubeDef"] = {
            "qDimensions": dimensions,
            "qMeasures": [
                {"qDef": {"qDef": expression, "qLabel": label}}
                for expression, label in measures.items()
            ],
            "qInitialDataFetch": [
                {
                    "qTop": 0,
                    "qLeft": 0,
                    "qWidth": len(dimensions) + len(measures),
                    "qHeight": 10000 if layer.type == "point" else 1000,
                },
            ],
        }
        if layer.show is not None:
            compiled["show"] = layer.show
        if layer.opacity is not None:
            compiled["opacity"] = layer.opacity
        layers.append(compiled)
    settings: dict[str, Any] = {"baseMap": "empty"}
    if obj_spec.map_show_scale_bar is not None:
        settings["showScaleBar"] = obj_spec.map_show_scale_bar
    if obj_spec.map_scale_bar_units is not None:
        settings["useImperialUnits"] = obj_spec.map_scale_bar_units == "imperial"
    if obj_spec.map_show_debug_info is not None:
        settings["showDebugInfo"] = obj_spec.map_show_debug_info
    return {
        "qInfo": {"qId": ctx.obj_id, "qType": "map"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "map",
        "gaLayers": layers,
        "mapSettings": settings,
        **({"navigation": obj_spec.map_navigation} if obj_spec.map_navigation is not None else {}),
        **(
            {"autoZoomOnSelection": obj_spec.map_auto_zoom_on_selection}
            if obj_spec.map_auto_zoom_on_selection is not None
            else {}
        ),
        "background": {"show": False, "defaultMapService": False},
    }


def _compile_date_picker_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile the Dashboard bundle date picker without a hypercube."""
    field = obj_spec.date_field
    assert field is not None  # required by the specification
    field_ref = _literal_field_expression(field)
    return {
        "qInfo": {"qId": ctx.obj_id, "qType": "qlik-date-picker"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "qlik-date-picker",
        "version": 1.0,
        "advanced": False,
        "isSingleDate": obj_spec.date_picker_mode == "single",
        "minDate": {"qStringExpression": f"=Min( {{1}} {field_ref})"},
        "maxDate": {"qStringExpression": f"=Max( {{1}} {field_ref})"},
        "startDate": {"qStringExpression": f"=Min({field_ref})"},
        "endDate": {"qStringExpression": f"=Max({field_ref})"},
        "qListObjectDef": {
            "qDef": {
                "autoSort": False,
                "qFieldDefs": [field],
                "qSortCriterias": [{"qSortByNumeric": -1}, {"qSortByState": 1}],
            },
            "qShowAlternatives": True,
            "qFrequencyMode": "V",
            "qInitialDataFetch": [{"qWidth": 1, "qHeight": 10000}],
        },
    }


def _compile_variable_input_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a variable input object into its Engine child properties."""
    variable_name = obj_spec.variable_name or ""
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "qlik-variable-input"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "disableNavMenu": False,
        "showDetails": False,
        "showDetailsExpression": False,
        "variableName": variable_name,
        "render": "l" if obj_spec.input_mode == "slider" else "b",
        "buttonMode": "rowfill",
        "updateondrag": False,
        "valueType": "x",
        "dynamicvalues": "",
        "alternatives": [
            {
                "value": option.value,
                "label": option.label,
                "cId": _cid(f"{ctx.obj_id}:option:{index}"),
            }
            for index, option in enumerate(obj_spec.options or [])
        ],
        "min": obj_spec.min_value if obj_spec.min_value is not None else 0,
        "max": obj_spec.max_value if obj_spec.max_value is not None else 100,
        "step": obj_spec.step if obj_spec.step is not None else 1,
        "rangelabel": obj_spec.input_mode == "slider",
        "visualization": "qlik-variable-input",
        "variableValue": {"qStringExpression": {"qExpr": f'="{variable_name}"'}},
        "style": "qlik",
        "version": "6.20.0",
        "extensionMeta": {
            "isLibraryItem": True,
            "visible": True,
            "name": "Variable input",
            "description": "A control that assigns a value to a variable.",
            "template": "qlik-variable-input",
            "type": "visualization",
            "version": "6.20.0",
        },
    }
    return child_props


def _threshold_limit_value(
    value: float | ThresholdExpressionSpec,
) -> float | dict[str, Any]:
    if isinstance(value, ThresholdExpressionSpec):
        return {"qValueExpression": {"qExpr": value.expression}}
    return value


def _apply_kpi_color(child_props: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Compile a declared single KPI colour as conditional coloring with one palette color."""
    color = obj_spec.color
    if color is None or color.value is None:  # a KPI takes only a single colour, guarded upstream
        return
    child_props["color"] = {"useBaseColors": "off"}
    child_props["qHyperCubeDef"]["qMeasures"][0]["qDef"]["conditionalColoring"] = {
        "useConditionalColoring": False,
        "paletteSingleColor": {"index": -1, "color": color.value},
    }


def _apply_kpi_thresholds(child_props: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Compile KPI or gauge segment colors. Absent thresholds leave the object unchanged."""
    thresholds = obj_spec.thresholds
    if thresholds is None:
        return
    icons = thresholds.icons or [None] * len(thresholds.colors)
    child_props["color"] = {"useBaseColors": "off"}
    child_props["qHyperCubeDef"]["qMeasures"][0]["qDef"]["conditionalColoring"] = {
        "useConditionalColoring": True,
        "segments": {
            "limits": [
                {"value": _threshold_limit_value(limit), "gradient": False}
                for limit in thresholds.limits
            ],
            "paletteColors": [
                {
                    "index": -1,
                    "color": color,
                    **({"icon": {"up": "R", "down": "S"}[icon]} if icon is not None else {}),
                }
                for color, icon in zip(thresholds.colors, icons, strict=True)
            ],
        },
    }


def _measure_reference_line(obj_id: str, index: int, line: ReferenceLineSpec) -> dict[str, Any]:
    if line.show_value:
        value_label: Any = (
            str(line.value)
            if line.expression is None
            else {"qStringExpression": {"qExpr": line.expression}}
        )
    else:
        value_label = ""
    return {
        "show": (
            True
            if line.show_condition is None
            else {"qValueExpression": {"qExpr": line.show_condition}}
        ),
        "label": line.label,
        "showLabel": True,
        "showValue": line.show_value,
        "paletteColor": {"index": -1, "color": line.color},
        "refLineExpr": {
            "value": (
                line.value
                if line.expression is None
                else {"qValueExpression": {"qExpr": line.expression}}
            ),
            "label": value_label,
        },
        "cId": _cid(f"{obj_id}:reference:{index}"),
    }


def _dimension_reference_line(
    obj_id: str, index: int, line: DimensionReferenceLineSpec
) -> dict[str, Any]:
    if line.value is not None:
        position: dict[str, Any] = {"value": line.value}
        value_label: Any = str(line.value)
    elif line.expression is not None:
        position = {"value": {"qValueExpression": {"qExpr": line.expression}}}
        value_label = {"qStringExpression": {"qExpr": line.expression}}
    elif line.text is not None:
        position = {"stringValue": line.text}
        value_label = line.text
    else:
        assert line.text_expression is not None
        position = {"stringValue": {"qStringExpression": {"qExpr": line.text_expression}}}
        value_label = {"qStringExpression": {"qExpr": line.text_expression}}
    style: dict[str, Any] = {}
    if line.line_thickness is not None:
        style["lineThickness"] = line.line_thickness
    if line.line_pattern is not None:
        style["lineType"] = line.line_pattern
    compiled: dict[str, Any] = {
        "label": line.label,
        "showLabel": True if line.show_label is None else line.show_label,
        "showValue": line.show_value,
        "paletteColor": {"index": -1, "color": line.color},
        "refLineExpr": {**position, "label": value_label if line.show_value else ""},
        "cId": _cid(f"{obj_id}:dimension-reference:{index}"),
    }
    if line.align is not None:
        compiled["align"] = line.align
    if line.colored_background is not None:
        compiled["coloredBackground"] = line.colored_background
    if style:
        compiled["style"] = style
    if line.show_condition is not None:
        compiled["show"] = {"qValueExpression": {"qExpr": line.show_condition}}
    return compiled


def _apply_reference_lines(child_props: dict[str, Any], obj_spec: ObjectSpec, obj_id: str) -> None:
    """Compile measure and dimension reference lines onto charts that render them."""
    if obj_spec.reference_lines is not None:
        references = [
            _measure_reference_line(obj_id, index, line)
            for index, line in enumerate(obj_spec.reference_lines)
        ]
        if obj_spec.type == "scatter":
            for reference in references:
                reference["refLineExpr"]["cId"] = reference.pop("cId")
            child_props["refLine"] = {
                "refLinesX": [
                    reference
                    for line, reference in zip(obj_spec.reference_lines, references, strict=True)
                    if line.axis == "x"
                ],
                "refLinesY": [
                    reference
                    for line, reference in zip(obj_spec.reference_lines, references, strict=True)
                    if line.axis == "y"
                ],
            }
        elif obj_spec.type == "combo":
            child_props["refLine"] = {
                "refLines": [
                    reference
                    for line, reference in zip(obj_spec.reference_lines, references, strict=True)
                    if line.axis != "secondary"
                ]
            }
            secondary = [
                reference
                for line, reference in zip(obj_spec.reference_lines, references, strict=True)
                if line.axis == "secondary"
            ]
            if secondary:
                child_props["refLine"]["refLines2"] = secondary
        else:
            child_props["refLine"] = {"refLines": references}
    if obj_spec.dimension_reference_lines is not None:
        child_props.setdefault("refLine", {})["dimRefLines"] = [
            _dimension_reference_line(obj_id, index, line)
            for index, line in enumerate(obj_spec.dimension_reference_lines)
        ]


def _compile_gauge_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a gauge object: one measure on a fixed or expression-bounded axis."""
    meas_key = obj_spec.resolved_measures()[0]
    m_spec = ctx.spec_copy.measures[meas_key]
    axis: dict[str, Any] = {"show": "all", "spacing": 1}
    if obj_spec.gauge_min is not None:
        axis["min"] = obj_spec.gauge_min
    elif obj_spec.gauge_min_expression is not None:
        axis["min"] = {"qValueExpression": {"qExpr": obj_spec.gauge_min_expression}}
    if obj_spec.gauge_max is not None:
        axis["max"] = obj_spec.gauge_max
    elif obj_spec.gauge_max_expression is not None:
        axis["max"] = {"qValueExpression": {"qExpr": obj_spec.gauge_max_expression}}
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "gauge"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "gauge",
        "version": "2.2.0",
        "gaugetype": obj_spec.gauge_type or "radial",
        # The Engine only auto-orients a gauge that has no declared orientation.
        "autoOrientation": obj_spec.gauge_orientation is None,
        **(
            {"orientation": obj_spec.gauge_orientation}
            if obj_spec.gauge_orientation is not None
            else {}
        ),
        **(
            {"showDetails": obj_spec.gauge_show_details}
            if obj_spec.gauge_show_details is not None
            else {}
        ),
        "measureAxis": axis,
        "color": {"useBaseColors": "off"},
        "qHyperCubeDef": {
            "qDimensions": [],
            "qMeasures": [
                {
                    "qLibraryId": ctx.meas_id_map[meas_key],
                    "qDef": {
                        **_measure_label(m_spec),
                        **_label_expression_property("qLabelExpression", m_spec.label_expression),
                        "qDef": ctx.measure_expression_map[meas_key],
                        "qGrouping": "N",
                        "autoSort": True,
                        "cId": _cid(f"{ctx.obj_id}:meas:0"),
                        "numFormatFromTemplate": True,
                    },
                    "qSortBy": {"qSortByNumeric": -1},
                }
            ],
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 1, "qWidth": 1}],
        },
    }
    if obj_spec.gauge_angle is not None:
        child_props["angle"] = obj_spec.gauge_angle
    if obj_spec.gauge_value_mode is not None:
        child_props["valueMode"] = obj_spec.gauge_value_mode
    if obj_spec.gauge_max_segments is not None:
        child_props["maxSegments"] = obj_spec.gauge_max_segments
    return child_props


def _compile_kpi_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a kpi object into its Engine child properties."""
    meas_key = obj_spec.resolved_measures()[0]
    m_spec = ctx.spec_copy.measures[meas_key]
    cid = _cid(f"{ctx.obj_id}:meas:0")
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "kpi"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "kpi",
        **({"version": obj_spec.renderer_version} if obj_spec.renderer_version else {}),
        "showMeasureTitle": (
            obj_spec.kpi_show_measure_title if obj_spec.kpi_show_measure_title is not None else True
        ),
        "showSecondMeasureTitle": True,
        "textAlign": obj_spec.kpi_text_align or "center",
        **(
            {"layoutBehavior": obj_spec.layout_behavior}
            if obj_spec.layout_behavior is not None
            else {}
        ),
        "fontSize": {"small": "S", "medium": "M", "large": "L"}[obj_spec.kpi_font_size or "medium"],
        **(
            {
                "style": {
                    "background": (
                        {
                            "useColorExpression": True,
                            "colorExpression": obj_spec.kpi_background.expression,
                        }
                        if isinstance(obj_spec.kpi_background, KpiBackgroundExpressionSpec)
                        else {
                            "useColorExpression": False,
                            "color": {
                                "index": -1,
                                "color": (
                                    None
                                    if obj_spec.kpi_background is False
                                    else obj_spec.kpi_background
                                ),
                            },
                        }
                    )
                }
            }
            if obj_spec.kpi_background is not None
            else {}
        ),
        **(
            {
                "useLink": True,
                "sheetLink": ctx.sheet_ids[obj_spec.kpi_link_sheet],
                **(
                    {"openUrlInNewTab": obj_spec.kpi_link_new_tab}
                    if obj_spec.kpi_link_new_tab is not None
                    else {}
                ),
            }
            if obj_spec.kpi_link_sheet is not None
            else {}
        ),
        "qHyperCubeDef": {
            "qDimensions": [],
            "qMeasures": [
                {
                    "qLibraryId": ctx.meas_id_map[meas_key],
                    "qDef": {
                        **_measure_entry_label(m_spec),
                        **_label_expression_property("qLabelExpression", m_spec.label_expression),
                        "qDef": ctx.measure_expression_map[meas_key],
                        "qGrouping": "N",
                        "autoSort": True,
                        "cId": cid,
                        "numFormatFromTemplate": True,
                        **_measure_entry_format(m_spec, ctx.meas_format_map[meas_key]),
                    },
                    "qSortBy": {
                        "qSortByNumeric": -1,
                        "qSortByLoadOrder": 1,
                        "qExpression": {},
                    },
                }
            ],
            # Qlik's own KPI fetches a 500-wide page, whatever it displays.
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 10, "qWidth": 500}],
        },
    }
    return child_props


def _compile_text_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a markdown text tile; it carries no hypercube."""
    assert obj_spec.markdown is not None
    return {
        "qInfo": {"qId": ctx.obj_id, "qType": "text-image"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "text-image",
        "markdown": obj_spec.markdown,
    }


def _compile_container_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a tab container: one child per declared tab."""
    tabs = obj_spec.tabs or []
    return {
        "qInfo": {"qId": ctx.obj_id, "qType": "container"},
        "qMetaDef": {},
        "visualization": "container",
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "showTabs": (
            obj_spec.container_show_tabs if obj_spec.container_show_tabs is not None else True
        ),
        "useDropdown": (
            obj_spec.container_use_dropdown if obj_spec.container_use_dropdown is not None else True
        ),
        "useScrollButton": (
            obj_spec.container_use_scroll_buttons
            if obj_spec.container_use_scroll_buttons is not None
            else True
        ),
        "showIcons": (
            obj_spec.container_show_icons if obj_spec.container_show_icons is not None else False
        ),
        **(
            {"showDetails": obj_spec.container_show_details}
            if obj_spec.container_show_details is not None
            else {}
        ),
        **(
            {"disableNavMenu": obj_spec.container_disable_nav_menu}
            if obj_spec.container_disable_nav_menu is not None
            else {}
        ),
        "borders": obj_spec.container_borders or "auto",
        "qChildListDef": {
            "qData": {
                "visualization": "/visualization",
                "containerChildId": "/containerChildId",
                "qExtendsId": "/qExtendsId",
                "title": "/title",
            }
        },
        "children": [
            {
                "refId": _cid(f"{ctx.obj_id}:tab:{tab.object}"),
                "label": tab.label,
                "isMaster": False,
                **(
                    {"condition": _string_expression(tab.show_condition.expression, "")}
                    if tab.show_condition is not None
                    else {}
                ),
            }
            for tab in tabs
        ],
        "defaultTab": ctx.object_ids[(ctx.sheet_key, obj_spec.default_tab or tabs[0].object)],
    }


def _compile_layout_container_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a layout container; child bounds and conditions are filled when nesting."""
    return {
        "qInfo": {"qId": ctx.obj_id, "qType": "sn-layout-container"},
        "qMetaDef": {},
        "visualization": "sn-layout-container",
        "version": "4.15.0",
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "disableNavMenu": True,
        "objects": [],
        "qChildListDef": {
            "qData": {
                "visualization": "/visualization",
                "qExtendsId": "/qExtendsId",
                "title": "/title",
                "childRefId": "/childRefId",
                "visible": "/visible",
            }
        },
        "showGridLines": False,
        "gridColumnCount": 36,
        "gridRowCount": 24,
        "snapToGrid": False,
        "constrainToContainer": False,
        "components": [],
    }


def _tooltip_attributes(tooltip: ChartTooltipSpec) -> list[dict[str, Any]]:
    """Translate a declared tooltip into the chart's attribute expressions."""
    auto_format = {"qType": "U", "qnDec": 10, "qUseThou": 0, "qFmt": "", "qDec": "", "qThou": ""}

    def attribute(
        kind: str, label: str | None, expression: str | None, fmt: MeasureFormat | None = None
    ) -> dict[str, Any]:
        return {
            "id": kind,
            "qAttribute": True,
            "qLabel": label or "",
            "qLabelExpression": "",
            "qExpression": expression[1:] if expression is not None else "",
            "qLibraryId": "",
            "qNumFormat": dict(_format_for(fmt) if fmt is not None else auto_format),
        }

    attributes = [
        attribute(kind, label, expression)
        for kind, label, expression in (
            ("customTooltipTitle", tooltip.title, tooltip.title_expression),
            ("customTooltipDescription", tooltip.description, tooltip.description_expression),
        )
        if label is not None or expression is not None
    ]
    attributes.extend(
        attribute("customTooltipExpression", row.label, row.expression, row.format)
        for row in tooltip.rows
    )
    return attributes


def _apply_object_tooltip(child_props: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Emit the custom-tooltip block; native charts read attributes off the last dimension."""
    tooltip = obj_spec.tooltip
    if tooltip is None:
        return
    child_props["tooltip"] = {"auto": False, "hideBasic": tooltip.hide_basic}
    attributes = _tooltip_attributes(tooltip)
    if attributes:
        dimension = child_props["qHyperCubeDef"]["qDimensions"][-1]
        dimension.setdefault("qAttributeExpressions", []).extend(attributes)


def _apply_object_color(
    child_props: dict[str, Any], obj_spec: ObjectSpec, spec_copy: FrontendSpec
) -> None:
    """Apply a declared chart colour, leaving undeclared charts without a colour block.

    The emitted block, including its base defaults and the colour-by-expression attribute
    expression, matches the authoring snapshot's compiler exactly; a chart that declares no
    colour gets no ``color`` key on either side, so existing baselines replay unchanged.
    """
    color_spec = obj_spec.color
    if color_spec is None:
        return
    # Start from the default block the chart compilers already emit, so a declared colour
    # differs only in the fields the declaration decides (and matches the reference).
    color = _chart_color()
    color["auto"] = False
    if color_spec.mode == "single":
        color["paletteColor"] = {"index": -1, "color": color_spec.value}
    else:
        expression = color_spec.expression
        if color_spec.mode == "categories":
            dimension = spec_copy.dimensions[color_spec.dimension or ""]
            assert dimension.field is not None
            expression = color_spec.category_expression(dimension.field)
        assert expression is not None
        color.update(
            mode="byExpression",
            paletteColor={"index": 6},
            colorExpression=expression,
        )
        measures = child_props["qHyperCubeDef"]["qMeasures"]
        targets = measures[:1] if obj_spec.type in ("scatter", "combo") else measures
        for measure in targets:
            measure.setdefault("qAttributeExpressions", []).append(
                {"qExpression": expression[1:], "id": "colorByExpression"}
            )
    child_props["color"] = color


def _compile_bullet_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a native bullet measure, optional target and segments."""
    measure_key = obj_spec.resolved_measures()[0]
    measure_spec = ctx.spec_copy.measures[measure_key]
    measure_definition: dict[str, Any] = {
        "qLabel": measure_spec.label,
        **_label_expression_property("qLabelExpression", measure_spec.label_expression),
        "qDef": ctx.measure_expression_map[measure_key],
        "qGrouping": "N",
        "autoSort": True,
        "cId": _cid(f"{ctx.obj_id}:meas:0"),
        "numFormatFromTemplate": True,
        "autoMinMax": True,
    }
    _apply_axis_range(measure_definition, obj_spec.bullet_min, obj_spec.bullet_max)
    if obj_spec.thresholds is not None:
        measure_definition["useSegments"] = True
        measure_definition["conditionalColoring"] = {
            "segments": {
                "limits": [
                    {
                        "value": _threshold_limit_value(limit),
                        "gradient": False,
                    }
                    for limit in obj_spec.thresholds.limits
                ],
                "paletteColors": [
                    {"index": -1, "color": color} for color in obj_spec.thresholds.colors
                ],
            }
        }
    measure: dict[str, Any] = {
        "qLibraryId": ctx.meas_id_map[measure_key],
        "qDef": measure_definition,
        "qSortBy": {"qSortByNumeric": -1},
    }
    attribute_expressions = []
    if obj_spec.bullet_target is not None:
        attribute_expressions.append(
            {
                "qExpression": str(obj_spec.bullet_target),
                "qLibraryId": "",
                "qAttribute": True,
                "id": "bullet-target",
            }
        )
    if obj_spec.thresholds is not None:
        attribute_expressions.extend(
            {
                "qExpression": (
                    limit.expression if isinstance(limit, ThresholdExpressionSpec) else str(limit)
                ),
                "qLibraryId": "",
                "qAttribute": True,
                "id": "bullet-segment",
            }
            for limit in obj_spec.thresholds.limits
        )
    if attribute_expressions:
        measure["qAttributeExpressions"] = attribute_expressions
    dim_objs = []
    for index, dim_key in enumerate(obj_spec.resolved_dimensions()):
        dimension_spec = ctx.spec_copy.dimensions[dim_key]
        dim_objs.append(
            {
                "qLibraryId": ctx.dim_id_map[dim_key],
                "qDef": {
                    "qGrouping": dimension_spec.grouping,
                    "qFieldDefs": dimension_spec.q_field_defs,
                    "qFieldLabels": dimension_spec.q_field_labels,
                    **_label_expression_property(
                        "qLabelExpression", dimension_spec.label_expression
                    ),
                    "qSortCriterias": _dimension_sort_criteria(dimension_spec),
                    "qNumberPresentations": [],
                    "qActiveField": 0,
                    "autoSort": True,
                    "cId": _cid(f"{ctx.obj_id}:dim:{index}"),
                    **_others_label_property(obj_spec),
                },
            }
        )
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "bulletchart"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "bulletchart",
        "version": "1.0.0",
        "color": _chart_color(),
        "dimensionAxis": {"show": "all", "label": "auto", "dock": "near"},
        "measureAxis": {
            "show": "all",
            "dock": "near",
            "spacing": 1,
            "commonRange": obj_spec.bullet_common_range or False,
        },
        "qHyperCubeDef": {
            "qDimensions": dim_objs,
            "qMeasures": [measure],
            "qInterColumnSortOrder": list(range(len(dim_objs) + 1)),
            **({"qSuppressMissing": True} if obj_spec.suppress_missing else {}),
            **({"qSuppressZero": True} if obj_spec.suppress_zero_values else {}),
            "qInitialDataFetch": [
                {
                    "qTop": 0,
                    "qLeft": 0,
                    "qHeight": 100,
                    "qWidth": len(dim_objs) + 1,
                }
            ],
        },
    }
    if obj_spec.bullet_orientation is not None:
        child_props["orientation"] = obj_spec.bullet_orientation
    if obj_spec.color is not None:
        child_props["color"].update(
            {
                "auto": False,
                "mode": "primary",
                "paletteColor": {
                    "index": -1,
                    "color": obj_spec.color.value,
                },
            }
        )
    if obj_spec.bullet_target_color is not None:
        child_props["color"]["target"] = {
            "paletteColor": {
                "index": -1,
                "color": obj_spec.bullet_target_color,
            }
        }
    return child_props


def _compile_waterfall_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile one native waterfall step per ordered measure occurrence."""
    measure_keys = obj_spec.resolved_measures()
    operations = obj_spec.waterfall_operations or ["add"] * len(measure_keys)
    waterfall_measures = []
    for idx, (meas_key, operation) in enumerate(zip(measure_keys, operations, strict=True)):
        m_spec = ctx.spec_copy.measures[meas_key]
        value_type = {
            "add": "NORMAL",
            "subtract": "INVERSE",
            "subtotal": "SUBTOTAL",
        }[operation]
        waterfall_measures.append(
            {
                "qLibraryId": ctx.meas_id_map[meas_key],
                "qDef": {
                    **_measure_label(m_spec),
                    **_label_expression_property("qLabelExpression", m_spec.label_expression),
                    "qDef": ctx.measure_expression_map[meas_key],
                    "qGrouping": "N",
                    "autoSort": True,
                    "cId": _cid(f"{ctx.obj_id}:meas:{idx}"),
                    "numFormatFromTemplate": True,
                    "valueType": value_type,
                },
                "qSortBy": {"qSortByNumeric": -1},
            }
        )
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "waterfallchart"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "waterfallchart",
        "color": {
            "auto": False,
            "positiveValue": {"paletteColor": {"index": -1, "color": "#91C26A"}},
            "negativeValue": {"paletteColor": {"index": -1, "color": "#F8981D"}},
            "subtotal": {"paletteColor": {"index": -1, "color": "#52A2CC"}},
        },
        "qDef": {
            "qNumFormat": {},
            "numFormatFromTemplate": True,
            "isCustomFormatted": False,
        },
        "dataPoint": {"showLabels": True},
        "dimensionAxis": {"dock": "near", "label": "auto", "show": "labels"},
        "measureAxis": {
            "autoMinMax": True,
            "dock": "near",
            "max": 10,
            "min": 0,
            "minMax": "min",
            "show": "labels",
            "spacing": 1,
        },
        "refLine": {"refLines": []},
        "legend": {"show": True, "dock": "auto", "showTitle": True},
        "gridlines": {"auto": True, "spacing": 2},
        "qHyperCubeDef": {
            "qDimensions": [],
            "qMeasures": waterfall_measures,
            "qInitialDataFetch": [
                {
                    "qTop": 0,
                    "qLeft": 0,
                    "qHeight": 1,
                    "qWidth": len(waterfall_measures),
                }
            ],
        },
    }
    return child_props


def _boxplot_definition(options: BoxplotOptionsSpec) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "presentation": {"whiskers": {"show": options.show_whiskers is True}},
    }
    mode = options.mode
    if mode != "custom":
        default, parameter = {
            "tukey": (1.5, options.tukey),
            "fractiles": (0.01, options.fractiles),
            "stdDev": (3, options.std_dev),
        }[mode]
        definition["calculations"] = {
            "auto": True,
            "mode": mode,
            "parameters": {mode: default if parameter is None else parameter},
        }
        return definition

    assert options.elements is not None  # enforced by the options model
    definition["calculations"] = {"auto": False}
    elements = {}
    for key, element in options.elements.configured():
        first, *rest = key.split("_")
        native_key = first + "".join(part.title() for part in rest)
        value: dict[str, Any] = {"expression": {"qValueExpression": {"qExpr": element.expression}}}
        if element.name is not None:
            value["name"] = {
                "qStringExpression": {"qExpr": "='" + element.name.replace("'", "''") + "'"}
            }
        elements[native_key] = value
    definition["elements"] = elements
    return definition


def _compile_distribution_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile the cube shared by native distribution and box plots."""
    is_boxplot = obj_spec.type == "boxplot"
    dimensions = []
    for index, key in enumerate(obj_spec.resolved_dimensions()):
        dim = ctx.spec_copy.dimensions[key]
        dimensions.append(
            {
                "qLibraryId": ctx.dim_id_map[key],
                "qDef": {
                    "qGrouping": dim.grouping,
                    "qFieldDefs": dim.q_field_defs,
                    "qFieldLabels": dim.q_field_labels,
                    **(
                        {"qSortCriterias": _dimension_sort_criteria(dim), "autoSort": True}
                        if is_boxplot
                        else _label_expression_property("qLabelExpression", dim.label_expression)
                    ),
                    "cId": _cid(f"{ctx.obj_id}:dim:{index}"),
                },
                "qNullSuppression": True,
            }
        )
    key = obj_spec.resolved_measures()[0]
    measure = ctx.spec_copy.measures[key]
    width = len(dimensions) + 1
    properties: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": ctx.vis_type},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": ctx.vis_type,
        "qHyperCubeDef": {
            "qDimensions": dimensions,
            "qMeasures": [
                {
                    "qLibraryId": ctx.meas_id_map[key],
                    "qDef": {
                        "qLabel": measure.label,
                        **_label_expression_property("qLabelExpression", measure.label_expression),
                        "qDef": ctx.measure_expression_map[key],
                        "numFormatFromTemplate": True,
                        "cId": _cid(f"{ctx.obj_id}:meas:0"),
                    },
                }
            ],
            "qInterColumnSortOrder": list(range(width)),
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": width}],
        },
    }
    if is_boxplot:
        options = obj_spec.boxplot or BoxplotOptionsSpec()
        properties.update(
            boxplotDef=_boxplot_definition(options),
            orientation=options.orientation or "vertical",
            gridlines=_grid_line(options.grid_spacing or "auto"),
        )
    elif (presentation := obj_spec.distribution_presentation) is not None:
        properties["orientation"] = presentation.orientation
        properties["presentation"] = {
            "visibleComponents": presentation.components,
            "dataPoint": {
                "bubbleScales": presentation.point_size,
                "displacement": presentation.displacement,
            },
        }
    return properties


def _compile_histogram_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a histogram whose counts Qlik derives from one field."""
    key = obj_spec.resolved_dimensions()[0]
    dim = ctx.spec_copy.dimensions[key]
    properties: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "histogram"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "histogram",
        "qHyperCubeDef": {
            "qDimensions": [
                {
                    "qLibraryId": ctx.dim_id_map[key],
                    "qDef": {
                        "qGrouping": dim.grouping,
                        "qFieldDefs": dim.q_field_defs,
                        "qFieldLabels": dim.q_field_labels,
                        **_label_expression_property("qLabelExpression", dim.label_expression),
                        "qSortCriterias": _dimension_sort_criteria(dim),
                        "autoSort": True,
                        "cId": _cid(f"{ctx.obj_id}:dim:0"),
                    },
                }
            ],
            "qMeasures": [],
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": 1}],
        },
    }
    if obj_spec.histogram_bar_color is not None:
        palette = (
            {"index": 6}
            if obj_spec.histogram_bar_color is False
            else {"index": -1, "color": obj_spec.histogram_bar_color}
        )
        properties["color"] = {"barColor": {"paletteColor": palette}}
    if obj_spec.histogram_show_labels is not None:
        properties["dataPoint"] = {"showLabels": obj_spec.histogram_show_labels}
    if (bins := obj_spec.histogram_bins) is not None:
        native: dict[str, Any] = {"auto": bins.mode == "auto"}
        if bins.mode == "count":
            native.update(binMode="maxCount", binCount=bins.count)
        elif bins.mode == "size":
            native.update(binMode="size", binSize=bins.size)
            if bins.offset is not None:
                native["offset"] = bins.offset
        if bins.count_distinct is not None:
            native["countDistinct"] = bins.count_distinct
        properties["bins"] = native
    return properties


def _compile_axis_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile charts that share the ordered dimension/measure cube."""
    dim_objs = []
    for idx, dim_key in enumerate(obj_spec.resolved_dimensions()):
        d_spec = ctx.spec_copy.dimensions[dim_key]
        dim_obj: dict[str, Any] = {
            "qLibraryId": ctx.dim_id_map[dim_key],
            "qDef": {
                "qGrouping": d_spec.grouping,
                "qFieldDefs": d_spec.q_field_defs,
                "qFieldLabels": d_spec.q_field_labels,
                **_label_expression_property("qLabelExpression", d_spec.label_expression),
                "qSortCriterias": _dimension_sort_criteria(d_spec),
                "qNumberPresentations": [],
                "qActiveField": 0,
                "autoSort": True,
                "cId": _cid(f"{ctx.obj_id}:dim:{idx}"),
                **_others_label_property(obj_spec),
            },
        }
        if obj_spec.show_all_values:
            dim_obj["qShowAll"] = True
        dim_objs.append(dim_obj)

    _sort_dimension_by_measure(dim_objs[0], obj_spec, ctx.measure_expression_map)

    meas_objs = []
    for idx, m_key in enumerate(obj_spec.resolved_measures()):
        m_spec = ctx.spec_copy.measures[m_key]
        m_cid = _cid(f"{ctx.obj_id}:meas:{idx}")
        meas_objs.append(
            {
                "qLibraryId": ctx.meas_id_map[m_key],
                "qDef": {
                    **_measure_label(m_spec),
                    **_label_expression_property("qLabelExpression", m_spec.label_expression),
                    "qDef": ctx.measure_expression_map[m_key],
                    "qGrouping": "N",
                    "autoSort": True,
                    "cId": m_cid,
                    "numFormatFromTemplate": True,
                    **_line_series_style(obj_spec, m_key),
                },
                "qSortBy": {
                    "qSortByNumeric": -1,
                    "qSortByLoadOrder": 1,
                    "qExpression": {},
                },
            }
        )

    col_count = len(dim_objs) + len(meas_objs)
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": ctx.vis_type},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": ctx.vis_type,
        "qHyperCubeDef": {
            "qDimensions": dim_objs,
            "qMeasures": meas_objs,
            "qInterColumnSortOrder": list(range(col_count)),
            **({"qSuppressMissing": True} if obj_spec.suppress_missing else {}),
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": col_count}],
        },
    }
    if obj_spec.type == "mekko":
        child_props.update(version="1.0.0", cellColor={"mode": "auto"})
        return child_props
    if obj_spec.type == "treemap":
        cube = child_props["qHyperCubeDef"]
        cube.update(
            qMode="K",
            qNoOfLeftDims=-1,
            qSortbyYValue=-1,
            qIndentMode=True,
            qShowTotalsAbove=True,
            qMaxStackedCells=3000,
            qAlwaysFullyExpanded=True,
        )
        # Treemaps suppress missing values by default. False is omitted on readback.
        if obj_spec.suppress_missing is not False:
            cube["qSuppressMissing"] = True
        child_props.update(
            color=_chart_color(),
            legend={"show": True, "dock": "auto", "showTitle": True},
            labels={
                "auto": False,
                **dict.fromkeys(("headers", "overlay", "leaves", "values"), obj_spec.show_labels),
            },
        )
        return child_props
    child_props.update(
        {
            **(
                {"version": obj_spec.renderer_version}
                if obj_spec.renderer_version is not None
                else {}
            ),
            "color": _chart_color(),
            "nullMode": obj_spec.null_mode or "gap",
            "dataPoint": {
                "show": True if obj_spec.line_show_points is None else obj_spec.line_show_points,
                **(
                    {"showLabels": obj_spec.line_show_labels}
                    if obj_spec.line_show_labels is not None
                    else {}
                ),
            },
            "legend": {"show": True, "dock": "auto", "showTitle": True},
            "dimensionAxis": {
                "continuousAuto": True,
                "show": "all",
                "label": obj_spec.x_axis_label if obj_spec.x_axis_label is not None else "auto",
                "dock": "near",
            },
            "measureAxis": {
                "show": "all",
                "dock": "near",
                "spacing": 1,
                "autoMinMax": True,
                "label": obj_spec.y_axis_label if obj_spec.y_axis_label is not None else "auto",
            },
        }
    )
    if obj_spec.type == "pie":
        # A pie renders no axes: it drops both axis blocks and reports share labels instead.
        child_props.pop("nullMode")
        child_props.pop("dimensionAxis")
        child_props.pop("measureAxis")
        child_props["dimensionTitle"] = True
        child_props["dataPoint"] = {
            "auto": False if obj_spec.pie_auto is None else obj_spec.pie_auto,
            "labelMode": obj_spec.pie_label_mode or "share",
        }
        child_props["donut"] = {"showAsDonut": obj_spec.pie_as_donut is True}
        return child_props
    _apply_measure_axis_range(child_props["measureAxis"], obj_spec)
    if obj_spec.line_style is not None:
        child_props["lineType"] = obj_spec.line_style
    if obj_spec.line_stacked_area is not None:
        child_props["stackedArea"] = obj_spec.line_stacked_area
    if obj_spec.line_separate_stacking is not None:
        child_props["separateStacking"] = obj_spec.line_separate_stacking
    if obj_spec.line_prefer_continuous_axis is not None:
        child_props["preferContinuousAxis"] = obj_spec.line_prefer_continuous_axis
    if obj_spec.type == "bar":
        del child_props["nullMode"]
        grouping = obj_spec.grouping or "grouped"
        child_props["barGrouping"] = {
            "grouping": "percentStacked" if grouping == "percent" else grouping
        }
        if grouping in ("stacked", "percent"):
            # This DSL uses one dimension and multiple measure series. The
            # native client submitted straight mode for this shape; K is the
            # separate stacked-pivot representation.
            child_props["qHyperCubeDef"]["qMode"] = "S"
        child_props["orientation"] = obj_spec.orientation or "vertical"
        child_props["dataPoint"] = {
            "showLabels": obj_spec.show_labels,
            "showTotalLabels": (
                True if obj_spec.bar_show_total_labels is None else obj_spec.bar_show_total_labels
            ),
            **(
                {"showSegmentLabels": obj_spec.bar_show_segment_labels}
                if obj_spec.bar_show_segment_labels is not None
                else {}
            ),
        }
        child_props["dimensionAxis"]["axisDisplayMode"] = "auto"
    return child_props


def _compile_combo_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a combo object into its Engine child properties."""
    dim_key = obj_spec.resolved_dimensions()[0]
    d_spec = ctx.spec_copy.dimensions[dim_key]
    dim_obj: dict[str, Any] = {
        "qLibraryId": ctx.dim_id_map[dim_key],
        "qDef": {
            "qGrouping": d_spec.grouping,
            "qFieldDefs": d_spec.q_field_defs,
            "qFieldLabels": d_spec.q_field_labels,
            **_label_expression_property("qLabelExpression", d_spec.label_expression),
            "qSortCriterias": _dimension_sort_criteria(d_spec),
            "qNumberPresentations": [],
            "qActiveField": 0,
            "autoSort": True,
            "cId": _cid(f"{ctx.obj_id}:dim:0"),
            **_others_label_property(obj_spec),
        },
    }
    if obj_spec.show_all_values:
        dim_obj["qShowAll"] = True
    _sort_dimension_by_measure(dim_obj, obj_spec, ctx.measure_expression_map)
    combo_measures = []
    for idx, series in enumerate(obj_spec.series or []):
        m_spec = ctx.spec_copy.measures[series.measure]
        combo_measures.append(
            {
                "qLibraryId": ctx.meas_id_map[series.measure],
                "qDef": {
                    **_measure_label(m_spec),
                    **_label_expression_property("qLabelExpression", m_spec.label_expression),
                    "qDef": ctx.measure_expression_map[series.measure],
                    "qGrouping": "N",
                    "autoSort": True,
                    "cId": _cid(f"{ctx.obj_id}:meas:{idx}"),
                    "numFormatFromTemplate": True,
                    "series": {"type": series.type, "axis": series.axis},
                },
                "qSortBy": {
                    "qSortByNumeric": -1,
                    "qSortByLoadOrder": 1,
                    "qExpression": {},
                },
            }
        )
    col_count = 1 + len(combo_measures)
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "combochart"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "combochart",
        "version": "1.33.8",
        "color": _chart_color(),
        "barGrouping": {"grouping": "grouped"},
        "orientation": obj_spec.orientation or "vertical",
        "nullMode": obj_spec.null_mode or "gap",
        "dataPoint": {"show": True, "showBarTotalLabels": True},
        "legend": {"show": True, "dock": "auto", "showTitle": True},
        "dimensionAxis": {
            "continuousAuto": True,
            "show": "all",
            "label": obj_spec.x_axis_label if obj_spec.x_axis_label is not None else "auto",
            "dock": "near",
        },
        "measureAxes": [
            {
                "show": "all",
                "dock": "near",
                "spacing": 1,
                "autoMinMax": True,
                "label": obj_spec.y_axis_label if obj_spec.y_axis_label is not None else "auto",
            },
            {
                "show": "all",
                "dock": "far",
                "spacing": 1,
                "autoMinMax": True,
            },
        ],
    }
    _apply_measure_axis_range(child_props["measureAxes"][0], obj_spec)
    child_props["qHyperCubeDef"] = {
        "qDimensions": [dim_obj],
        "qMeasures": combo_measures,
        "qInterColumnSortOrder": list(range(col_count)),
        **({"qSuppressMissing": True} if obj_spec.suppress_missing else {}),
        "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": col_count}],
    }
    return child_props


def _compile_pivot_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a pivot object into its Engine child properties."""
    dim_objs = []
    for idx, d_key in enumerate(obj_spec.resolved_dimensions()):
        d_spec = ctx.spec_copy.dimensions[d_key]
        d_cid = _cid(f"{ctx.obj_id}:dim:{idx}")
        dim_obj: dict[str, Any] = {
            "qLibraryId": ctx.dim_id_map[d_key],
            "qDef": {
                "qGrouping": d_spec.grouping,
                "qFieldDefs": d_spec.q_field_defs,
                "qFieldLabels": d_spec.q_field_labels,
                "qSortCriterias": _dimension_sort_criteria(d_spec),
                "qNumberPresentations": [],
                "qActiveField": 0,
                "autoSort": _auto_sort(obj_spec, d_key),
                "cId": d_cid,
                # Qlik writes this label only where the author set one; emitting a
                # default made an adopted pivot differ on a cosmetic key.
                **(
                    {"othersLabel": obj_spec.others_label}
                    if obj_spec.others_label is not None
                    else {}
                ),
            },
        }
        if obj_spec.show_all_values:
            dim_obj["qShowAll"] = True
        dim_objs.append(dim_obj)

    _sort_dimension_by_measure(dim_objs[0], obj_spec, ctx.measure_expression_map)

    if (
        obj_spec.type == "pivot"
        and obj_spec.pivot is not None
        and obj_spec.pivot.sort_by_first_measure is not None
        and obj_spec.resolved_measures()
    ):
        # Qlik stores a measure sort on the first pivot dimension as an expression
        # criterion; nothing else about the dimension changes.
        first_measure = obj_spec.resolved_measures()[0]
        direction = -1 if obj_spec.pivot.sort_by_first_measure == "desc" else 1
        dim_objs[0]["qDef"]["qSortCriterias"] = [
            {
                "qExpression": {"qv": ctx.measure_expression_map[first_measure]},
                "qSortByExpression": direction,
                "qSortByLoadOrder": 1,
            }
        ]

    meas_objs = []
    for idx, m_key in enumerate(obj_spec.resolved_measures()):
        m_spec = ctx.spec_copy.measures[m_key]
        m_cid = _cid(f"{ctx.obj_id}:meas:{idx}")
        measure_obj: dict[str, Any] = {
            "qLibraryId": ctx.meas_id_map[m_key],
            "qDef": {
                **_measure_label(m_spec),
                **_label_expression_property("qLabelExpression", m_spec.label_expression),
                "qDef": ctx.measure_expression_map[m_key],
                "qGrouping": "N",
                "autoSort": True,
                "cId": m_cid,
                "numFormatFromTemplate": True,
            },
            "qSortBy": {
                "qSortByNumeric": -1,
                "qSortByLoadOrder": 1,
                "qExpression": {},
            },
        }
        if obj_spec.cell_background_expression is not None:
            measure_obj["qAttributeExpressions"] = [
                {"qExpression": obj_spec.cell_background_expression},
                {},
            ]
        meas_objs.append(measure_obj)

    dimension_order = [
        *(obj_spec.row_dimensions or []),
        *(
            obj_spec.pivot.column_dimension_order
            if obj_spec.pivot is not None and obj_spec.pivot.column_dimension_order is not None
            else obj_spec.column_dimensions or []
        ),
    ]
    dimension_indexes = {
        dimension: index for index, dimension in enumerate(obj_spec.resolved_dimensions())
    }
    sort_order = [dimension_indexes[dimension] for dimension in dimension_order]
    if len(meas_objs) > 1:
        sort_order.append(-1)
    elif obj_spec.pivot is not None and obj_spec.pivot.sort_by_first_measure is not None:
        # Qlik requires the measure pseudo-dimension in the top section when sorting
        # a pivot by the first measure, including one-measure pivots.
        sort_order.append(-1)
    else:
        # Qlik lists only dimension positions in a pivot's qInterColumnSortOrder: a
        # single measure adds none, and a measure sort adds the -1 pseudo-dimension
        # handled above. Emitting the measure column here made every pivot differ
        # from the Engine's own object.
        pass
    if obj_spec.pivot_sort_criterion:
        # Declared, not derived: Qlik copies a criterion from the master item it
        # references, so the same master yields different criteria in another pivot.
        indexes = {key: index for index, key in enumerate(obj_spec.resolved_dimensions())}
        for key, criterion in obj_spec.pivot_sort_criterion.items():
            dim_objs[indexes[key]]["qDef"]["qSortCriterias"] = [_declared_criterion(criterion)]
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "pivot-table"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "disableNavMenu": False,
        "showDetails": _show_details(obj_spec),
        "visualization": "pivot-table",
        "qHyperCubeDef": {
            "qDimensions": dim_objs,
            "qMeasures": meas_objs,
            "qMode": "P",
            "qNoOfLeftDims": len(obj_spec.row_dimensions or []),
            "qInterColumnSortOrder": sort_order,
            **(
                {"qSortbyYValue": 1 if obj_spec.pivot.sort_by_first_measure == "asc" else -1}
                if obj_spec.pivot is not None and obj_spec.pivot.sort_by_first_measure is not None
                else {}
            ),
            **({"qSuppressMissing": True} if obj_spec.suppress_missing else {}),
            **({"qSuppressZero": True} if obj_spec.suppress_zero_values else {}),
            # Qlik requests a square 50x50 pivot page regardless of column count.
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 50, "qWidth": 50}],
        },
    }
    if obj_spec.pivot is not None:
        options = obj_spec.pivot
        # The Engine omits false boolean defaults from GetProperties.
        cube = child_props["qHyperCubeDef"]
        if options.always_expanded:
            cube["qAlwaysFullyExpanded"] = True
        if options.indent_rows:
            cube["qIndentMode"] = True
        cube["qShowTotalsAbove"] = options.totals_position == "before"
        if options.suppress_measure_totals:
            cube["qSuppressMeasureTotals"] = True
        for key, dimension in zip(obj_spec.resolved_dimensions(), cube["qDimensions"], strict=True):
            dimension["qOtherTotalSpec"] = {
                "qTotalMode": "TOTAL_EXPR" if key in options.total_dimensions else "TOTAL_OFF"
            }
            if key in options.total_labels:
                dimension["qTotalLabel"] = {"qv": options.total_labels[key]}
        if options.style is not None:
            child_props["components"] = [_pivot_style_component(options.style)]
    return child_props


def _pivot_style_component(style: Any) -> dict[str, Any]:
    """Translate declared pivot typography, hover colors and scrollbar size."""
    component: dict[str, Any] = {"key": "theme"}
    content: dict[str, Any] = {}
    header: dict[str, Any] = {}
    if style.content_font_size is not None:
        content["fontSize"] = style.content_font_size
    if style.content_font_color is not None:
        content["fontColor"] = {"index": -1, "color": style.content_font_color}
    hover: dict[str, Any] = {}
    if style.content_hover_background_color is not None:
        hover["backgroundColor"] = style.content_hover_background_color
    if style.content_hover_font_color is not None:
        hover["color"] = style.content_hover_font_color
    if hover:
        content["hover"] = hover
    if style.header_font_size is not None:
        header["fontSize"] = style.header_font_size
    if style.header_font_color is not None:
        header["fontColor"] = {"index": -1, "color": style.header_font_color}
    if content:
        component["content"] = content
    if header:
        component["header"] = header
    if style.scrollbar_size is not None:
        component["scrollbar"] = {"size": style.scrollbar_size}
    return component


def _apply_native_straight_table(child_props: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Convert the common table payload to the versioned native property contract."""
    component: dict[str, Any] = {"key": "theme"}
    if (style := obj_spec.straight_table_style) is not None:
        for region, fields in (
            ("header", {"fontSize": style.header_font_size, "fontColor": style.header_font_color}),
            (
                "content",
                {
                    "fontSize": style.content_font_size,
                    "fontColor": style.content_font_color,
                    "hoverEffect": style.content_hover_effect,
                    "hoverColor": style.content_hover_color,
                    "hoverFontColor": style.content_hover_font_color,
                    "padding": style.content_padding,
                },
            ),
        ):
            configured = {
                key: {"index": -1, "color": value} if key.lower().endswith("color") else value
                for key, value in fields.items()
                if value is not None
            }
            if configured:
                component[region] = configured
    child_props.update(version="6.71.0", components=[component])
    if obj_spec.chart_exploration is not None:
        child_props["enableChartExploration"] = obj_spec.chart_exploration
    cube = child_props["qHyperCubeDef"]
    for name in ("columnOrder", "columnWidths", "qLayoutExclude"):
        cube.pop(name)
    for name in (
        "script",
        "filter",
        "search",
        "disableNavMenu",
        "showDetails",
        "showDetailsExpression",
        "scrolling",
        "multiline",
    ):
        # A native table does not carry every legacy key; drop what is present.
        child_props.pop(name, None)


def _compile_table_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a table object into its Engine child properties."""
    sort_priority = obj_spec.resolved_sort_keys()
    # A declared sort direction per column, matching how the native client reads
    # the table: the priority order decides which column sorts first, while each
    # column keeps its own direction for the user's own header clicks.
    sort_directions = {
        column: -1 if _is_descending(direction) else 1 for column, direction in sort_priority
    }
    sort_modes = obj_spec.resolved_sort_modes()
    dim_objs = []
    for idx, d_key in enumerate(obj_spec.resolved_dimensions()):
        d_spec = ctx.spec_copy.dimensions[d_key]
        d_cid = _cid(f"{ctx.obj_id}:dim:{idx}")
        # A declared table sort key overrides the dimension's mode and direction,
        # like the native client; otherwise retain the master dimension's sort.
        sort_mode = sort_modes.get(d_key, d_spec.sort)
        dim_criteria = _dimension_sort_criteria(d_spec, sort_mode)
        if d_key in sort_directions:
            obj_direction = sort_directions[d_key]
            for criterion in dim_criteria:
                for key in ("qSortByNumeric", "qSortByAscii", "qSortByFrequency"):
                    if criterion.get(key, 0) != 0:
                        criterion[key] = obj_direction
                if sort_mode == "expression" and obj_direction < 0:
                    criterion["qSortByAscii"] = obj_direction
                elif sort_mode == "load_order":
                    criterion["qSortByLoadOrder"] = obj_direction
        dimension_obj: dict[str, Any] = {
            "qLibraryId": ctx.dim_id_map[d_key],
            "qDef": {
                "qGrouping": d_spec.grouping,
                "qFieldDefs": d_spec.q_field_defs,
                "qFieldLabels": d_spec.q_field_labels,
                **_label_expression_property("qLabelExpression", d_spec.label_expression),
                "qSortCriterias": dim_criteria,
                "qNumberPresentations": [],
                "qActiveField": 0,
                "autoSort": _auto_sort(obj_spec, d_key),
                "cId": d_cid,
                **_others_label_property(obj_spec),
            },
        }
        if obj_spec.show_all_values:
            dimension_obj["qShowAll"] = True
        if idx == 0 and obj_spec.top_n is not None:
            dimension_obj["qOtherTotalSpec"] = {
                "qOtherMode": "OTHER_COUNTED",
                "qOtherCounted": {"qv": str(obj_spec.top_n + int(obj_spec.show_others))},
                "qSuppressOther": not obj_spec.show_others,
                "qOtherSortMode": "OTHER_SORT_DESCENDING",
            }
            if obj_spec.show_others:
                if expression := obj_spec.others_label_expression:
                    # The Engine retains qv here and evaluates it only with a leading '='.
                    expression = expression if expression.startswith("=") else f"={expression}"
                    dimension_obj["qOtherLabel"] = {"qv": expression}
                    if obj_spec.type == "table":
                        # The legacy table renders the client label, not the Engine cell text.
                        dimension_obj["qDef"]["othersLabel"] = {
                            "qStringExpression": {"qExpr": expression}
                        }
                elif obj_spec.others_label is not None:
                    dimension_obj["qOtherLabel"] = {"qv": obj_spec.others_label}
        dim_objs.append(dimension_obj)

    _sort_dimension_by_measure(dim_objs[0], obj_spec, ctx.measure_expression_map)

    meas_objs = []
    for idx, m_key in enumerate(obj_spec.resolved_measures()):
        m_spec = ctx.spec_copy.measures[m_key]
        m_cid = _cid(f"{ctx.obj_id}:meas:{idx}")
        sort_direction = sort_directions.get(m_key, -1)
        meas_objs.append(
            {
                "qLibraryId": ctx.meas_id_map[m_key],
                "qDef": {
                    **_measure_label(m_spec),
                    **_label_expression_property("qLabelExpression", m_spec.label_expression),
                    "qDef": ctx.measure_expression_map[m_key],
                    "qGrouping": "N",
                    "autoSort": True,
                    "cId": m_cid,
                    "numFormatFromTemplate": True,
                },
                "qSortBy": {
                    "qSortByNumeric": sort_direction,
                    "qSortByLoadOrder": 1,
                    "qExpression": {},
                },
            }
        )

    col_count = len(dim_objs) + len(meas_objs)
    sort_order = list(range(col_count))
    if sort_priority:
        dim_keys = obj_spec.resolved_dimensions()
        measure_keys = obj_spec.resolved_measures()
        priority_columns: list[int] = []
        for column, _ in sort_priority:
            if column in dim_keys:
                priority_columns.append(dim_keys.index(column))
            else:
                priority_columns.append(len(dim_keys) + measure_keys.index(column))
        sort_order = [
            *priority_columns,
            *(column for column in sort_order if column not in priority_columns),
        ]
    display_order = list(range(col_count))
    if obj_spec.column_order is not None:
        dim_keys = obj_spec.resolved_dimensions()
        measure_keys = obj_spec.resolved_measures()
        leading: list[int] = []
        for column in obj_spec.column_order:
            if column in dim_keys:
                leading.append(dim_keys.index(column))
            else:
                leading.append(len(dim_keys) + measure_keys.index(column))
        display_order = [*leading, *(column for column in display_order if column not in leading)]
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": ctx.vis_type},
        "qMetaDef": {},
        "search": {"sorting": "auto"},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "disableNavMenu": False,
        "showDetails": _show_details(obj_spec),
        "visualization": ctx.vis_type,
        **(
            {"usePagination": obj_spec.table_pagination}
            if obj_spec.table_pagination is not None
            else {}
        ),
        "totals": {
            "show": obj_spec.table_totals_position is None and obj_spec.show_totals is not False,
            "position": (
                "noTotals"
                if obj_spec.table_totals_position in (None, "none")
                else obj_spec.table_totals_position
            ),
            # Qlik keeps the client's locale label when an author sets none, so a
            # default here made an adopted table differ on a cosmetic key.
            **(
                {"label": obj_spec.table_totals_label_expression}
                if obj_spec.table_totals_label_expression
                else {"label": obj_spec.table_totals_label}
                if obj_spec.table_totals_label
                else {}
            ),
        },
        "scrolling": {
            "horizontal": (
                True
                if obj_spec.table_horizontal_scroll is None
                else obj_spec.table_horizontal_scroll
            ),
            "keepFirstColumnInView": (
                False
                if obj_spec.table_lock_first_column is None
                else obj_spec.table_lock_first_column
            ),
            "keepFirstColumnInViewTouch": (
                False
                if obj_spec.table_lock_first_column_touch is None
                else obj_spec.table_lock_first_column_touch
            ),
        },
        "multiline": {
            "wrapTextInHeaders": (
                True if obj_spec.table_wrap_headers is None else obj_spec.table_wrap_headers
            ),
            "wrapTextInCells": (
                True if obj_spec.table_wrap_cells is None else obj_spec.table_wrap_cells
            ),
        },
        "qHyperCubeDef": {
            "qDimensions": dim_objs,
            "qMeasures": meas_objs,
            **({"qSuppressZero": True} if obj_spec.suppress_zero_values else {}),
            "qInterColumnSortOrder": sort_order,
            "qColumnOrder": display_order,
            **({} if obj_spec.suppress_missing is False else {"qSuppressMissing": True}),
            "columnOrder": display_order,
            "columnWidths": [-1] * col_count,
            "qLayoutExclude": {
                "qHyperCubeDef": {
                    "qDimensions": [],
                    "qMeasures": [],
                    "qInterColumnSortOrder": [],
                    "qInitialDataFetch": [],
                    "qReductionMode": "N",
                    "qMode": "S",
                    "qPseudoDimPos": -1,
                    "qNoOfLeftDims": -1,
                    "qMaxStackedCells": 5000,
                    "qCalcCond": {},
                    "qTitle": {},
                    "qCalcCondition": {"qCond": {}, "qMsg": {}},
                    "qColumnOrder": [],
                    "qExpansionState": [],
                    "qDynamicScript": [],
                }
            },
            # Qlik's own tables carry no fetch window; the client asks for rows.
            "qInitialDataFetch": [],
        },
    }
    if obj_spec.type == "straight_table":
        _apply_native_straight_table(child_props, obj_spec)
    return child_props


def _compile_scatter_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a scatter object into its Engine child properties."""
    dim_objs = []
    for idx, d_key in enumerate(obj_spec.resolved_dimensions()):
        d_spec = ctx.spec_copy.dimensions[d_key]
        d_cid = _cid(f"{ctx.obj_id}:dim:{idx}")
        dim_objs.append(
            {
                "qLibraryId": ctx.dim_id_map[d_key],
                "qDef": {
                    "qGrouping": d_spec.grouping,
                    "qFieldDefs": d_spec.q_field_defs,
                    "qFieldLabels": d_spec.q_field_labels,
                    "qSortCriterias": _dimension_sort_criteria(d_spec),
                    "qNumberPresentations": [],
                    "qActiveField": 0,
                    "autoSort": True,
                    "cId": d_cid,
                    **_others_label_property(obj_spec),
                },
            }
        )

    meas_objs = []
    for idx, m_key in enumerate(obj_spec.resolved_measures()):
        m_spec = ctx.spec_copy.measures[m_key]
        m_cid = _cid(f"{ctx.obj_id}:meas:{idx}")
        meas_objs.append(
            {
                "qLibraryId": ctx.meas_id_map[m_key],
                "qDef": {
                    **_measure_label(m_spec),
                    "qDef": ctx.measure_expression_map[m_key],
                    "qGrouping": "N",
                    "autoSort": True,
                    "cId": m_cid,
                    "numFormatFromTemplate": True,
                },
                "qSortBy": {
                    "qSortByNumeric": -1,
                    "qSortByLoadOrder": 1,
                    "qExpression": {},
                },
            }
        )

    col_count = len(dim_objs) + len(meas_objs)
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "scatterplot"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": obj_spec.footnote or "",
        "visualization": "scatterplot",
        "version": "1.38.8",
        "color": _chart_color(),
        "dataPoint": {
            "show": True,
            **(
                {"bubbleSizes": obj_spec.scatter_bubble_size}
                if obj_spec.scatter_bubble_size is not None
                else {}
            ),
            **(
                {"rangeBubbleSizes": list(obj_spec.scatter_bubble_range)}
                if obj_spec.scatter_bubble_range is not None
                else {}
            ),
        },
        **(
            {"labels": {"mode": {"all": 0, "auto": 1, "none": 2}[obj_spec.scatter_labels]}}
            if obj_spec.scatter_labels is not None
            else {}
        ),
        "legend": {"show": True, "dock": "auto", "showTitle": True},
        "dimensionAxis": {
            "continuousAuto": True,
            "show": "all",
            "label": obj_spec.x_axis_label if obj_spec.x_axis_label is not None else "auto",
            "dock": "near",
        },
        "measureAxis": {
            "show": "all",
            "dock": "near",
            "spacing": 1,
            "autoMinMax": True,
            "label": obj_spec.y_axis_label if obj_spec.y_axis_label is not None else "auto",
        },
        "qHyperCubeDef": {
            "qDimensions": dim_objs,
            "qMeasures": meas_objs,
            "qInterColumnSortOrder": list(range(col_count)),
            **({"qSuppressMissing": True} if obj_spec.suppress_missing else {}),
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": col_count}],
        },
    }
    _apply_measure_axis_range(child_props["measureAxis"], obj_spec)
    x_axis: dict[str, Any] = {}
    _apply_axis_range(x_axis, obj_spec.x_axis_min, obj_spec.x_axis_max)
    if obj_spec.scatter_x_axis_display is not None:
        x_axis["show"] = obj_spec.scatter_x_axis_display
    if x_axis:
        child_props["xAxis"] = x_axis
    if obj_spec.scatter_y_axis_display is not None:
        y_axis: dict[str, Any] = {"show": obj_spec.scatter_y_axis_display}
        _apply_measure_axis_range(y_axis, obj_spec)
        child_props["yAxis"] = y_axis
    return child_props


_FREQUENCY_MODES = {"none": "N", "count": "V", "percent": "P"}


def _declared_criterion(criterion: Any) -> dict[str, Any]:
    """Build one verbatim sort criterion from a declared expression or mode."""
    direction = -1 if criterion.direction == "desc" else 1
    if criterion.expression is not None:
        return {
            "qExpression": {"qv": criterion.expression},
            "qSortByExpression": direction,
            "qSortByLoadOrder": 1,
        }
    mode = criterion.mode
    if mode == "load_order":
        return {"qExpression": {}, "qSortByLoadOrder": direction}
    keys = {
        "auto": ("qSortByNumeric", "qSortByAscii"),
        "numeric": ("qSortByNumeric",),
        "ascii": ("qSortByAscii",),
        "frequency": ("qSortByFrequency",),
    }[mode]
    criterion_properties: dict[str, Any] = {"qExpression": {}}
    for name in keys:
        criterion_properties[name] = direction
    criterion_properties["qSortByLoadOrder"] = 1
    return criterion_properties


def _default_mini_chart_definition(*, table: bool) -> dict[str, Any]:
    """Return Qlik's saved default mini-chart definition for a cube measure."""
    other_total: dict[str, Any] = {
        "qApplyEvenWhenPossiblyWrongResult": True,
        "qForceBadValueKeeping": True,
        "qOtherCounted": {},
        "qOtherLimit": {},
        "qOtherLimitMode": "OTHER_GT_LIMIT",
        "qOtherMode": "OTHER_OFF",
        "qOtherSortMode": "OTHER_SORT_DESCENDING",
        "qReferencedExpression": {},
        "qTotalMode": "TOTAL_OFF",
    }
    if table:
        other_total["qSuppressOther"] = True
    result: dict[str, Any] = {
        "qAttributeExpressions": [],
        "qMaxNumberPoints": -1,
        "qOtherTotalSpec": other_total,
        "qSortBy": {"qExpression": {}},
    }
    if table:
        result["qNullSuppression"] = True
    return result


def _apply_cube_member_defaults(child_props: dict[str, Any], object_type: str) -> None:
    """Emit Qlik's saved defaults on every cube dimension and measure entry."""
    cube = child_props.get("qHyperCubeDef")
    if not isinstance(cube, dict):
        return
    for group in ("qDimensions", "qMeasures"):
        entries = cube.get(group)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry.setdefault("qAttributeDimensions", [])
            entry.setdefault("qAttributeExpressions", [])
            entry.setdefault("qCalcCond", {})
            entry.setdefault("qCalcCondition", {"qCond": {}, "qMsg": {}})
            if group != "qMeasures":
                continue
            entry.setdefault(
                "qMiniChartDef",
                _default_mini_chart_definition(table=object_type in TABLE_OBJECT_TYPES),
            )
            entry.setdefault("qTrendLines", [])
            definition = entry.get("qDef")
            if isinstance(definition, dict):
                definition.setdefault("qAccumulate", 0)
                definition.setdefault("qActiveExpression", 0)
                definition.setdefault("qExpressions", [])
                definition.setdefault("qTags", [])
                if object_type == "kpi":
                    definition.setdefault("measureAxis", {"min": 0, "max": 100})
                    definition.setdefault(
                        "conditionalColoring",
                        {
                            "paletteSingleColor": {"index": 6},
                            "segments": {"limits": [], "paletteColors": [{"index": 6}]},
                            "singleColor": 3,
                            "useConditionalColoring": False,
                        },
                    )


def _measure_entry_label(spec: Any) -> dict[str, Any]:
    """A referenced measure's label lives in its master, so the entry omits it."""
    if getattr(spec, "library_id", None) is not None:
        return {}
    return _measure_label(spec)


def _measure_entry_format(spec: Any, num_format: dict[str, Any]) -> dict[str, Any]:
    """A referenced measure's format lives in its master, so the entry omits it.

    An inline measure carries the format the way Qlik's own objects do: ``qNumFormat``
    and ``isCustomFormatted`` at the definition's top level, not inside ``quarantine``.
    """
    if getattr(spec, "library_id", None) is not None:
        # Qlik copies the master's format onto a referencing entry, and the declaration
        # states it verbatim, so the entry carries only that.
        if getattr(spec, "number_format", None) is not None:
            return {"qNumFormat": num_format}
        return {}
    return {"qNumFormat": num_format, "isCustomFormatted": False}


def _measure_label(spec: Any) -> dict[str, Any]:
    """Emit a measure label only when one is declared.

    Qlik omits ``qLabel`` on a measure whose author set none; emitting an empty one
    made an adopted object differ.
    """
    return {"qLabel": spec.label} if spec.label else {}


def _others_label_property(obj_spec: ObjectSpec) -> dict[str, Any]:
    """Emit the 'others' label only when the specification declares one.

    Qlik writes this key where an author set it and omits it otherwise, so a default
    here made every adopted dimension differ on a cosmetic key.
    """
    label = obj_spec.others_label
    return {"othersLabel": label} if label is not None else {}


def _auto_sort(obj_spec: ObjectSpec, dimension_key: str) -> bool:
    """Resolve the cube entry's autoSort flag; Qlik's default is true."""
    return (obj_spec.dimension_auto_sort or {}).get(dimension_key, True)


def _show_details(obj_spec: ObjectSpec) -> bool:
    """Resolve the show-details affordance; qlix's default is true."""
    return True if obj_spec.show_details is None else obj_spec.show_details


def _listbox_option_properties(
    overrides: ListboxOptionsSpec | None,
    search_enabled: bool | None,
    wildcard_search: bool | None,
) -> dict[str, Any]:
    """Translate one listbox's display overrides into Engine properties.

    The object-level ``search_enabled``/``wildcard_search`` act as defaults that a
    per-dimension override replaces; every other setting exists only per dimension.
    """
    search = search_enabled
    wildcard = wildcard_search
    if overrides is not None:
        if overrides.search_enabled is not None:
            search = overrides.search_enabled
        if overrides.wildcard_search is not None:
            wildcard = overrides.wildcard_search
    properties: dict[str, Any] = {}
    if search is not None:
        properties["searchEnabled"] = search
    if wildcard is not None:
        properties["wildCardSearch"] = wildcard
    if overrides is None:
        return properties
    for field_name, engine_name in (
        ("checkboxes", "checkboxes"),
        ("auto_confirm", "autoConfirm"),
        ("histogram", "histogram"),
    ):
        value = getattr(overrides, field_name)
        if value is not None:
            properties[engine_name] = value
    if overrides.title_expression is not None:
        # The child keeps its declared label only when a title overrides it.
        properties["title"] = {"qStringExpression": {"qExpr": overrides.title_expression}}
    elif overrides.title is not None:
        properties["title"] = overrides.title
    if overrides.histogram is True and overrides.frequency == "count":
        # Qlik fetches the histogram buckets itself in count mode; percent mode
        # needs the full distribution and must not be capped.
        properties["frequencyMax"] = "fetch"
    layout: dict[str, Any] = {}
    if overrides.layout is not None:
        layout["dataLayout"] = {"single_column": "singleColumn", "grid": "grid"}[overrides.layout]
    if overrides.layout_order is not None:
        layout["layoutOrder"] = overrides.layout_order
    if overrides.dense is not None:
        layout["dense"] = overrides.dense
    if overrides.grid_limit is not None:
        prefix = "Column" if overrides.layout_order == "row" else "Row"
        limit: dict[str, Any] = {"auto": overrides.grid_limit == "auto"}
        if overrides.grid_limit != "auto":
            limit[f"max{prefix}s"] = overrides.grid_limit
        layout[f"maxVisible{prefix}s"] = limit
    if layout:
        properties["layoutOptions"] = layout
    return properties


def _listbox_frequency_properties(overrides: ListboxOptionsSpec | None) -> dict[str, Any]:
    """Frequency display belongs to the list-object definition, not the object."""
    if overrides is None or overrides.frequency is None:
        return {}
    return {
        "frequencyEnabled": overrides.frequency != "none",
        "qFrequencyMode": _FREQUENCY_MODES[overrides.frequency],
    }


def _compile_filter_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a filter object into its Engine child properties."""
    child_props: dict[str, Any] = {
        "qInfo": {"qId": ctx.obj_id, "qType": "filterpane"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "filterpane",
        # Qlik keeps this only when the app has one; a default here made every
        # filter that lacks it unreproducible.
        **({"version": obj_spec.renderer_version} if obj_spec.renderer_version else {}),
        # Qlik's own filter pane keeps this empty; the title is already on the object.
        "qChildListDef": {"qData": {}},
    }
    nested_children = []
    for d_key in obj_spec.resolved_dimensions():
        d_spec = ctx.spec_copy.dimensions[d_key]
        child_id = (obj_spec.listbox_ids or {}).get(d_key) or f"{ctx.obj_id}__field__{d_key}"
        d_cid = _cid(f"{child_id}:dim:0")
        options = (obj_spec.listbox_options or {}).get(d_key)
        # A filter child can carry a sort criterion distinct from its master dimension.
        listbox_criteria = (
            [_declared_criterion(options.sort_criterion)]
            if options is not None and options.sort_criterion is not None
            else _dimension_sort_criteria(d_spec)
        )
        listbox_criteria[0]["qSortByState"] = 1
        listbox_props = {
            "qInfo": {"qId": child_id, "qType": "listbox"},
            "qMetaDef": {},
            "disableNavMenu": False,
            "showTitles": True,
            "showDetails": (
                options.show_details
                if options is not None and options.show_details is not None
                else False
            ),
            **(
                {"showDetailsExpression": options.show_details_expression}
                if options is not None and options.show_details_expression is not None
                else {}
            ),
            "subtitle": "",
            "footnote": "",
            "visualization": "listbox",
            # A declared title replaces the dimension label.
            **(
                {}
                if options is not None
                and (options.title is not None or options.title_expression is not None)
                else {"title": d_spec.label}
            ),
            **_listbox_option_properties(
                options, obj_spec.search_enabled, obj_spec.wildcard_search
            ),
            "qListObjectDef": {
                "qLibraryId": ctx.dim_id_map[d_key],
                "qShowAlternatives": True,
                "qExpressions": [],
                "qFrequencyMode": "N",
                "qOtherTotalSpec": {},
                **_listbox_frequency_properties(options),
                "qDef": {
                    "qGrouping": d_spec.grouping,
                    # A library-backed child has its own override state. Without one,
                    # do not invent labels from the referenced master.
                    "qFieldDefs": (d_spec.q_field_defs if d_spec.library_id is None else []),
                    **(
                        {}
                        if options is not None and options.omit_field_labels
                        else (
                            {"qFieldLabels": options.field_labels}
                            if options is not None and options.field_labels is not None
                            else (
                                {"qFieldLabels": d_spec.q_field_labels}
                                if d_spec.library_id is None
                                else {"qFieldLabels": []}
                            )
                        )
                    ),
                    **_label_expression_property(
                        "qLabelExpression",
                        options.label_expression
                        if options is not None and options.label_expression is not None
                        else (d_spec.label_expression if d_spec.library_id is None else None),
                    ),
                    "qSortCriterias": listbox_criteria,
                    "qNumberPresentations": [],
                    "qActiveField": 0,
                    "autoSort": _auto_sort(obj_spec, d_key),
                    "cId": d_cid,
                },
                # Qlik's own filter children carry no fetch window: the client asks.
                "qInitialDataFetch": [],
            },
        }
        nested_children.append({"id": child_id, "properties": listbox_props})

    ctx.sheet_children.append(
        {
            "id": ctx.obj_id,
            "properties": child_props,
            "children": nested_children,
        }
    )
    return child_props


def _compile_listbox_object(ctx: _ObjectContext, obj_spec: ObjectSpec) -> dict[str, Any]:
    """Compile a standalone listbox bound to one of the sheet's dimensions.

    A live listbox is a root sheet object, not a filter-pane child: it carries its
    own ``qListObjectDef``, cell, and position. The field definition mirrors the
    filter pane's child listbox so a generated object and an authored one differ
    only in what the specification actually controls.
    """
    d_key = obj_spec.resolved_dimensions()[0]
    d_spec = ctx.spec_copy.dimensions[d_key]
    child_id = ctx.obj_id
    listbox_criteria = _dimension_sort_criteria(d_spec)
    # Selected values sort first, then the dimension's declared sort mode.
    listbox_criteria[0]["qSortByState"] = 1
    overrides = (obj_spec.listbox_options or {}).get(d_key)
    return {
        "qInfo": {"qId": child_id, "qType": "listbox"},
        "qMetaDef": {},
        "showTitles": ctx.show_titles,
        "title": ctx.title,
        "subtitle": ctx.subtitle,
        "footnote": ctx.footnote,
        "visualization": "listbox",
        **_listbox_option_properties(overrides, obj_spec.search_enabled, obj_spec.wildcard_search),
        "qListObjectDef": {
            "qLibraryId": ctx.dim_id_map[d_key],
            "qShowAlternatives": True,
            **_listbox_frequency_properties(overrides),
            "qDef": {
                "qGrouping": d_spec.grouping,
                "qFieldDefs": d_spec.q_field_defs,
                "qFieldLabels": d_spec.q_field_labels,
                **_label_expression_property("qLabelExpression", d_spec.label_expression),
                "qSortCriterias": listbox_criteria,
                "autoSort": _auto_sort(obj_spec, d_key),
                "cId": _cid(f"{child_id}:dim:0"),
            },
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 100, "qWidth": 1}],
        },
    }


def _apply_measure_formats(
    child_props: dict[str, Any], obj_spec: ObjectSpec, spec: FrontendSpec
) -> None:
    """Write declared verbatim number formats onto the object's measure entries.

    Index-aligned with ``resolved_measures()``, so it works for every object type
    without threading the format through each compiler.
    """
    entries = (child_props.get("qHyperCubeDef") or {}).get("qMeasures")
    if not isinstance(entries, list):
        return
    for index, meas_key in enumerate(obj_spec.resolved_measures()):
        declared = spec.measures[meas_key].number_format
        if declared is None or index >= len(entries):
            continue
        entries[index]["qDef"]["qNumFormat"] = declared.emit()


def _apply_table_columns(child_props: dict[str, Any], obj_spec: ObjectSpec) -> None:
    """Apply declared column styling without touching columns the spec omits.

    Legacy ``width`` rewrites the table's pixel ``columnWidths`` array. Native
    ``column_width`` writes ``qDef.columnWidth`` and leaves that array alone.
    A pivot column with no background keeps the object's cell-background pair.
    A table measure total mode writes ``qDef.qBrutalSum``.
    A table measure mini-chart writes ``qDef.representation`` and ``qMiniChartDef``.
    A table dimension link writes a URL representation and its attribute expressions.
    """
    if obj_spec.columns is None or obj_spec.type not in (*TABLE_OBJECT_TYPES, "pivot"):
        return
    cube = child_props["qHyperCubeDef"]
    keys = [*obj_spec.resolved_dimensions(), *obj_spec.resolved_measures()]
    cube_columns = [*cube["qDimensions"], *cube["qMeasures"]]
    for key, column in zip(keys, cube_columns, strict=True):
        column_style = obj_spec.columns.get(key)
        if column_style is None:
            continue
        if column_style.show_condition is not None:
            column["qCalcCond"] = {"qv": column_style.show_condition}
        if column_style.total is not None:
            # NxInlineMeasureDef.qBrutalSum: true adds the displayed rows instead of
            # evaluating the expression in total context. Straight tables only.
            column["qDef"]["qBrutalSum"] = column_style.total == "sum_of_rows"
        if column_style.mini_chart is not None:
            mini_chart = column_style.mini_chart
            mini_chart_properties: dict[str, Any] = {"type": mini_chart.type}
            if mini_chart.show_dots is not None:
                mini_chart_properties["showDots"] = mini_chart.show_dots
            y_axis: dict[str, str] = {}
            if mini_chart.y_axis_scale is not None:
                y_axis["scale"] = mini_chart.y_axis_scale
            if mini_chart.y_axis_position is not None:
                y_axis["position"] = mini_chart.y_axis_position
            if y_axis:
                mini_chart_properties["yAxis"] = y_axis
            column["qDef"]["representation"] = {
                "type": "miniChart",
                "miniChart": mini_chart_properties,
            }
            column["qMiniChartDef"] = {"qDef": mini_chart.dimension_field}
        if column_style.link is not None:
            link = column_style.link
            representation: dict[str, Any] = {
                "type": "url",
                "linkUrl": {"qStringExpression": {"qExpr": link.url_expression}},
                "urlPosition": "attribute",
            }
            link_attributes: list[dict[str, Any]] = [
                {
                    "qExpression": link.url_expression,
                    "id": "url",
                    "qAttribute": True,
                }
            ]
            if link.label is not None:
                representation["urlLabel"] = link.label
            elif link.label_expression is not None:
                representation["urlLabel"] = {"qStringExpression": {"qExpr": link.label_expression}}
                link_attributes.append(
                    {
                        "qExpression": link.label_expression,
                        "id": "urlLabel",
                        "qAttribute": True,
                    }
                )
            column["qDef"]["representation"] = representation
            column["qAttributeExpressions"] = link_attributes
        if column_style.align is not None:
            column["qDef"]["textAlign"] = {"auto": False, "align": column_style.align}
        if column_style.column_width is not None:
            native_width = column_style.column_width.model_dump(exclude_none=True)
            if native_width["type"] == "fit_to_content":
                native_width["type"] = "fitToContent"
            column["qDef"]["columnWidth"] = native_width
        if column_style.format is not None:
            number_format = _format_for(column_style.format)
        elif column_style.number_format is not None:
            number_format = _num_format_for(column_style.number_format)
        else:
            number_format = None
        if number_format is not None:
            column["qDef"].update(
                {
                    "qNumFormat": number_format,
                    "numFormatFromTemplate": False,
                    "isCustomFormatted": True,
                    "quarantine": {
                        "qNumFormat": number_format,
                        "isCustomFormatted": True,
                    },
                }
            )
        background = column_style.background_expression
        if obj_spec.type == "pivot" and background is None:
            background = obj_spec.cell_background_expression
        text_expression = column_style.text_expression
        text_style = column_style.text_style_expression
        if background is not None or text_expression is not None or text_style is not None:
            if obj_spec.type == "pivot":
                column["qAttributeExpressions"] = [
                    {"qExpression": background} if background is not None else {},
                    {"qExpression": text_expression} if text_expression is not None else {},
                ]
            else:
                attributes = [
                    {"qExpression": expression, "id": identifier}
                    for expression, identifier in (
                        (background, "cellBackgroundColor"),
                        (text_expression, "cellForegroundColor"),
                        (text_style, "textStyleExpression"),
                    )
                    if expression is not None
                ]
                column["qAttributeExpressions"] = [
                    *column.get("qAttributeExpressions", []),
                    *attributes,
                ]
    if any(style.width is not None for style in obj_spec.columns.values()):
        cube["columnWidths"] = [
            obj_spec.columns[key].width
            if key in obj_spec.columns and obj_spec.columns[key].width is not None
            else -1
            for key in keys
        ]


def _mirror_meta(spec: Any, master_id: str) -> dict[str, Any]:
    """Build qMetaDef extras without inventing values for a referenced item.

    An owning master defaults its description to its own ID and its tags to an empty
    list, which is what qlix writes when it creates one. A *referenced* foreign master
    has an author-written description or none, so a mirror may only claim what the
    specification actually declares; otherwise every reference would conflict.
    """
    referenced = getattr(spec, "library_id", None) is not None
    if referenced:
        meta: dict[str, Any] = {}
        if spec.description is not None:
            meta["description"] = spec.description
        if spec.tags is not None:
            meta["tags"] = spec.tags
        return meta
    return {
        "description": spec.description if spec.description is not None else master_id,
        "tags": spec.tags or [],
    }


def _compiled_dimension(dim_id: str, dim_spec: Any) -> dict[str, Any]:
    """Build one master-dimension payload; the same shape is used for mirror checks."""
    return {
        "qInfo": {"qId": dim_id, "qType": "dimension"},
        "qDim": {
            "qGrouping": dim_spec.grouping,
            "qFieldDefs": dim_spec.q_field_defs,
            "qFieldLabels": dim_spec.q_field_labels,
            **_master_base_color(dim_spec.color),
            **_label_expression_property("qLabelExpression", dim_spec.label_expression),
        },
        "qMetaDef": {
            "title": dim_spec.label,
            **_mirror_meta(dim_spec, dim_id),
        },
    }


def _compiled_measure(
    meas_id: str, meas_spec: Any, expression: str, num_format: dict[str, Any]
) -> dict[str, Any]:
    """Build one master-measure payload; the same shape is used for mirror checks."""
    return {
        "qInfo": {"qId": meas_id, "qType": "measure"},
        "qMeasure": {
            **_measure_label(meas_spec),
            **_label_expression_property("qLabelExpression", meas_spec.label_expression),
            "qDef": expression,
            **_master_base_color(meas_spec.color),
            "qGrouping": "N",
            "qExpressions": [],
            "qActiveExpression": 0,
            "qNumFormat": (
                meas_spec.number_format.emit()
                if meas_spec.number_format is not None
                else num_format
            ),
        },
        "qMetaDef": {
            "title": meas_spec.label,
            **_mirror_meta(meas_spec, meas_id),
        },
    }


def reference_mirrors(spec: FrontendSpec) -> dict[str, dict[str, dict[str, Any]]]:
    """Compile the declared mirrors of referenced library items, keyed by kind and ID.

    The mirror is what the spec claims the existing item computes. Planning compares
    it against the live library item; nothing here is ever emitted or written.
    """
    validated = parse_spec(spec.model_dump())
    expression_map = {
        key: _measure_expression(m, validated) for key, m in validated.measures.items()
    }
    mirrors: dict[str, dict[str, dict[str, Any]]] = {"dimension": {}, "measure": {}}
    for dim_spec in sorted(validated.dimensions.values(), key=lambda item: item.label):
        if dim_spec.library_id is None:
            continue
        # Skip declared dimensions the compiler would not create for another reason.
        mirrors["dimension"][dim_spec.library_id] = _compiled_dimension(
            dim_spec.library_id, dim_spec
        )
    for key, meas_spec in sorted(validated.measures.items()):
        if meas_spec.library_id is None:
            continue
        mirrors["measure"][meas_spec.library_id] = _compiled_measure(
            meas_spec.library_id,
            meas_spec,
            expression_map[key],
            (
                meas_spec.number_format.emit()
                if meas_spec.number_format is not None
                else _format_for(meas_spec.format)
            ),
        )
    return mirrors


def _drop_empty_library_ids(sheets: list[dict[str, Any]]) -> None:
    """Remove ``qLibraryId`` placeholders that mark an inline definition.

    The object compilers always emit a library reference; an inline dimension or
    measure has none, so the empty placeholder is dropped rather than written.
    """
    stack: list[Any] = list(sheets)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("qLibraryId") == "":
                del node["qLibraryId"]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _blank_reference_mirrors(
    sheets: list[dict[str, Any]], dimension_ids: set[str], measure_ids: set[str]
) -> None:
    """Blank mirrored definitions on library-backed cube entries.

    Filter-pane child listboxes intentionally retain their definition: Qlik may copy
    master labels into the child, and the export does not always contain that copy.
    """
    if not dimension_ids and not measure_ids:
        return
    preserved_filter_children: set[str] = set()
    discover: list[Any] = list(sheets)
    while discover:
        node = discover.pop()
        if isinstance(node, dict):
            properties = node.get("properties") or {}
            info = properties.get("qInfo") or {}
            if info.get("qType") == "filterpane":
                for child in node.get("children", []):
                    child_info = (child.get("properties") or {}).get("qInfo") or {}
                    child_id = child_info.get("qId")
                    if child_info.get("qType") == "listbox" and isinstance(child_id, str):
                        preserved_filter_children.add(child_id)
            discover.extend(node.values())
        elif isinstance(node, list):
            discover.extend(node)

    stack: list[tuple[Any, bool]] = [(sheets, False)]
    while stack:
        node, preserve_child = stack.pop()
        if isinstance(node, dict):
            info = node.get("qInfo") or {}
            preserve_child = preserve_child or info.get("qId") in preserved_filter_children
            reference = node.get("qLibraryId")
            if (
                not preserve_child
                and isinstance(reference, str)
                and reference in dimension_ids | measure_ids
            ):
                definition = node.get("qDef")
                if isinstance(definition, dict):
                    if reference in dimension_ids:
                        definition["qFieldDefs"] = []
                        definition["qFieldLabels"] = []
                    else:
                        # The library item supplies the expression and label. Qlik also
                        # serializes a number-format copy on the referencing measure.
                        for key in ("qDef", "qLabel", "qLabelExpression"):
                            definition.pop(key, None)
                    if reference in dimension_ids:
                        definition.pop("qLabelExpression", None)
            stack.extend((value, preserve_child) for value in node.values())
        elif isinstance(node, list):
            stack.extend((value, preserve_child) for value in node)


def compile_spec(spec: FrontendSpec) -> dict[str, Any]:
    """Compile a validated FrontendSpec into a deterministic Qlik properties payload."""
    # The expression inventory shares this compiler's measure expansion.
    from .expression_structure import validate_expression_structure

    # Ensure inputs are not mutated
    spec_copy = parse_spec(spec.model_dump())
    validate_expression_structure(spec_copy)
    app = spec_copy.app
    measure_expression_map = {
        key: _measure_expression(measure, spec_copy) for key, measure in spec_copy.measures.items()
    }

    # 1. Compile master dimensions (sorted deterministically by logical key)
    compiled_dimensions: list[dict[str, Any]] = []
    dim_id_map: dict[str, str] = {}
    # Referenced library items are never emitted: only owning specs create masters.
    reference_dim_ids: set[str] = set()
    for dim_key in sorted(spec_copy.dimensions.keys()):
        dim_spec = spec_copy.dimensions[dim_key]
        if dim_spec.library_id is not None:
            dim_id_map[dim_key] = dim_spec.library_id
            reference_dim_ids.add(dim_spec.library_id)
            continue
        if dim_spec.inline:
            # An inline definition lives in the object, not in the app library.
            dim_id_map[dim_key] = ""
            continue
        dim_id = f"{app}__dim__{dim_key}"
        dim_id_map[dim_key] = dim_id
        compiled_dimensions.append(_compiled_dimension(dim_id, dim_spec))

    # 2. Compile master measures (sorted deterministically by logical key)
    compiled_measures: list[dict[str, Any]] = []
    meas_id_map: dict[str, str] = {}
    meas_format_map: dict[str, dict[str, Any]] = {}
    reference_meas_ids: set[str] = set()
    for meas_key in sorted(spec_copy.measures.keys()):
        meas_spec = spec_copy.measures[meas_key]
        num_format = _format_for(meas_spec.format)
        if meas_spec.number_format is not None:
            num_format = meas_spec.number_format.emit()
        meas_format_map[meas_key] = num_format
        if meas_spec.library_id is not None:
            meas_id_map[meas_key] = meas_spec.library_id
            reference_meas_ids.add(meas_spec.library_id)
            continue
        if meas_spec.inline:
            meas_id_map[meas_key] = ""
            continue
        meas_id = f"{app}__meas__{meas_key}"
        meas_id_map[meas_key] = meas_id
        compiled_measures.append(
            _compiled_measure(meas_id, meas_spec, measure_expression_map[meas_key], num_format)
        )

    # 3. Compile sheets and child visualizations
    compiled_sheets: list[dict[str, Any]] = []
    sheets = spec_copy.resolved_sheets()

    sheet_ids = {key: effective_sheet_id(app, key, sheet_spec) for key, sheet_spec in sheets}
    object_ids = {
        (key, obj_key): effective_object_id(app, key, sheet_spec, obj_key, obj_spec)
        for key, sheet_spec in sheets
        for obj_key, obj_spec in sheet_spec.resolved_objects()
    }

    for sheet_key, sheet_spec in sheets:
        sheet_id = sheet_ids[sheet_key]
        grid_cols, grid_rows = sheet_spec.grid[0], sheet_spec.grid[1]
        sheet_cells: list[dict[str, Any]] = []
        sheet_children: list[dict[str, Any]] = []
        container_parents = sheet_spec.container_parents()

        for obj_key, obj_spec in sheet_spec.resolved_objects():
            obj_id = object_ids[(sheet_key, obj_key)]

            # Map chart type to Qlik visualization type
            vis_type = (
                obj_spec.cell_type
                or {
                    "kpi": "kpi",
                    "gauge": "gauge",
                    "line": "linechart",
                    "bar": "barchart",
                    "pie": "piechart",
                    "histogram": "histogram",
                    "distribution": "distributionplot",
                    "boxplot": "boxplot",
                    "waterfall": "waterfallchart",
                    "mekko": "mekkochart",
                    "treemap": "treemap",
                    "bullet": "bulletchart",
                    "combo": "combochart",
                    "table": "table",
                    "straight_table": "sn-table",
                    "pivot": "pivot-table",
                    "filter": "filterpane",
                    "listbox": "listbox",
                    "scatter": "scatterplot",
                    "variable_input": "qlik-variable-input",
                    "date_picker": "qlik-date-picker",
                    "map": "map",
                    "button": "action-button",
                    "text": "text-image",
                    "container": "container",
                    "layout_container": "sn-layout-container",
                }[obj_spec.type]
            )

            # A contained chart renders inside its container, not as its own cell, so
            # only a root object needs (and may declare) a sheet position.
            if obj_key not in container_parents:
                position = obj_spec.position
                if position is None:
                    raise ValueError(
                        f"Object {obj_key!r} on sheet {sheet_key!r} has no sheet position."
                    )
                col, row, width, height = position[0], position[1], position[2], position[3]
                sheet_cells.append(
                    {
                        "name": obj_id,
                        "type": vis_type,
                        "col": col,
                        "row": row,
                        "colspan": width,
                        "rowspan": height,
                        "bounds": {
                            "x": (col / grid_cols) * 100.0,
                            "y": (row / grid_rows) * 100.0,
                            "width": (width / grid_cols) * 100.0,
                            "height": (height / grid_rows) * 100.0,
                        },
                    }
                )

            # Build child object visualization properties
            child_props: dict[str, Any]
            show_titles = bool(
                obj_spec.title
                or obj_spec.title_expression
                or obj_spec.subtitle
                or obj_spec.subtitle_expression
                or obj_spec.footnote
                or obj_spec.footnote_expression
            )
            if obj_spec.show_titles is not None:
                show_titles = obj_spec.show_titles
            title = _string_expression(obj_spec.title_expression, obj_spec.title or "")
            subtitle = _string_expression(obj_spec.subtitle_expression, obj_spec.subtitle or "")
            footnote = _string_expression(obj_spec.footnote_expression, obj_spec.footnote or "")

            ctx = _ObjectContext(
                obj_id=obj_id,
                vis_type=vis_type,
                show_titles=show_titles,
                title=title,
                subtitle=subtitle,
                footnote=footnote,
                spec_copy=spec_copy,
                dim_id_map=dim_id_map,
                meas_id_map=meas_id_map,
                app=app,
                measure_expression_map=measure_expression_map,
                meas_format_map=meas_format_map,
                sheet_children=sheet_children,
                sheet_cells=sheet_cells,
                sheet_id=sheet_id,
                sheet_spec=sheet_spec,
                sheet_ids=sheet_ids,
                object_ids=object_ids,
                sheet_key=sheet_key,
            )
            if obj_spec.type == "button":
                child_props = _compile_button_object(ctx, obj_spec)
            elif obj_spec.type == "variable_input":
                child_props = _compile_variable_input_object(ctx, obj_spec)
            elif obj_spec.type == "map":
                child_props = _compile_map_object(ctx, obj_spec)
            elif obj_spec.type == "date_picker":
                child_props = _compile_date_picker_object(ctx, obj_spec)
            elif obj_spec.type == "kpi":
                child_props = _compile_kpi_object(ctx, obj_spec)
            elif obj_spec.type == "gauge":
                child_props = _compile_gauge_object(ctx, obj_spec)
            elif obj_spec.type == "bullet":
                child_props = _compile_bullet_object(ctx, obj_spec)
            elif obj_spec.type == "waterfall":
                child_props = _compile_waterfall_object(ctx, obj_spec)
            elif obj_spec.type in ("distribution", "boxplot"):
                child_props = _compile_distribution_object(ctx, obj_spec)
            elif obj_spec.type == "histogram":
                child_props = _compile_histogram_object(ctx, obj_spec)
            elif obj_spec.type in ("line", "bar", "pie", "mekko", "treemap"):
                child_props = _compile_axis_object(ctx, obj_spec)
            elif obj_spec.type == "combo":
                child_props = _compile_combo_object(ctx, obj_spec)
            elif obj_spec.type == "pivot":
                child_props = _compile_pivot_object(ctx, obj_spec)
            elif obj_spec.type in TABLE_OBJECT_TYPES:
                child_props = _compile_table_object(ctx, obj_spec)
            elif obj_spec.type == "scatter":
                child_props = _compile_scatter_object(ctx, obj_spec)
            elif obj_spec.type == "filter":
                child_props = _compile_filter_object(ctx, obj_spec)
            elif obj_spec.type == "listbox":
                child_props = _compile_listbox_object(ctx, obj_spec)
            elif obj_spec.type == "text":
                child_props = _compile_text_object(ctx, obj_spec)
            elif obj_spec.type == "container":
                child_props = _compile_container_object(ctx, obj_spec)
            elif obj_spec.type == "layout_container":
                child_props = _compile_layout_container_object(ctx, obj_spec)
            else:
                raise ValueError(f"Unsupported object type: {obj_spec.type}")

            _apply_cube_member_defaults(child_props, obj_spec.type)

            if obj_spec.calculation_condition is not None:
                condition = obj_spec.calculation_condition
                child_props["qHyperCubeDef"]["qCalcCondition"] = {
                    "qCond": {"qv": condition.expression},
                    "qMsg": {"qv": condition.message},
                }

            if obj_spec.show_condition is not None:
                child_props["qCalcCond"] = {"qv": obj_spec.show_condition.expression}

            if obj_spec.show_conditions is not None:
                cube = child_props["qHyperCubeDef"]
                keys = [*obj_spec.resolved_dimensions(), *obj_spec.resolved_measures()]
                definitions = [*cube["qDimensions"], *cube["qMeasures"]]
                for key, definition in zip(keys, definitions, strict=True):
                    column_condition = obj_spec.show_conditions.get(key)
                    if column_condition is not None:
                        definition["qCalcCond"] = {"qv": column_condition.expression}

            if obj_spec.legend is not None:
                child_props["legend"] = {
                    "show": obj_spec.legend.show,
                    "dock": obj_spec.legend.dock,
                    "showTitle": obj_spec.legend.show_title,
                }

            if obj_spec.type == "kpi":
                _apply_kpi_color(child_props, obj_spec)
                _apply_kpi_thresholds(child_props, obj_spec)
            elif obj_spec.type == "gauge":
                # A gauge reads its threshold bands through the same segment block a KPI
                # uses, so both share one emitter.
                _apply_kpi_thresholds(child_props, obj_spec)
            elif obj_spec.type != "bullet":
                _apply_object_color(child_props, obj_spec, spec_copy)
            _apply_object_tooltip(child_props, obj_spec)
            if obj_spec.chart_show_details is not None:
                child_props["showDetails"] = obj_spec.chart_show_details
            if obj_spec.line_grid_spacing is not None:
                child_props["gridLine"] = _grid_line(obj_spec.line_grid_spacing)
            if obj_spec.grid_spacing is not None:
                child_props["gridLine"] = _grid_line(obj_spec.grid_spacing)
            if obj_spec.dimension_axis_display is not None:
                child_props["dimensionAxis"]["show"] = obj_spec.dimension_axis_display
            if obj_spec.measure_axis_display is not None:
                axis = (
                    child_props["measureAxes"][0]
                    if obj_spec.type == "combo"
                    else child_props["measureAxis"]
                )
                axis["show"] = obj_spec.measure_axis_display
            if obj_spec.type == "combo" and any(
                value is not None
                for value in (
                    obj_spec.secondary_axis_display,
                    obj_spec.secondary_axis_min,
                    obj_spec.secondary_axis_max,
                )
            ):
                secondary = child_props["measureAxes"][1]
                _apply_axis_range(
                    secondary, obj_spec.secondary_axis_min, obj_spec.secondary_axis_max
                )
                if obj_spec.secondary_axis_display is not None:
                    secondary["show"] = obj_spec.secondary_axis_display
            _apply_reference_lines(child_props, obj_spec, obj_id)
            _apply_table_columns(child_props, obj_spec)
            _apply_measure_formats(child_props, obj_spec, spec_copy)

            if spec_copy.selection_policy is not None and sheet_spec.scope_object == obj_key:
                child_props["subtitle"] = {
                    "qStringExpression": {"qExpr": f"={spec_copy.selection_policy.scope_variable}"}
                }
                child_props["showTitles"] = True

            if obj_spec.type != "filter":
                validate_native_chart(child_props, sheet_key, obj_key, obj_id, obj_spec.type)
                sheet_children.append({"id": obj_id, "properties": child_props})

        # Nest each container's declared children and drop them from the sheet level:
        # a contained chart keeps its qInfo id but is owned by the container.
        by_id = {child["id"]: child for child in sheet_children}
        for container_key, container in sheet_spec.resolved_objects():
            if container.type not in ("container", "layout_container"):
                continue
            container_id = object_ids[(sheet_key, container_key)]
            nested: list[dict[str, Any]] = []
            for tab in container.tabs or []:
                chart = by_id[object_ids[(sheet_key, tab.object)]]
                chart["properties"]["containerChildId"] = _cid(f"{container_id}:tab:{tab.object}")
                nested.append(chart)
            for item in container.layout_items or []:
                child = by_id[object_ids[(sheet_key, item.object)]]
                child_ref_id = _cid(f"{container_id}:layout:{item.object}")
                child["properties"]["childRefId"] = child_ref_id
                nested.append(child)
                by_id[container_id]["properties"]["objects"].append(
                    {
                        "childRefId": child_ref_id,
                        "label": item.label,
                        "bounds": {
                            "x": item.bounds[0],
                            "y": item.bounds[1],
                            "width": item.bounds[2],
                            "height": item.bounds[3],
                        },
                        "condition": {
                            "qValueExpression": {
                                "qExpr": (
                                    item.show_condition.expression[1:]
                                    if item.show_condition is not None
                                    else ""
                                )
                            }
                        },
                    }
                )
            by_id[container_id]["children"] = nested
        contained_ids = {object_ids[(sheet_key, key)] for key in container_parents}
        sheet_children = [child for child in sheet_children if child["id"] not in contained_ids]

        sheet_meta: dict[str, Any] = {
            "title": sheet_spec.title,
            "description": sheet_spec.description or "",
        }
        sheet_properties: dict[str, Any] = {
            "qInfo": {"qId": sheet_id, "qType": "sheet"},
            "qMetaDef": sheet_meta,
            "columns": grid_cols,
            "rows": grid_rows,
            "cells": sheet_cells,
            "qChildListDef": {"qData": {"title": "/title"}},
        }
        if sheet_spec.title_expression is not None:
            sheet_properties["labelExpression"] = _string_expression(
                sheet_spec.title_expression, sheet_spec.title
            )
        if sheet_spec.description_expression is not None:
            sheet_meta["descriptionExpression"] = _string_expression(
                sheet_spec.description_expression, sheet_spec.description or ""
            )
        if sheet_spec.show_condition is not None:
            sheet_properties["showCondition"] = _string_expression(sheet_spec.show_condition, "")
        if sheet_spec.rank is not None:
            sheet_properties["rank"] = sheet_spec.rank

        if sheet_spec.grid_resolution is not None:
            sheet_properties["gridResolution"] = sheet_spec.grid_resolution
        layout_options: dict[str, Any] = {}
        if sheet_spec.mobile_layout is not None:
            layout_options["mobileLayout"] = sheet_spec.mobile_layout.upper()
        layout = sheet_spec.layout
        if layout is not None:
            layout_options["sheetMode"] = layout.mode.upper()
            if layout.extendable is not None:
                layout_options["extendable"] = layout.extendable
            if layout.mode == "responsive":
                sheet_properties["height"] = layout.height_percent
            else:
                sheet_properties["pxWidth"] = layout.width_pixels
                sheet_properties["pxHeight"] = layout.height_pixels
        if layout_options:
            sheet_properties["layoutOptions"] = layout_options

        validate_native_sheet(sheet_properties, sheet_key, sheet_id)
        compiled_sheets.append(
            {
                "id": sheet_id,
                "title": sheet_spec.title,
                "properties": sheet_properties,
                "children": sheet_children,
            }
        )

    _blank_reference_mirrors(compiled_sheets, reference_dim_ids, reference_meas_ids)
    _drop_empty_library_ids(compiled_sheets)
    return {
        "schemaVersion": "1",
        "app": app,
        "masterDimensions": compiled_dimensions,
        "masterMeasures": compiled_measures,
        "sheets": compiled_sheets,
    }


def compile_spec_to_dict(spec_input: FrontendSpec | dict[str, Any] | str | Path) -> dict[str, Any]:
    """Compile specification input (dict, YAML text, Path, or FrontendSpec) to dict."""
    if isinstance(spec_input, FrontendSpec):
        return compile_spec(spec_input)
    spec = parse_spec(spec_input)
    return compile_spec(spec)


def compile_spec_to_json(
    spec_input: FrontendSpec | dict[str, Any] | str | Path, indent: int = 2
) -> str:
    """Compile specification to deterministic formatted JSON string."""
    payload = compile_spec_to_dict(spec_input)
    return json.dumps(payload, indent=indent, ensure_ascii=False) + "\n"


def compile_spec_file(
    spec_path: Path | str, output_path: Path | str | None = None, indent: int = 2
) -> str:
    """Compile a spec file and optionally save to output_path. Refuses to overwrite source."""
    src = Path(spec_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source specification file not found: {src}")

    if output_path is not None:
        out = Path(output_path).resolve()
        if out == src or (out.exists() and out.samefile(src)):
            raise ValueError(f"Refusing to overwrite input specification file: {src}")

    json_text = compile_spec_to_json(src, indent=indent)

    if output_path is not None:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json_text, encoding="utf-8")

    return json_text
