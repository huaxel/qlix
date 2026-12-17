"""Offline JSON Schema for authoring, not a replacement for semantic validation."""

from __future__ import annotations

from typing import Any

from .spec import (
    _DATE_PICKER_FIELDS,
    _MAP_FIELDS,
    _MAP_LINE_ENDPOINT_FIELDS,
    _OBJECT_TYPE_FIELDS,
    _REFERENCE_LINE_TYPES,
    ENGINE_ID_RE,
    IDENTIFIER_RE,
    QLIK_VARIABLE_RE,
    TABLE_OBJECT_TYPES,
    UUID_RE,
    FrontendSpec,
    ObjectSpec,
)


def _identifier_schema() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 64,
        "pattern": IDENTIFIER_RE.pattern,
        "allOf": [
            {"not": {"pattern": "__|[\\r\\n]"}},
            {"not": {"pattern": UUID_RE.pattern}},
        ],
    }


def frontend_json_schema() -> dict[str, Any]:
    """Build a fresh Draft 2020-12 authoring schema from the strict runtime models.

    Pydantic emits types, enums, required fields, and unknown-field rejection.
    Custom parser validators require explicit authoring projections below. Joins
    between declarations, chart arity, bounds relative to a grid, overlapping
    cells, duplicate YAML keys, and expression semantics remain compiler checks.
    """
    schema = FrontendSpec.model_json_schema(mode="validation")
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "Qlik frontend specification (v1)"
    schema["description"] = (
        "Editor validation and completion for Qlik frontend YAML. "
        "Run compile_frontend.py for authoritative reference, arity, and layout validation."
    )
    props = schema["properties"]
    props["app"].update(_identifier_schema())
    for name in ("dimensions", "measures", "sheets"):
        props[name]["propertyNames"] = _identifier_schema()
    props["retire_sheets"].update(
        {
            "uniqueItems": True,
            "items": {"type": "string", "pattern": "^" + ENGINE_ID_RE.pattern + "$"},
            "description": (
                "Explicit previously-owned sheet IDs to destroy. Requires the separate "
                "frontend_retire capability; omitting a sheet from sheets still conflicts."
            ),
        }
    )

    defs = schema["$defs"]
    defs["SheetNavigationSpec"]["properties"]["sheet"].update(_identifier_schema())
    defs["MeasureSpec"]["properties"]["unit"]["description"] = (
        "Declared unit for review; the compiler does not infer it."
    )
    defs["MeasureSpec"]["properties"]["grain"]["description"] = (
        "Declared source grain; reconcile it with the governed source model."
    )
    defs["DimensionSpec"]["properties"]["semantic_role"]["description"] = (
        "Optional semantic role; period roles are checked against selection and trend policies."
    )
    defs["ChartShowConditionSpec"]["description"] = (
        "A visual show condition: the chart renders only while the expression is true. "
        "Declare the source fields so the field audit can resolve them."
    )
    defs["ChartShowConditionSpec"]["properties"]["expression"]["description"] = (
        "A Qlik expression beginning with '='."
    )
    defs["ObjectSpec"]["properties"]["show_condition"]["description"] = (
        "Visual show condition; supported on kpi, line, bar, combo, and scatter objects."
    )
    defs["ObjectSpec"]["properties"]["kpi_text_align"]["description"] = (
        "KPI value alignment; KPI objects only."
    )
    defs["ObjectSpec"]["properties"]["kpi_font_size"]["description"] = (
        "KPI value size preset; KPI objects only."
    )
    defs["ObjectSpec"]["properties"]["kpi_show_measure_title"]["description"] = (
        "Whether the KPI shows its measure title; KPI objects only."
    )
    defs["ObjectSpec"]["properties"]["kpi_background"]["description"] = (
        "KPI tile background: a hex colour, false to leave it uncoloured, or an expression; "
        "KPI objects only."
    )
    defs["KpiBackgroundExpressionSpec"]["description"] = (
        "Expression-backed KPI background. The expression starts with '=' and declares the "
        "fields it reads."
    )
    defs["ContainerTabSpec"]["description"] = (
        "One labelled tab of a container: a reference to a chart on the same sheet, with an "
        "optional show condition."
    )
    defs["LayoutContainerItemSpec"]["description"] = (
        "One positioned child of a layout container: percentage bounds inside the container "
        "canvas and an optional show condition."
    )
    defs["ObjectSpec"]["properties"]["tabs"]["description"] = (
        "Ordered container tabs; container objects only. A tab cannot name a container."
    )
    defs["ObjectSpec"]["properties"]["layout_items"]["description"] = (
        "Positioned children of a layout container; layout_container objects only."
    )
    defs["LegendSpec"]["description"] = (
        "Native legend display and placement for charts that render one."
    )
    defs["ObjectSpec"]["properties"]["legend"]["description"] = (
        "Legend override; supported on bar, line, combo, and scatter objects."
    )
    defs["ListboxOptionsSpec"]["description"] = (
        "Per-dimension listbox display overrides for a filter pane; at least one setting "
        "is required, layout_order and grid_limit require grid layout, and a histogram "
        "requires count or percent frequency."
    )
    defs["ObjectSpec"]["properties"]["wildcard_search"]["description"] = (
        "Object-level wildcard search default for the filter pane's listboxes."
    )
    defs["ThresholdExpressionSpec"]["properties"]["expression"]["pattern"] = r"^=\s*\S"
    defs["ThresholdExpressionSpec"]["properties"]["field_dependencies"]["uniqueItems"] = True
    defs["ThresholdExpressionSpec"]["description"] = (
        "An expression-backed KPI limit. The expression starts with '=' and declares the "
        "fields it reads."
    )
    # JSON Schema cannot compare array lengths directly. Limits are capped at ten,
    # so each allowed band count keeps the editor aligned with the parser.
    defs["ThresholdsSpec"]["description"] = (
        "KPI conditional coloring: strictly increasing limits and one hex color per interval."
    )
    defs["ThresholdsSpec"]["allOf"] = [
        {
            "if": {
                "properties": {"limits": {"minItems": count, "maxItems": count}},
                "required": ["limits"],
            },
            "then": {
                "properties": {
                    "colors": {"minItems": count + 1, "maxItems": count + 1},
                    "icons": {
                        "anyOf": [
                            {"type": "null"},
                            {"type": "array", "minItems": count + 1, "maxItems": count + 1},
                        ]
                    },
                }
            },
        }
        for count in range(1, 11)
    ]
    defs["ReferenceLineSpec"]["description"] = (
        "A measure-axis reference line with exactly one of value or expression."
    )
    defs["ReferenceLineSpec"]["oneOf"] = [
        {
            "required": ["value"],
            "properties": {"value": {"type": "number"}, "expression": {"type": "null"}},
        },
        {
            "required": ["expression"],
            "properties": {
                "value": {"type": "null"},
                "expression": {"type": "string", "pattern": "^=.+"},
            },
        },
    ]

    def _show_condition_rules() -> list[dict[str, Any]]:
        return [
            {
                "if": {
                    "properties": {"show_condition": {"type": "string"}},
                    "required": ["show_condition"],
                },
                "then": {
                    "required": ["field_dependencies"],
                    "properties": {
                        "show_condition": {"type": "string", "pattern": "^=.+"},
                        "field_dependencies": {"type": "array", "uniqueItems": True},
                    },
                },
                "else": {"properties": {"field_dependencies": {"type": "null"}}},
            }
        ]

    defs["ReferenceLineSpec"]["allOf"] = _show_condition_rules()
    position_fields = ("value", "expression", "text", "text_expression")
    defs["DimensionReferenceLineSpec"]["description"] = (
        "A dimension-axis reference with exactly one position: a number, an expression, "
        "literal text, or a text expression."
    )
    defs["DimensionReferenceLineSpec"]["oneOf"] = [
        {
            "required": [name],
            "properties": {
                other: (
                    {"type": "number"}
                    if other == "value"
                    else {"type": "string", "pattern": "^=.+"}
                    if other in ("expression", "text_expression")
                    else {"type": "string", "minLength": 1, "pattern": "^[^=]"}
                )
                if other == name
                else {"type": "null"}
                for other in position_fields
            },
        }
        for name in position_fields
    ]
    defs["DimensionReferenceLineSpec"]["allOf"] = _show_condition_rules()

    def _column_expression_rule(name: str, *, pattern: str | None = None) -> dict[str, Any]:
        properties: dict[str, Any] = {"field_dependencies": {"type": "array", "uniqueItems": True}}
        if pattern is not None:
            properties[name] = {"type": "string", "pattern": pattern}
        return {
            "if": {
                "required": [name],
                "properties": {name: {"type": "string"}},
            },
            "then": {"required": ["field_dependencies"], "properties": properties},
        }

    defs["TableColumnWidthSpec"]["description"] = (
        "Native column width: auto, fit to content, pixels from 20 to 2000, or a percentage "
        "greater than 0 and at most 100."
    )
    defs["TableColumnWidthSpec"]["properties"]["percentage"]["anyOf"] = [
        {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
        {"type": "null"},
    ]
    defs["TableLinkSpec"]["description"] = (
        "A link on a table dimension column. The URL expression starts with '='. "
        "Use a literal label or a label expression, and declare field_dependencies "
        "([] when the expressions read no field)."
    )
    link_label = next(
        option
        for option in defs["TableLinkSpec"]["properties"]["label"]["anyOf"]
        if option.get("type") == "string"
    )
    link_label["allOf"] = [
        {"not": {"pattern": "^="}},
        {"not": {"pattern": "[\\u0000-\\u001F\\u007F]"}},
    ]
    defs["TableLinkSpec"]["allOf"] = [
        {
            "not": {
                "required": ["label", "label_expression"],
                "properties": {
                    "label": {"type": "string"},
                    "label_expression": {"type": "string"},
                },
            }
        }
    ]
    defs["TableMiniChartSpec"]["description"] = (
        "A native mini-chart on a table measure column. dimension_field is a literal "
        "model field. show_dots applies only to sparkline. A posNeg chart has no y-axis."
    )
    defs["TableMiniChartSpec"]["properties"]["dimension_field"]["description"] = (
        "Literal model field drawn across the mini-chart. Expressions are rejected."
    )
    defs["TableMiniChartSpec"]["properties"]["dimension_field"]["not"] = {"pattern": "^="}
    defs["TableMiniChartSpec"]["properties"]["dimension_field"]["allOf"] = [
        {"not": {"pattern": "[\\u0000-\\u001F\\u007F]"}}
    ]
    defs["TableMiniChartSpec"]["allOf"] = [
        {
            "if": {
                "properties": {"type": {"not": {"const": "sparkline"}}},
                "required": ["type"],
            },
            "then": {"properties": {"show_dots": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"const": "posNeg"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "y_axis_scale": {"type": "null"},
                    "y_axis_position": {"type": "null"},
                }
            },
        },
    ]
    defs["TableColumnSpec"]["description"] = (
        "Styling for one table or pivot column. Declare field_dependencies for every "
        "expression or show condition, using [] when the expression reads no field. "
        "A mini_chart names its own dimension field and does not use that list. "
        "A link declares its own field_dependencies."
    )
    defs["TableColumnSpec"]["allOf"] = [
        _column_expression_rule("show_condition", pattern=r"^=\s*\S"),
        _column_expression_rule("background_expression"),
        _column_expression_rule("text_expression"),
        _column_expression_rule("text_style_expression"),
        {
            "not": {
                "required": ["width", "column_width"],
                "properties": {
                    "width": {"not": {"type": "null"}},
                    "column_width": {"not": {"type": "null"}},
                },
            }
        },
        {
            "if": {
                "required": ["column_width"],
                "properties": {
                    "column_width": {
                        "properties": {"type": {"const": "pixels"}},
                        "required": ["type"],
                    }
                },
            },
            "then": {
                "properties": {
                    "column_width": {
                        "required": ["pixels"],
                        "not": {"required": ["percentage"]},
                    }
                }
            },
        },
        {
            "if": {
                "required": ["column_width"],
                "properties": {
                    "column_width": {
                        "properties": {"type": {"const": "percentage"}},
                        "required": ["type"],
                    }
                },
            },
            "then": {
                "properties": {
                    "column_width": {
                        "required": ["percentage"],
                        "not": {"required": ["pixels"]},
                    }
                }
            },
        },
        {
            "if": {
                "required": ["column_width"],
                "properties": {
                    "column_width": {
                        "properties": {"type": {"enum": ["auto", "fit_to_content"]}},
                        "required": ["type"],
                    }
                },
            },
            "then": {
                "properties": {
                    "column_width": {
                        "not": {"anyOf": [{"required": ["pixels"]}, {"required": ["percentage"]}]}
                    }
                }
            },
        },
    ]
    defs["ObjectSpec"]["properties"]["columns"]["description"] = (
        "Per-column settings on table and pivot objects, keyed by one of that object's "
        "columns. Mini-charts and total modes are limited to table measure columns, and "
        "links to table dimension columns. A column takes a preset 'format' or an "
        "explicit 'number_format', never both."
    )
    defs["TableColumnSpec"]["properties"]["total"]["description"] = (
        "How the table's total row aggregates this measure column: 'expression' evaluates "
        "the measure in total context, 'sum_of_rows' adds the displayed rows (Qlik "
        "qBrutalSum). Straight tables only, and inert when 'show_totals' is false."
    )
    number_format_schema = defs["TableColumnNumberFormatSpec"]
    number_format_schema["description"] = (
        "An explicit Qlik number format for one numeric column, where the presets do not "
        "fit. Date and timestamp patterns carry 'pattern' only: digit and separator "
        "settings do not apply to them."
    )
    number_format_schema["properties"]["pattern"].update(
        {
            "pattern": "^(?=[^\\u0000-\\u001f]*$)\\S(?:.*\\S)?$",
            "description": "Qlik format pattern, e.g. '#,##0.00' or 'DD/MM/YYYY'.",
        }
    )
    separator_conflicts = [
        {
            "properties": {
                "decimal_separator": {"const": symbol},
                "thousands_separator": {"const": symbol},
            },
            "required": ["decimal_separator", "thousands_separator"],
        }
        for symbol in (",", ".")
    ]
    number_format_schema.update(
        {
            "not": {
                "anyOf": separator_conflicts,
            },
            "anyOf": [
                {
                    "properties": {"type": {"enum": ["fixed", "money"]}},
                },
                {
                    "properties": {"type": {"enum": ["date", "timestamp"]}},
                    "not": {
                        "anyOf": [
                            {"required": ["decimals"]},
                            {"required": ["use_thousands"]},
                            {"required": ["decimal_separator"]},
                            {"required": ["thousands_separator"]},
                        ]
                    },
                },
            ],
            "description": "Explicit Qlik number format for one numeric column.",
        }
    )
    defs["ChartTooltipSpec"]["properties"]["field_dependencies"].update(
        {
            "uniqueItems": True,
            "items": {"type": "string", "minLength": 1, "pattern": "^\\S(?:.*\\S)?$"},
            "description": "Fields the tooltip expressions read; unique, trimmed names.",
        }
    )
    column_spec_schema = defs["TableColumnSpec"]
    column_spec_schema["not"] = {
        "required": ["format", "number_format"],
        "properties": {"number_format": {"not": {"type": "null"}}},
    }
    defs["TableSortKeySpec"]["description"] = (
        "One column in a table's ordered sort priority list; the first key sorts first and "
        "each later key breaks the previous keys' ties."
    )
    defs["TableSortKeySpec"]["properties"]["column"].update(
        {
            "pattern": "^\\S(?:.*\\S)?$",
            "description": "Dimension or measure key declared on the same table object.",
        }
    )
    defs["TableSortKeySpec"]["properties"]["direction"]["description"] = (
        "Ascending when omitted. 'asc'/'ascending' and 'desc'/'descending' are equivalent."
    )
    column_object = defs["ObjectSpec"]["properties"]["columns"]["anyOf"][0]
    column_object["propertyNames"] = _identifier_schema()
    defs["ObjectSpec"]["properties"]["thresholds"]["description"] = (
        "KPI, gauge or bullet bands. One more color than limits; icons are KPI-only. "
        "Gauge limits must be literal; KPI and bullet limits may use expressions."
    )
    defs["ObjectSpec"]["properties"]["reference_lines"]["description"] = (
        "Measure-axis reference lines on gauge, histogram, line, bar, combo, scatter, waterfall, and boxplot objects."
    )
    defs["ObjectSpec"]["properties"]["dimension_reference_lines"]["description"] = (
        "Dimension-axis reference lines on line, bar, and combo charts."
    )
    for name in ("MapPointLayerSpec", "MapAreaLayerSpec"):
        defs[name]["not"] = {
            "required": ["color", "color_by_measure"],
            "properties": {"color_by_measure": {"type": "object"}},
        }
    for name in (
        "MapPointLayerSpec",
        "MapAreaLayerSpec",
        "MapLineLayerSpec",
        "MapDensityLayerSpec",
    ):
        defs[name].setdefault("allOf", []).append(
            {
                "if": {
                    "required": ["sort_expression"],
                    "properties": {"sort_expression": {"type": "string"}},
                },
                "then": {
                    "required": ["sort_field_dependencies"],
                    "properties": {"sort_field_dependencies": {"type": "array"}},
                },
                "else": {
                    "properties": {
                        "sort_field_dependencies": {"type": "null"},
                        "sort_direction": {"type": "null"},
                    },
                },
            }
        )
    geometry_modes: list[dict[str, Any]] = [
        {
            "required": [binding],
            "properties": {
                "geometry_field": {"type": "string" if binding == "geometry_field" else "null"},
                "geometry_expression": {
                    "type": "object" if binding == "geometry_expression" else "null"
                },
            },
        }
        for binding in ("geometry_field", "geometry_expression")
    ]
    defs["MapAreaLayerSpec"]["oneOf"] = geometry_modes
    defs["MapLineLayerSpec"]["oneOf"] = [
        {
            **mode,
            "properties": mode["properties"]
            | {name: {"type": "null"} for name in _MAP_LINE_ENDPOINT_FIELDS},
        }
        for mode in geometry_modes
    ] + [
        {
            "required": list(_MAP_LINE_ENDPOINT_FIELDS),
            "properties": {
                "geometry_field": {"type": "null"},
                "geometry_expression": {"type": "null"},
            }
            | {name: {"type": "string"} for name in _MAP_LINE_ENDPOINT_FIELDS},
        },
    ]
    boxplot_modes = {
        "tukey": "tukey",
        "fractiles": "fractiles",
        "stdDev": "std_dev",
        "custom": "elements",
    }
    defs["BoxplotOptionsSpec"]["allOf"] = [
        {
            "if": {
                "properties": {"mode": {"const": mode}},
                **({"required": ["mode"]} if mode != "tukey" else {}),
            },
            "then": {
                "properties": {
                    name: {"type": "null"} for name in boxplot_modes.values() if name != owned
                }
                | ({"elements": {"type": "object"}} if mode == "custom" else {}),
                **({"required": ["elements"]} if mode == "custom" else {}),
            },
        }
        for mode, owned in boxplot_modes.items()
    ]
    table_style = defs["StraightTableStyleSpec"]
    table_style["anyOf"] = [
        {"required": [name], "properties": {name: {"not": {"type": "null"}}}}
        for name in table_style["properties"]
    ]
    table_style["if"] = {
        "anyOf": [
            {"required": [name], "properties": {name: {"type": "string"}}}
            for name in ("content_hover_color", "content_hover_font_color")
        ]
    }
    table_style["then"] = {
        "required": ["content_hover_effect"],
        "properties": {"content_hover_effect": {"const": True}},
    }
    defs["HistogramBinsSpec"]["allOf"] = [
        {
            "if": {"properties": {"mode": {"const": mode}}},
            "then": {
                "properties": {name: {"type": "null"} for name in forbidden}
                | ({required: {"type": "integer"}} if required else {}),
                **({"required": [required]} if required else {}),
            },
        }
        for mode, required, forbidden in (
            ("auto", None, ("count", "size", "offset")),
            ("count", "count", ("size", "offset")),
            ("size", "size", ("count",)),
        )
    ]
    dimension_schema = defs["DimensionSpec"]
    dimension_schema["description"] = (
        "A master dimension backed by exactly one field, calculation, drill-down, or cyclic group. "
        "Calculated expressions must declare their source fields."
    )
    dimension_schema["properties"]["field"]["description"] = "A source-model field name."
    dimension_schema["properties"]["expression"].update(
        {"description": "A Qlik calculated dimension, beginning with '='."}
    )
    dimension_schema["properties"]["sort"].update(
        {
            "description": (
                "Primary sort criterion: 'expression' (auto), 'numeric', 'ascii', or 'load_order'."
            )
        }
    )
    dimension_schema["properties"]["sort_direction"].update(
        {"description": "Direction applied to the primary sort criterion."}
    )
    dimension_sources = {
        "field": "string",
        "expression": "string",
        "drill_down": "array",
        "cyclic": "array",
    }
    dimension_variants = []
    for source in dimension_sources:
        required_fields = [source]
        source_properties = {
            name: {"type": kind if name == source else "null"}
            for name, kind in dimension_sources.items()
        }
        if source == "expression":
            required_fields.append("field_dependencies")
            source_properties[source]["pattern"] = "^="
            source_properties["field_dependencies"] = {"type": "array"}
        elif source in ("drill_down", "cyclic"):
            source_properties["label_expression"] = {"type": "null"}
            source_properties["field_dependencies"] = {"type": "null"}
        dimension_variants.append({"required": required_fields, "properties": source_properties})
    dimension_schema["oneOf"] = dimension_variants
    policy_props = defs["PeriodSelectionPolicySpec"]["properties"]
    for name in ("latest_complete_variable", "scope_variable"):
        policy_props[name].update(
            {
                "minLength": 1,
                "maxLength": 64,
                "pattern": QLIK_VARIABLE_RE.pattern,
                "allOf": [{"not": {"pattern": "[\\r\\n]"}}],
            }
        )
    sheet_props = defs["SheetSpec"]["properties"]
    sheet_props["objects"]["propertyNames"] = _identifier_schema()
    row_items = defs["SheetRowSpec"]["properties"]["items"]
    row_items.update(items=_identifier_schema(), uniqueItems=True)
    defs["SheetSpec"]["if"] = {"required": ["rows"]}
    defs["SheetSpec"]["then"] = {
        "properties": {"objects": {"additionalProperties": {"not": {"required": ["position"]}}}}
    }
    sheet_props["grid"] = {
        "title": "Grid",
        "description": "[columns, rows], each from 1 to 1000",
        "type": "array",
        "minItems": 2,
        "maxItems": 2,
        "items": {"type": "integer", "minimum": 1, "maximum": 1000},
    }
    object_schema = defs["ObjectSpec"]
    variable_dependency_note = (
        "Variables this declaration reads, as simple or dot-qualified names; unique, and "
        "inventory-only — the compiler emits nothing for them."
    )
    for definition, scopes in (
        ("DimensionSpec", ("variable_dependencies",)),
        ("MeasureSpec", ("variable_dependencies",)),
        ("SheetSpec", ("variable_dependencies",)),
        ("ObjectSpec", ("variable_dependencies",)),
    ):
        for scope in scopes:
            if scope in defs[definition]["properties"]:
                defs[definition]["properties"][scope]["description"] = variable_dependency_note

    object_schema["properties"]["sort_keys"]["description"] = (
        "Ordered table sort priority list (1-100 keys, each column at most once). "
        "Dimension keys may override their sort mode. Mutually exclusive with 'sort_by' "
        "and 'sort_by_measure'."
    )
    object_schema["properties"]["column_order"]["description"] = (
        "Table display order: these column keys first, in this order, then the remaining "
        "columns in declaration order. Sort keys keep indexing the hypercube, not the "
        "display, so 'column_order' and 'sort_keys' can be combined freely. Unlike legacy "
        "pixel 'width', per-column 'column_width' follows its own column."
    )
    object_schema["not"] = {
        "anyOf": [
            {
                "properties": {"sort_by": {"type": "string"}, "sort_keys": {"type": "array"}},
                "required": ["sort_by", "sort_keys"],
            },
            {
                "properties": {
                    "sort_by_measure": {"type": "string"},
                    "sort_keys": {"type": "array"},
                },
                "required": ["sort_by_measure", "sort_keys"],
            },
            {
                "properties": {
                    "sort_keys": {"type": "array"},
                    "sort_direction": {"not": {"const": "desc"}},
                },
                "required": ["sort_keys", "sort_direction"],
            },
        ]
    }
    object_schema["properties"]["variable_name"]["anyOf"][0]["allOf"] = [
        {"not": {"pattern": "[\\r\\n]"}}
    ]
    object_schema["properties"]["position"] = {
        "title": "Position",
        "description": "[column, row, width, height]; grid bounds and overlaps need compilation",
        "type": "array",
        "minItems": 4,
        "maxItems": 4,
        "prefixItems": [
            {"type": "integer", "minimum": 0},
            {"type": "integer", "minimum": 0},
            {"type": "integer", "minimum": 1},
            {"type": "integer", "minimum": 1},
        ],
        "items": False,
    }
    object_schema["properties"]["show_totals"]["description"] = (
        "Table-only boolean. Omission or null preserves historical totals visibility."
    )
    object_schema["properties"]["show_all_values"]["description"] = (
        "Keep dimension values visible when they have no associated rows; supported on "
        "bar, combo, line, pivot, and table objects."
    )
    object_schema["properties"]["suppress_zero_values"]["description"] = (
        "Table, pivot or bullet setting that removes rows whose measures are all zero."
    )
    object_schema["properties"]["top_n"]["description"] = (
        "Table-only fixed top count (1–1000) ranked by the first measure; requires one dimension "
        "and descending sort_by on that measure."
    )
    object_schema["properties"]["show_others"]["description"] = (
        "When top_n is set, include the remaining dimension values as one Autres row."
    )
    object_schema["properties"]["others_label"]["description"] = (
        "Static label for the remainder row; requires show_others."
    )
    object_schema["properties"]["others_label_expression"]["description"] = (
        "Qlik expression for a dynamic remainder-row label; requires show_others and is mutually "
        "exclusive with others_label."
    )
    object_schema["properties"]["suppress_missing"]["description"] = (
        "Omit or null to keep the chart type's default null handling; set false to "
        "show null dimension values (or true to suppress them)."
    )
    object_schema["properties"]["x_axis_label"]["description"] = (
        "Optional custom label for the dimension (x) axis on line, bar, combo, and scatter charts."
    )
    object_schema["properties"]["y_axis_label"]["description"] = (
        "Optional custom label for the measure (y) axis on line, bar, combo, and scatter charts."
    )
    object_schema["properties"]["y_axis_min"]["description"] = (
        "Optional minimum for the measure (y) axis on line, bar, combo, and scatter charts."
    )
    object_schema["properties"]["y_axis_max"]["description"] = (
        "Optional maximum for the measure (y) axis on line, bar, combo, and scatter charts."
    )
    object_schema["properties"]["orientation"]["description"] = (
        "Bar and combo orientation: 'vertical' (default) or 'horizontal'."
    )
    object_schema["properties"]["line_style"]["description"] = (
        "Line rendering: 'line' (default) or filled 'area'. Line only."
    )
    object_schema["properties"]["null_mode"]["description"] = (
        "How line and combo charts render missing measure values: 'gap' (default), "
        "'connect', or 'zero'."
    )
    # Container placement settings describe the container that owns the tabs, so the
    # editor must refuse them on the charts a container holds.
    container_only_fields = (
        "tabs",
        "layout_items",
        "container_borders",
        "default_tab",
        "container_show_tabs",
        "container_use_dropdown",
        "container_use_scroll_buttons",
        "container_show_icons",
        "container_show_details",
        "container_disable_nav_menu",
    )

    interaction_rules: list[dict[str, Any]] = [
        {
            "if": {
                "anyOf": [
                    {
                        "required": ["line_stacked_area"],
                        "properties": {"line_stacked_area": {"not": {"type": "null"}}},
                    },
                    {
                        "required": ["line_separate_stacking"],
                        "properties": {"line_separate_stacking": {"not": {"type": "null"}}},
                    },
                ]
            },
            "then": {"properties": {"line_style": {"const": "area"}}},
        },
        {
            "if": {
                "anyOf": [
                    {
                        "required": ["bar_show_total_labels"],
                        "properties": {"bar_show_total_labels": {"not": {"type": "null"}}},
                    },
                    {
                        "required": ["bar_show_segment_labels"],
                        "properties": {"bar_show_segment_labels": {"not": {"type": "null"}}},
                    },
                ]
            },
            "then": {
                "properties": {
                    "grouping": {"enum": ["stacked", "percent"]},
                    "show_labels": {"const": True},
                }
            },
        },
        {
            "if": {
                "required": ["grid_spacing"],
                "properties": {"grid_spacing": {"not": {"type": "null"}}},
            },
            "then": {"properties": {"line_grid_spacing": {"type": "null"}}},
        },
        {
            "if": {"required": ["tooltip"], "properties": {"tooltip": {"not": {"type": "null"}}}},
            "then": {
                "properties": {
                    "type": {"enum": ["bar", "line", "combo"]},
                    "dimension": {"type": "string"},
                    "tooltip": {
                        "anyOf": [
                            {
                                "required": ["hide_basic"],
                                "properties": {"hide_basic": {"const": True}},
                            },
                            {
                                "anyOf": [
                                    {"required": [name]}
                                    for name in (
                                        "title",
                                        "title_expression",
                                        "description",
                                        "description_expression",
                                        "rows",
                                    )
                                ]
                            },
                        ]
                    },
                }
            },
        },
        {
            "if": {
                "required": ["tooltip"],
                "properties": {
                    "tooltip": {
                        "anyOf": [
                            {"required": [name]}
                            for name in ("title_expression", "description_expression", "rows")
                        ]
                    }
                },
            },
            "then": {"properties": {"tooltip": {"required": ["field_dependencies"]}}},
        },
    ]

    def _type_field_rules() -> list[dict[str, Any]]:
        """Refuse every type-specific field on the types that do not own it.

        Derived from the parser's own allowlist table (``_OBJECT_TYPE_FIELDS``), so a
        new type-specific field reaches the editor without a second, drifting edit here.
        """
        return [
            {
                "if": {
                    "properties": {"type": {"not": {"enum": list(allowed)}}},
                    "required": ["type"],
                },
                "then": {
                    "properties": {
                        field: {
                            "const": ObjectSpec.model_fields[field].get_default(
                                call_default_factory=True
                            )
                        }
                        for field in fields
                    }
                },
            }
            for fields, allowed in _OBJECT_TYPE_FIELDS
        ]

    def _container_field_rules() -> list[dict[str, Any]]:
        """Every field outside a container type's allowlist must keep its default.

        Containers carry a tab list and presentation settings, not chart data; the
        parser enforces that, and the editor must refuse the same documents instead of
        offering properties the compiler will reject.
        """
        shared = (
            "type",
            "position",
            "show_titles",
            "title",
            "title_expression",
            "subtitle",
            "subtitle_expression",
            "footnote",
            "footnote_expression",
            "show_condition",
            "field_dependencies",
        )
        container_allowed = {
            *shared,
            "tabs",
            "default_tab",
            "container_borders",
            "container_show_tabs",
            "container_use_dropdown",
            "container_use_scroll_buttons",
            "container_show_icons",
            "container_show_details",
            "container_disable_nav_menu",
        }
        layout_allowed = {*shared, "layout_items"}
        rules: list[dict[str, Any]] = []
        for type_name, allowed in (
            ("container", container_allowed),
            ("layout_container", layout_allowed),
        ):
            rules.append(
                {
                    "if": {"properties": {"type": {"const": type_name}}, "required": ["type"]},
                    "then": {
                        "required": ["tabs" if type_name == "container" else "layout_items"],
                        "properties": {
                            **{
                                name: {"const": field.get_default(call_default_factory=True)}
                                for name, field in ObjectSpec.model_fields.items()
                                if name not in allowed
                            },
                            # The owning list is not optional: an empty container is an
                            # authoring error, not a container that renders nothing.
                            "tabs" if type_name == "container" else "layout_items": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 24,
                            },
                        },
                    },
                }
            )
        return rules

    object_schema["allOf"] = [
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["container", "layout_container"]}}},
                "required": ["type"],
            },
            "then": {"properties": {field: {"type": "null"} for field in container_only_fields}},
        },
        *_type_field_rules(),
        *interaction_rules,
        *_container_field_rules(),
        {
            "if": {"properties": {"type": {"const": "map"}}, "required": ["type"]},
            "then": {
                "required": ["map_layers"],
                "properties": {
                    **{
                        name: {"const": field.get_default(call_default_factory=True)}
                        for name, field in ObjectSpec.model_fields.items()
                        if name not in _MAP_FIELDS
                    },
                    "map_layers": {"type": "array"},
                },
            },
        },
        {
            "if": {
                "required": ["map_scale_bar_units"],
                "properties": {"map_scale_bar_units": {"not": {"type": "null"}}},
            },
            "then": {
                "required": ["map_show_scale_bar"],
                "properties": {"map_show_scale_bar": {"const": True}},
            },
        },
        {
            "if": {"properties": {"type": {"const": "date_picker"}}, "required": ["type"]},
            "then": {
                "required": ["date_field"],
                "properties": {
                    **{
                        name: {"const": field.get_default(call_default_factory=True)}
                        for name, field in ObjectSpec.model_fields.items()
                        if name not in _DATE_PICKER_FIELDS
                    },
                    "date_field": {"type": "string"},
                },
            },
        },
        {
            "if": {"properties": {"type": {"not": {"const": "text"}}}, "required": ["type"]},
            "then": {"properties": {"markdown": {"type": "null"}}},
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": list(TABLE_OBJECT_TYPES)}}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "show_totals": {"type": "null"},
                    "sort_keys": {"type": "null"},
                    "column_order": {"type": "null"},
                }
            },
        },
        {
            "if": {
                "properties": {
                    "type": {
                        "not": {"enum": ["bar", "combo", "line", "pivot", *TABLE_OBJECT_TYPES]}
                    }
                },
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "show_all_values": {"const": False},
                }
            },
        },
        {
            "if": {
                "properties": {"top_n": {"type": "integer"}},
                "required": ["top_n"],
            },
            "then": {
                "properties": {
                    "type": {"enum": list(TABLE_OBJECT_TYPES)},
                    "dimensions": {"minItems": 1, "maxItems": 1},
                    "measures": {"minItems": 1},
                    "sort_by": {"type": "string"},
                    "sort_direction": {"const": "desc"},
                },
                "anyOf": [
                    {"required": ["sort_by", "sort_direction"]},
                    {
                        "properties": {
                            "sort_keys": {
                                "type": "array",
                                "minItems": 1,
                                "prefixItems": [
                                    {
                                        "properties": {
                                            "direction": {"enum": ["desc", "descending"]}
                                        },
                                        "required": ["direction"],
                                    }
                                ],
                            }
                        },
                        "required": ["sort_keys"],
                    },
                ],
            },
        },
        {
            "if": {"properties": {"show_others": {"const": True}}, "required": ["show_others"]},
            "then": {
                "properties": {"top_n": {"type": "integer"}},
                "required": ["top_n"],
            },
        },
        {
            "if": {
                "properties": {"others_label": {"type": "string"}},
                "required": ["others_label"],
            },
            "then": {
                "properties": {"show_others": {"const": True}},
                "required": ["show_others"],
            },
        },
        {
            "if": {
                "properties": {"others_label_expression": {"type": "string"}},
                "required": ["others_label_expression"],
            },
            "then": {
                "properties": {"show_others": {"const": True}},
                "required": ["show_others"],
            },
        },
        {
            "not": {
                "properties": {
                    "others_label": {"type": "string"},
                    "others_label_expression": {"type": "string"},
                },
                "required": ["others_label", "others_label_expression"],
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["line", "bar", "combo", "scatter"]}}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "x_axis_label": {"type": "null"},
                    "y_axis_label": {"type": "null"},
                    "y_axis_min": {"type": "null"},
                    "y_axis_max": {"type": "null"},
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["bar", "combo"]}}},
                "required": ["type"],
            },
            "then": {"properties": {"orientation": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"not": {"const": "line"}}}, "required": ["type"]},
            "then": {"properties": {"line_style": {"type": "null"}}},
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["line", "combo"]}}},
                "required": ["type"],
            },
            "then": {"properties": {"null_mode": {"type": "null"}}},
        },
        {
            "if": {
                "properties": {
                    "type": {
                        "not": {
                            "enum": [
                                "line",
                                "bar",
                                "combo",
                                *TABLE_OBJECT_TYPES,
                                "pivot",
                                "scatter",
                                "bullet",
                                "mekko",
                                "treemap",
                            ]
                        }
                    }
                },
                "required": ["type"],
            },
            "then": {"properties": {"suppress_missing": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"const": "scatter"}}, "required": ["type"]},
            "then": {
                "required": ["measures"],
                "properties": {
                    "series": {"type": "null"},
                    "grouping": {"type": "null"},
                    "dimensions": {"maxItems": 1},
                    "measure": {"type": "null"},
                    "measures": {"type": "array", "minItems": 2, "maxItems": 3},
                },
                "if": {
                    "required": ["scatter_bubble_range"],
                    "properties": {"scatter_bubble_range": {"type": "array"}},
                },
                "then": {"properties": {"measures": {"minItems": 3}}},
            },
        },
        {
            "if": {"properties": {"type": {"const": "bullet"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "dimensions": {"maxItems": 1},
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                    "color": {"properties": {"mode": {"const": "single"}}},
                    "thresholds": {"properties": {"icons": {"type": "null"}}},
                },
                "oneOf": [
                    {
                        "required": ["measure"],
                        "properties": {
                            "measure": {"type": "string"},
                            "measures": {"type": "null"},
                        },
                    },
                    {
                        "required": ["measures"],
                        "properties": {
                            "measure": {"type": "null"},
                            "measures": {"type": "array", "minItems": 1, "maxItems": 1},
                        },
                    },
                ],
                "allOf": [
                    {
                        "if": {
                            "required": ["bullet_target_color"],
                            "properties": {"bullet_target_color": {"type": "string"}},
                        },
                        "then": {
                            "required": ["bullet_target"],
                            "properties": {"bullet_target": {"type": "number"}},
                        },
                    }
                ],
            },
        },
        {
            "if": {"properties": {"type": {"const": "treemap"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                },
                "allOf": [
                    {
                        "oneOf": [
                            {
                                "required": [singular],
                                "properties": {
                                    singular: {"type": "string"},
                                    plural: {"type": "null"},
                                },
                            },
                            {
                                "required": [plural],
                                "properties": {
                                    singular: {"type": "null"},
                                    plural: {
                                        "type": "array",
                                        "minItems": 1,
                                        "maxItems": maximum,
                                        "uniqueItems": True,
                                    },
                                },
                            },
                        ],
                    }
                    for singular, plural, maximum in (
                        ("dimension", "dimensions", 15),
                        ("measure", "measures", 1),
                    )
                ],
            },
        },
        {
            "if": {"properties": {"type": {"const": "mekko"}}, "required": ["type"]},
            "then": {
                "required": ["dimensions", "measure"],
                "properties": {
                    "dimensions": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 2,
                        "uniqueItems": True,
                    },
                    "measure": {"type": "string"},
                    "dimension": {"type": "null"},
                    "measures": {"type": "null"},
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                    "color": {"type": "null"},
                },
            },
        },
        {
            "if": {"properties": {"type": {"const": "waterfall"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "dimension": {"type": "null"},
                    "dimensions": {"maxItems": 0},
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                },
                "oneOf": [
                    {
                        "required": ["measure"],
                        "properties": {
                            "measure": {"type": "string"},
                            "measures": {"type": "null"},
                            "waterfall_operations": {"maxItems": 1},
                        },
                    },
                    {
                        "required": ["measures"],
                        "properties": {
                            "measure": {"type": "null"},
                            "measures": {"type": "array", "minItems": 1, "maxItems": 15},
                        },
                        # JSON Schema cannot compare lengths, so cover the bounded counts.
                        "allOf": [
                            {
                                "if": {"properties": {"measures": bounds}},
                                "then": {"properties": {"waterfall_operations": bounds}},
                            }
                            for count in range(1, 16)
                            for bounds in [{"minItems": count, "maxItems": count}]
                        ],
                    },
                ],
            },
        },
        {
            "if": {
                "properties": {"type": {"enum": ["distribution", "boxplot"]}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                    "color": {"type": "null"},
                },
                "allOf": [
                    {
                        "oneOf": [
                            {
                                "required": [singular],
                                "properties": {
                                    singular: {"type": "string"},
                                    plural: {"type": "null"},
                                },
                            },
                            {
                                "required": [plural],
                                "properties": {
                                    singular: {"type": "null"},
                                    plural: {
                                        "type": "array",
                                        "minItems": 1,
                                        "maxItems": limit,
                                        "uniqueItems": True,
                                    },
                                },
                            },
                        ],
                    }
                    for singular, plural, limit in (
                        ("dimension", "dimensions", 2),
                        ("measure", "measures", 1),
                    )
                ],
            },
        },
        {
            "if": {"properties": {"type": {"const": "histogram"}}, "required": ["type"]},
            "then": {
                "properties": {"measure": {"type": "null"}, "measures": {"maxItems": 0}},
                "oneOf": [
                    {"required": ["dimension"], "properties": {"dimension": {"type": "string"}}},
                    {
                        "required": ["dimensions"],
                        "properties": {
                            "dimensions": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 1,
                            }
                        },
                    },
                ],
            },
        },
        {
            "if": {"properties": {"type": {"const": "pie"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "dimensions": {"maxItems": 1},
                    "measures": {"maxItems": 1},
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["kpi", "gauge", "bullet"]}}},
                "required": ["type"],
            },
            "then": {"properties": {"thresholds": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"const": "gauge"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "dimension": {"type": "null"},
                    "dimensions": {"type": "null"},
                    "measures": {"maxItems": 0},
                    "thresholds": {
                        "properties": {
                            "limits": {"items": {"type": "number"}},
                            "icons": {"type": "null"},
                        }
                    },
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"const": "gauge"}}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "gauge_type": {"type": "null"},
                    "gauge_angle": {"type": "null"},
                    "gauge_min": {"type": "null"},
                    "gauge_max": {"type": "null"},
                    "gauge_min_expression": {"type": "null"},
                    "gauge_max_expression": {"type": "null"},
                    "gauge_orientation": {"type": "null"},
                    "gauge_show_details": {"type": "null"},
                    "gauge_value_mode": {"type": "null"},
                    "gauge_max_segments": {"type": "null"},
                }
            },
        },
        {
            "if": {"properties": {"type": {"const": "gauge"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "gauge_orientation": {"anyOf": [{"type": "null"}, {"type": "string"}]},
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": list(_REFERENCE_LINE_TYPES)}}},
                "required": ["type"],
            },
            "then": {"properties": {"reference_lines": {"type": "null"}}},
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["line", "bar", "combo"]}}},
                "required": ["type"],
            },
            "then": {"properties": {"dimension_reference_lines": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"const": "scatter"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "reference_lines": {
                        "anyOf": [
                            {"type": "null"},
                            {
                                "type": "array",
                                "items": {
                                    "required": ["axis"],
                                    "properties": {"axis": {"enum": ["x", "y"]}},
                                },
                            },
                        ]
                    }
                }
            },
        },
        {
            "if": {"properties": {"type": {"const": "combo"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "reference_lines": {
                        "anyOf": [
                            {"type": "null"},
                            {
                                "type": "array",
                                "items": {
                                    "properties": {"axis": {"enum": ["primary", "secondary", None]}}
                                },
                            },
                        ]
                    }
                }
            },
        },
        {
            "if": {
                "properties": {
                    "type": {"const": "combo"},
                    "reference_lines": {
                        "type": "array",
                        "contains": {
                            "properties": {"axis": {"const": "secondary"}},
                            "required": ["axis"],
                        },
                    },
                },
                "required": ["type", "reference_lines"],
            },
            "then": {
                "required": ["series"],
                "properties": {
                    "series": {
                        "type": "array",
                        "contains": {"properties": {"axis": {"const": 1}}, "required": ["axis"]},
                    }
                },
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": ["scatter", "combo"]}}},
                "required": ["type"],
            },
            "then": {
                "properties": {
                    "reference_lines": {
                        "anyOf": [
                            {"type": "null"},
                            {"type": "array", "items": {"properties": {"axis": {"type": "null"}}}},
                        ]
                    }
                }
            },
        },
        {
            "if": {
                "properties": {"type": {"not": {"enum": [*TABLE_OBJECT_TYPES, "pivot"]}}},
                "required": ["type"],
            },
            "then": {"properties": {"columns": {"type": "null"}}},
        },
        {
            "if": {"properties": {"type": {"const": "straight_table"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "columns": {
                        "additionalProperties": {"properties": {"width": {"type": "null"}}}
                    },
                    "row_dimensions": {"type": "null"},
                    "column_dimensions": {"type": "null"},
                },
                "allOf": [
                    {
                        "oneOf": [
                            {
                                "required": [singular],
                                "properties": {
                                    singular: {"type": "string"},
                                    plural: {"type": "null"},
                                },
                            },
                            {
                                "required": [plural],
                                "properties": {
                                    singular: {"type": "null"},
                                    plural: {"type": "array", "minItems": 1},
                                },
                            },
                        ]
                    }
                    for singular, plural in (("dimension", "dimensions"), ("measure", "measures"))
                ],
            },
        },
        {
            "if": {"properties": {"type": {"const": "pivot"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "columns": {
                        "anyOf": [
                            {"type": "null"},
                            {
                                "type": "object",
                                "additionalProperties": {
                                    "properties": {
                                        "width": {"type": "null"},
                                        "text_style_expression": {"type": "null"},
                                        "mini_chart": {"type": "null"},
                                        "link": {"type": "null"},
                                    }
                                },
                            },
                        ]
                    }
                }
            },
        },
    ]
    object_schema["allOf"].extend(
        [
            {
                "if": {"properties": {"type": {"const": "button"}}, "required": ["type"]},
                "then": {
                    "anyOf": [
                        {
                            "required": ["navigation"],
                            "properties": {"navigation": {"type": "object"}},
                        },
                        {
                            "required": ["button_actions"],
                            "properties": {"button_actions": {"type": "array", "minItems": 1}},
                        },
                    ]
                },
            },
            {
                "if": {
                    "required": ["button_actions"],
                    "properties": {
                        "button_actions": {
                            "type": "array",
                            "contains": {"$ref": "#/$defs/ReloadActionSpec"},
                        }
                    },
                },
                "then": {
                    "properties": {
                        "button_actions": {"maxItems": 1},
                        "navigation": {"not": {"$ref": "#/$defs/RelativeSheetNavigationSpec"}},
                    }
                },
            },
        ]
    )
    hidden_totals = (
        {"properties": {"show_totals": {"const": False}}, "required": ["show_totals"]},
        {
            "properties": {"table_totals_position": {"const": "none"}},
            "required": ["table_totals_position"],
        },
    )
    object_schema["allOf"].extend(
        [
            {
                "if": {
                    "properties": {"table_totals_position": {"type": "string"}},
                    "required": ["table_totals_position"],
                },
                "then": {"properties": {"show_totals": {"type": "null"}}},
            },
            {
                "if": {
                    "properties": {"table_totals_label_expression": {"type": "string"}},
                    "required": ["table_totals_label_expression"],
                },
                "then": {
                    "required": ["field_dependencies"],
                    "properties": {
                        "field_dependencies": {"type": "array"},
                        "table_totals_label": {"type": "null"},
                    },
                },
            },
            {
                "if": {"anyOf": list(hidden_totals)},
                "then": {
                    "properties": {
                        "table_totals_label": {"type": "null"},
                        "table_totals_label_expression": {"type": "null"},
                    }
                },
            },
        ]
    )
    # A table total mode is straight-table only and pointless when the totals row is
    # explicitly hidden; the parser refuses both, so the editor schema must too.
    for total_condition in (
        {"properties": {"type": {"const": "pivot"}}, "required": ["type"]},
        *hidden_totals,
    ):
        object_schema["allOf"].append(
            {
                "if": total_condition,
                "then": {
                    "properties": {
                        "columns": {"additionalProperties": {"not": {"required": ["total"]}}}
                    }
                },
            }
        )
    return schema
