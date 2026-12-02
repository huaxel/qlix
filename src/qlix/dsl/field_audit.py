"""Offline checks for declared Qlik field dependencies."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .spec import (
    _MAP_LINE_ENDPOINT_FIELDS,
    ClearFieldActionSpec,
    FieldSearchActionSpec,
    FieldSelectionActionSpec,
    FrontendSpec,
    KpiBackgroundExpressionSpec,
    MapAreaLayerSpec,
    MapLineLayerSpec,
    MapPointLayerSpec,
    ObjectSpec,
    SelectValuesActionSpec,
    ThresholdExpressionSpec,
)

SELECTION_ACTION_SPECS = (
    ClearFieldActionSpec,
    FieldSearchActionSpec,
    FieldSelectionActionSpec,
    SelectValuesActionSpec,
)


@dataclass(frozen=True)
class FieldUse:
    """One declared field reference and its stable specification location."""

    location: str
    name: str


def measure_dependencies(spec: FrontendSpec, key: str) -> list[str] | None:
    """Return the fields one measure declares as dependencies."""
    return spec.measures[key].field_dependencies


def _condition_dependencies(condition: object, location: str) -> list[FieldUse]:
    """Collect the dependencies of one nested show condition, keeping its path visible."""
    dependencies = getattr(condition, "field_dependencies", []) or []
    return [
        FieldUse(f"{location}.field_dependencies[{index}]", name)
        for index, name in enumerate(dependencies)
    ]


def _map_field_bindings(obj: ObjectSpec) -> Iterable[tuple[str, str]]:
    for index, layer in enumerate(obj.map_layers or []):
        prefix = f"map_layers[{index}]"
        yield f"{prefix}.location_field", layer.location_field
        for index, field in enumerate(layer.sort_field_dependencies or []):
            yield f"{prefix}.sort_field_dependencies[{index}]", field
        for name, measure in layer.styling_measures():
            for index, field in enumerate(measure.field_dependencies):
                yield f"{prefix}.{name}.field_dependencies[{index}]", field
        if isinstance(layer, MapPointLayerSpec):
            yield f"{prefix}.latitude_field", layer.latitude_field
            yield f"{prefix}.longitude_field", layer.longitude_field
        elif isinstance(layer, (MapAreaLayerSpec, MapLineLayerSpec)):
            if layer.geometry_expression is not None:
                for index, field in enumerate(layer.geometry_expression.field_dependencies):
                    yield f"{prefix}.geometry_expression.field_dependencies[{index}]", field
            elif layer.geometry_field is not None:
                yield f"{prefix}.geometry_field", layer.geometry_field
            elif isinstance(layer, MapLineLayerSpec):
                for name in _MAP_LINE_ENDPOINT_FIELDS:
                    yield f"{prefix}.{name}", getattr(layer, name)


def collect_fields(spec: FrontendSpec) -> list[FieldUse]:
    """Collect direct dimensions, declared dependencies, and selection targets by location.

    ``audit_field_inventory`` answers "is every dependency satisfied"; this answers
    "where does each dependency come from", which is what an author needs when a report
    names a missing field. Measure expressions stay opaque: an expression's fields are
    declared, never inferred.
    """
    uses: list[FieldUse] = []
    for key, dimension in spec.dimensions.items():
        for group_name, levels in (
            ("drill_down", dimension.drill_down),
            ("cyclic", dimension.cyclic),
        ):
            for index, level in enumerate(levels or []):
                uses.append(FieldUse(f"dimensions.{key}.{group_name}[{index}].field", level.field))
        if dimension.field is not None:
            uses.append(FieldUse(f"dimensions.{key}.field", dimension.field))
        for index, name in enumerate(dimension.field_dependencies or []):
            uses.append(FieldUse(f"dimensions.{key}.field_dependencies[{index}]", name))
    for key in spec.measures:
        for index, name in enumerate(measure_dependencies(spec, key) or []):
            uses.append(FieldUse(f"measures.{key}.field_dependencies[{index}]", name))
    for sheet_key, sheet in spec.sheets.items():
        for index, name in enumerate(sheet.field_dependencies or []):
            uses.append(FieldUse(f"sheets.{sheet_key}.field_dependencies[{index}]", name))
        for object_key, obj in sheet.resolved_objects():
            prefix = f"sheets.{sheet_key}.objects.{object_key}"
            uses.extend(
                FieldUse(f"{prefix}.{path}", name) for path, name in _map_field_bindings(obj)
            )
            if obj.date_field is not None:
                uses.append(FieldUse(f"{prefix}.date_field", obj.date_field))
            for index, name in enumerate(obj.field_dependencies or []):
                uses.append(FieldUse(f"{prefix}.field_dependencies[{index}]", name))
            if obj.show_condition is not None:
                uses.extend(_condition_dependencies(obj.show_condition, f"{prefix}.show_condition"))
            for key, condition in (obj.show_conditions or {}).items():
                uses.extend(_condition_dependencies(condition, f"{prefix}.show_conditions.{key}"))
            if isinstance(obj.kpi_background, KpiBackgroundExpressionSpec):
                for index, name in enumerate(obj.kpi_background.field_dependencies):
                    uses.append(
                        FieldUse(f"{prefix}.kpi_background.field_dependencies[{index}]", name)
                    )
            for limit_index, limit in enumerate(obj.thresholds.limits if obj.thresholds else []):
                if isinstance(limit, ThresholdExpressionSpec):
                    for index, name in enumerate(limit.field_dependencies):
                        uses.append(
                            FieldUse(
                                f"{prefix}.thresholds.limits[{limit_index}]"
                                f".field_dependencies[{index}]",
                                name,
                            )
                        )
            for kind in ("reference_lines", "dimension_reference_lines"):
                for line_index, line in enumerate(getattr(obj, kind) or []):
                    for index, name in enumerate(line.field_dependencies or []):
                        uses.append(
                            FieldUse(
                                f"{prefix}.{kind}[{line_index}].field_dependencies[{index}]",
                                name,
                            )
                        )
            if obj.tooltip is not None:
                for location, _expression, dependencies in obj.tooltip.expressions():
                    for index, name in enumerate(dependencies):
                        uses.append(
                            FieldUse(
                                f"{prefix}.tooltip.{location}.field_dependencies[{index}]", name
                            )
                        )
            for tab_index, tab in enumerate(obj.tabs or []):
                if tab.show_condition is not None:
                    uses.extend(
                        _condition_dependencies(
                            tab.show_condition, f"{prefix}.tabs[{tab_index}].show_condition"
                        )
                    )
            for item_index, item in enumerate(obj.layout_items or []):
                if item.show_condition is not None:
                    uses.extend(
                        _condition_dependencies(
                            item.show_condition,
                            f"{prefix}.layout_items[{item_index}].show_condition",
                        )
                    )
            for column_key, column in (obj.columns or {}).items():
                for index, name in enumerate(column.field_dependencies or []):
                    uses.append(
                        FieldUse(f"{prefix}.columns.{column_key}.field_dependencies[{index}]", name)
                    )
                if column.mini_chart is not None:
                    uses.append(
                        FieldUse(
                            f"{prefix}.columns.{column_key}.mini_chart.dimension_field",
                            column.mini_chart.dimension_field,
                        )
                    )
                if column.link is not None:
                    for index, name in enumerate(column.link.field_dependencies):
                        uses.append(
                            FieldUse(
                                f"{prefix}.columns.{column_key}.link.field_dependencies[{index}]",
                                name,
                            )
                        )
            for index, action in enumerate(obj.button_actions or []):
                if isinstance(action, SELECTION_ACTION_SPECS):
                    uses.append(FieldUse(f"{prefix}.button_actions[{index}].field", action.field))
    return uses


@dataclass(frozen=True)
class SheetFieldGap:
    """Missing field dependencies directly used by objects on one sheet."""

    sheet_key: str
    title: str
    affected_objects: tuple[str, ...]
    missing_fields: tuple[str, ...]
    total_objects: int


@dataclass(frozen=True)
class FieldInventoryReport:
    """Comparison between a frontend specification and an external field inventory."""

    missing_fields: tuple[str, ...]
    measures_without_dependencies: tuple[str, ...]
    dimensions_without_dependencies: tuple[str, ...]
    sheet_gaps: tuple[SheetFieldGap, ...]
    unreferenced_missing_fields: tuple[str, ...]
    measures_without_unit: tuple[str, ...]
    measures_without_grain: tuple[str, ...]
    dimensions_without_semantic_role: tuple[str, ...]

    @property
    def is_complete(self) -> bool:
        """Whether every spec dependency is declared and available."""
        return (
            not self.missing_fields
            and not self.measures_without_dependencies
            and not self.dimensions_without_dependencies
        )

    @property
    def semantic_contract_complete(self) -> bool:
        return not (
            self.measures_without_unit
            or self.measures_without_grain
            or self.dimensions_without_semantic_role
        )


def _declared_object_fields(obj: ObjectSpec) -> set[str]:
    """Fields declared on the object itself, outside its dimensions and measures.

    Show conditions, expression KPI backgrounds and threshold limits, reference-line
    show conditions, container tab and layout-item conditions, table-column expressions,
    mini-chart dimension fields, and table-link dependencies name their fields explicitly.
    Measure expressions stay opaque.
    """
    declared = {name for _, name in _map_field_bindings(obj)}
    if obj.date_field is not None:
        declared.add(obj.date_field)
    declared.update(obj.field_dependencies or [])
    for condition in (obj.show_conditions or {}).values():
        declared.update(condition.field_dependencies)
    if obj.show_condition is not None:
        declared.update(obj.show_condition.field_dependencies)
    if isinstance(obj.kpi_background, KpiBackgroundExpressionSpec):
        declared.update(obj.kpi_background.field_dependencies)
    if obj.thresholds is not None:
        for limit in obj.thresholds.limits:
            if isinstance(limit, ThresholdExpressionSpec):
                declared.update(limit.field_dependencies)
    for measure_line in obj.reference_lines or []:
        declared.update(measure_line.field_dependencies or [])
    for dimension_line in obj.dimension_reference_lines or []:
        declared.update(dimension_line.field_dependencies or [])
    for _name, _expression, dependencies in obj.tooltip.expressions() if obj.tooltip else []:
        declared.update(dependencies)
    for tab in obj.tabs or []:
        if tab.show_condition is not None:
            declared.update(tab.show_condition.field_dependencies)
    for item in obj.layout_items or []:
        if item.show_condition is not None:
            declared.update(item.show_condition.field_dependencies)
    for action in obj.button_actions or []:
        if isinstance(action, SELECTION_ACTION_SPECS):
            declared.add(action.field)
    for column in (obj.columns or {}).values():
        declared.update(column.field_dependencies or [])
        if column.mini_chart is not None:
            declared.add(column.mini_chart.dimension_field)
        if column.link is not None:
            declared.update(column.link.field_dependencies)
    return declared


def audit_field_inventory(
    spec: FrontendSpec, available_fields: Iterable[str]
) -> FieldInventoryReport:
    """Check dimension fields and declared measure dependencies against an inventory.

    Measure expressions are intentionally opaque to the compiler. The audit therefore
    requires each measure to declare ``field_dependencies`` before it can claim full
    inventory coverage.
    """
    available = set(available_fields)
    required: set[str] = set()
    dimensions_without_dependencies: list[str] = []
    for key, dimension in spec.dimensions.items():
        if dimension.expression is None:
            # Field-backed and grouped dimensions name their fields literally, one
            # entry per drill-down or cyclic level.
            required.update(dimension.q_field_defs)
        elif dimension.field_dependencies is None:
            dimensions_without_dependencies.append(key)
        else:
            required.update(dimension.field_dependencies)
    undeclared: list[str] = []
    for key, measure in spec.measures.items():
        if measure.field_dependencies is None:
            undeclared.append(key)
        else:
            required.update(measure.field_dependencies)
    # Dependencies declared on the object itself enter the required set ahead of
    # the sheet walk. Dimensions and measures are already collected above.
    for sheet in spec.sheets.values():
        required.update(sheet.field_dependencies or [])
        for _, obj in sheet.resolved_objects():
            required.update(_declared_object_fields(obj))
    missing_fields = required - available
    sheet_gaps = []
    referenced_fields: set[str] = set()
    for sheet_key, sheet in spec.sheets.items():
        affected_objects = []
        sheet_missing: set[str] = set()
        for object_key, obj in sheet.resolved_objects():
            object_fields: set[str] = set()
            for dimension_key in obj.resolved_dimensions():
                dimension = spec.dimensions[dimension_key]
                if dimension.expression is None:
                    object_fields.update(dimension.q_field_defs)
                else:
                    object_fields.update(dimension.field_dependencies or [])
            measure_keys = set(obj.resolved_measures())
            if obj.sort_by_measure is not None:
                measure_keys.add(obj.sort_by_measure)
            for measure_key in measure_keys:
                measure = spec.measures[measure_key]
                object_fields.update(measure.field_dependencies or [])
            object_fields.update(_declared_object_fields(obj))
            referenced_fields.update(object_fields)
            object_missing = object_fields & missing_fields
            if object_missing:
                affected_objects.append(object_key)
                sheet_missing.update(object_missing)
        if affected_objects:
            sheet_gaps.append(
                SheetFieldGap(
                    sheet_key=sheet_key,
                    title=sheet.title,
                    affected_objects=tuple(sorted(affected_objects)),
                    missing_fields=tuple(sorted(sheet_missing)),
                    total_objects=len(sheet.objects),
                )
            )
    return FieldInventoryReport(
        missing_fields=tuple(sorted(missing_fields)),
        measures_without_dependencies=tuple(sorted(undeclared)),
        dimensions_without_dependencies=tuple(sorted(dimensions_without_dependencies)),
        sheet_gaps=tuple(sheet_gaps),
        unreferenced_missing_fields=tuple(sorted(missing_fields - referenced_fields)),
        measures_without_unit=tuple(
            sorted(key for key, measure in spec.measures.items() if measure.unit is None)
        ),
        measures_without_grain=tuple(
            sorted(key for key, measure in spec.measures.items() if measure.grain is None)
        ),
        dimensions_without_semantic_role=tuple(
            sorted(
                key for key, dimension in spec.dimensions.items() if dimension.semantic_role is None
            )
        ),
    )
