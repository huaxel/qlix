"""Collect the Qlik expressions and variables a frontend specification declares.

An audit input, not a validator: every entry is an expression the Engine would
have to evaluate, paired with a stable, user-readable location, so a caller can
check them offline or hand them to an Engine ``CheckExpression`` pass. Nothing
here connects to Qlik and nothing is evaluated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .compiler import _measure_expression
from .spec import (
    FrontendSpec,
    KpiBackgroundExpressionSpec,
    MapAreaLayerSpec,
    MapLineLayerSpec,
    ObjectSpec,
    SetVariableActionSpec,
    ThresholdExpressionSpec,
)

_SIMPLE_VARIABLE_EXPANSION = re.compile(r"\$\(\s*#?\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)")


def simple_variable_expansions(expression: str) -> set[str]:
    """Return literal names in simple text or numeric dollar-sign expansions."""
    return set(_SIMPLE_VARIABLE_EXPANSION.findall(expression))


@dataclass(frozen=True)
class ExpressionUse:
    """One expression and a stable, user-readable spec location."""

    location: str
    expression: str


@dataclass(frozen=True)
class VariableUse:
    """One variable reference and a stable, user-readable spec location."""

    location: str
    name: str


def _engine_expression(expression: str) -> str:
    """Normalize editor-style leading equals for the Engine CheckExpression API."""
    return expression[1:] if expression.startswith("=") else expression


def _object_expressions(obj: ObjectSpec, prefix: str, *, authored: bool) -> list[ExpressionUse]:
    """Collect the expressions one object declares, in declaration order."""
    uses: list[ExpressionUse] = []
    if authored:
        # The Hub can store localization expansions in listbox child titles.
        # Check authored structure without treating such titles as Engine-only expressions.
        for key, options in (obj.listbox_options or {}).items():
            if options.title_expression is not None:
                uses.append(
                    ExpressionUse(
                        f"{prefix}.listbox_options.{key}.title_expression", options.title_expression
                    )
                )
    for index, layer in enumerate(obj.map_layers or []):
        if layer.sort_expression is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.map_layers[{index}].sort_expression",
                    _engine_expression(layer.sort_expression),
                )
            )
        if (
            isinstance(layer, (MapAreaLayerSpec, MapLineLayerSpec))
            and layer.geometry_expression is not None
        ):
            uses.append(
                ExpressionUse(
                    f"{prefix}.map_layers[{index}].geometry_expression.expression",
                    _engine_expression(layer.geometry_expression.expression),
                )
            )
        uses.extend(
            ExpressionUse(
                f"{prefix}.map_layers[{index}].{name}.expression",
                _engine_expression(measure.expression),
            )
            for name, measure in layer.styling_measures()
        )
    if obj.show_condition is not None:
        uses.append(
            ExpressionUse(
                f"{prefix}.show_condition", _engine_expression(obj.show_condition.expression)
            )
        )
    for key, condition in (obj.show_conditions or {}).items():
        uses.append(
            ExpressionUse(
                f"{prefix}.show_conditions.{key}.expression",
                _engine_expression(condition.expression),
            )
        )
    for index, tab in enumerate(obj.tabs or []):
        if tab.show_condition is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.tabs[{index}].show_condition",
                    _engine_expression(tab.show_condition.expression),
                )
            )
    for index, item in enumerate(obj.layout_items or []):
        if item.show_condition is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.layout_items[{index}].show_condition",
                    _engine_expression(item.show_condition.expression),
                )
            )
    for column_key, column in (obj.columns or {}).items():
        for attribute in (
            "background_expression",
            "text_expression",
            "text_style_expression",
            "show_condition",
        ):
            expression = getattr(column, attribute)
            if expression is not None:
                uses.append(
                    ExpressionUse(
                        f"{prefix}.columns.{column_key}.{attribute}",
                        _engine_expression(expression),
                    )
                )
        if column.link is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.columns.{column_key}.link.url_expression",
                    _engine_expression(column.link.url_expression),
                )
            )
            if column.link.label_expression is not None:
                uses.append(
                    ExpressionUse(
                        f"{prefix}.columns.{column_key}.link.label_expression",
                        _engine_expression(column.link.label_expression),
                    )
                )
    for attribute in (
        "title_expression",
        "subtitle_expression",
        "footnote_expression",
        "table_totals_label_expression",
        "others_label_expression",
        "cell_background_expression",
        "enable_condition",
        "gauge_min_expression",
        "gauge_max_expression",
    ):
        expression = getattr(obj, attribute)
        if expression is not None:
            uses.append(ExpressionUse(f"{prefix}.{attribute}", _engine_expression(expression)))
    if obj.boxplot is not None and obj.boxplot.elements is not None:
        uses.extend(
            ExpressionUse(
                f"{prefix}.boxplot.elements.{key}.expression",
                _engine_expression(element.expression),
            )
            for key, element in obj.boxplot.elements.configured()
        )
    if obj.color is not None and obj.color.expression is not None:
        uses.append(
            ExpressionUse(f"{prefix}.color.expression", _engine_expression(obj.color.expression))
        )
    if isinstance(obj.kpi_background, KpiBackgroundExpressionSpec):
        uses.append(
            ExpressionUse(
                f"{prefix}.kpi_background.expression",
                _engine_expression(obj.kpi_background.expression),
            )
        )
    for index, limit in enumerate(obj.thresholds.limits if obj.thresholds else []):
        if isinstance(limit, ThresholdExpressionSpec):
            uses.append(
                ExpressionUse(
                    f"{prefix}.thresholds.limits[{index}].expression",
                    _engine_expression(limit.expression),
                )
            )
    for index, line in enumerate(obj.reference_lines or []):
        if line.expression is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.reference_lines[{index}].expression",
                    _engine_expression(line.expression),
                )
            )
        if line.show_condition is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.reference_lines[{index}].show_condition",
                    _engine_expression(line.show_condition),
                )
            )
    for index, dimension_line in enumerate(obj.dimension_reference_lines or []):
        for name in ("expression", "text_expression", "show_condition"):
            expression = getattr(dimension_line, name)
            if expression is not None:
                uses.append(
                    ExpressionUse(
                        f"{prefix}.dimension_reference_lines[{index}].{name}",
                        _engine_expression(expression),
                    )
                )
    for key, criterion in (obj.pivot_sort_criterion or {}).items():
        if criterion.expression is not None:
            uses.append(
                ExpressionUse(
                    f"{prefix}.pivot_sort_criterion.{key}.expression",
                    _engine_expression(criterion.expression),
                )
            )
    if obj.tooltip is not None:
        uses.extend(
            ExpressionUse(f"{prefix}.tooltip.{name}", _engine_expression(expression))
            for name, expression, _dependencies in obj.tooltip.expressions()
        )
    if obj.calculation_condition is not None:
        uses.append(
            ExpressionUse(
                f"{prefix}.calculation_condition.expression",
                _engine_expression(obj.calculation_condition.expression),
            )
        )
        if obj.calculation_condition.message.startswith("="):
            uses.append(
                ExpressionUse(
                    f"{prefix}.calculation_condition.message",
                    _engine_expression(obj.calculation_condition.message),
                )
            )
    for index, action in enumerate(obj.button_actions or []):
        if isinstance(action, SetVariableActionSpec) and action.value.startswith("="):
            uses.append(
                ExpressionUse(
                    f"{prefix}.button_actions[{index}].value",
                    _engine_expression(action.value),
                )
            )
    return uses


def collect_expressions(spec: FrontendSpec, *, authored: bool = False) -> list[ExpressionUse]:
    """Collect expressions in declaration order, optionally before measure expansion."""
    uses: list[ExpressionUse] = []
    for key, dimension in spec.dimensions.items():
        if dimension.expression is not None:
            uses.append(
                ExpressionUse(
                    f"dimensions.{key}.expression", _engine_expression(dimension.expression)
                )
            )
        if dimension.label_expression is not None:
            uses.append(
                ExpressionUse(
                    f"dimensions.{key}.label_expression",
                    _engine_expression(dimension.label_expression),
                )
            )
    for key, measure in spec.measures.items():
        expression = measure.expression if authored else _measure_expression(measure, spec)
        uses.append(ExpressionUse(f"measures.{key}.expression", expression))
        if measure.label_expression is not None:
            uses.append(
                ExpressionUse(
                    f"measures.{key}.label_expression",
                    _engine_expression(measure.label_expression),
                )
            )
    for sheet_key, sheet in spec.sheets.items():
        for attribute in ("title_expression", "description_expression", "show_condition"):
            expression = getattr(sheet, attribute)
            if expression is not None:
                uses.append(
                    ExpressionUse(f"sheets.{sheet_key}.{attribute}", _engine_expression(expression))
                )
        for object_key, obj in sheet.resolved_objects():
            uses.extend(
                _object_expressions(
                    obj, f"sheets.{sheet_key}.objects.{object_key}", authored=authored
                )
            )
    return uses


def collect_variables(spec: FrontendSpec) -> list[VariableUse]:
    """Collect variables referenced by typed features and simple dollar expansions."""
    uses: list[VariableUse] = []
    for kind, entities in (("dimensions", spec.dimensions), ("measures", spec.measures)):
        for key, entity in entities.items():
            uses.extend(
                VariableUse(f"{kind}.{key}.variable_dependencies", name)
                for name in entity.variable_dependencies or []
            )
    if spec.selection_policy is not None:
        policy = spec.selection_policy
        uses.append(
            VariableUse(
                "selection_policy.latest_complete_variable", policy.latest_complete_variable
            )
        )
        if policy.scope_variable is not None:
            uses.append(VariableUse("selection_policy.scope_variable", policy.scope_variable))
    for sheet_key, sheet in spec.sheets.items():
        uses.extend(
            VariableUse(f"sheets.{sheet_key}.variable_dependencies", name)
            for name in sheet.variable_dependencies or []
        )
        for object_key, obj in sheet.resolved_objects():
            prefix = f"sheets.{sheet_key}.objects.{object_key}"
            uses.extend(
                VariableUse(f"{prefix}.variable_dependencies", name)
                for name in obj.variable_dependencies or []
            )
            if obj.variable_name is not None:
                uses.append(VariableUse(f"{prefix}.variable_name", obj.variable_name))
            if (
                obj.calculation_condition is not None
                and not obj.calculation_condition.message.startswith("=")
            ):
                uses.extend(
                    VariableUse(f"{prefix}.calculation_condition.message", name)
                    for name in sorted(
                        simple_variable_expansions(obj.calculation_condition.message)
                    )
                )
            for index, action in enumerate(obj.button_actions or []):
                if isinstance(action, SetVariableActionSpec):
                    uses.append(
                        VariableUse(f"{prefix}.button_actions[{index}].variable", action.variable)
                    )
                    if not action.value.startswith("="):
                        uses.extend(
                            VariableUse(f"{prefix}.button_actions[{index}].value", name)
                            for name in sorted(simple_variable_expansions(action.value))
                        )
    for expression_use in collect_expressions(spec):
        for name in sorted(simple_variable_expansions(expression_use.expression)):
            uses.append(VariableUse(expression_use.location, name))
    return uses
