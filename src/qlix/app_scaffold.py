"""Best-effort offline scaffold from a saved app export; not a backup.

The input is the JSON artifact written by ``qlix app export``. The output is a
starter DSL frontend YAML that the offline compiler accepts, so an existing app
can be brought under Git management and then fed into ``qlix app adopt``.

This conversion is not lossless and is not a backup. Every declared object ID is
replaced by a logical DSL key, layout may be synthesized, and anything the
compiler cannot express is surfaced as a ``TODO`` comment plus an ``unsupported``
entry in the JSON report. Nothing here connects to Qlik: no Engine call, no
broker, no credential, and no write to the app.
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from pathlib import Path
from typing import Any

from .artifacts import durable_bytes
from .dsl.compiler import FORMAT_MAP, compile_spec
from .dsl.planner import _parent, _snapshot_index, _target_index, matches_declared
from .dsl.spec import QlikSpecError, parse_spec, validate_identifier

#: Report schema, independent of the export's own ``schemaVersion``.
REPORT_SCHEMA_VERSION = 1
EXPORT_KIND = "qlix/frontend-export"
EXPORT_SCHEMA_VERSION = 1

#: Engine visualization type -> DSL object type. Only shapes this scaffold can
#: reproduce from a hypercube are listed; everything else is reported, not guessed.
_SUPPORTED_TYPES = {
    "barchart": "bar",
    "linechart": "line",
    "piechart": "pie",
    "kpi": "kpi",
    "table": "table",
}

#: Bar grouping as stored by the compiler/native client -> DSL grouping preset.
_BAR_GROUPING = {"grouped": "grouped", "stacked": "stacked", "percentStacked": "percent"}

#: Reverse of the compiler's preset table, so a stored number format that came
#: from a DSL measure round-trips to its preset instead of a placeholder.
_FORMAT_PRESETS = {
    (spec["qType"], spec["qnDec"], spec["qFmt"]): name for name, spec in FORMAT_MAP.items()
}

_DEFAULT_FORMAT = "decimal"
_IDENTIFIER_CLEAN = re.compile(r"[^A-Za-z0-9_-]+")
_REPEATED_UNDERSCORE = re.compile(r"_{2,}")


class _Skip(Exception):
    """One object cannot be converted faithfully and must be reported instead."""


def _text(value: Any) -> str | None:
    """Return a trimmed single-line string, or ``None`` when there is no text."""
    if not isinstance(value, str):
        return None
    collapsed = " ".join(value.split())
    return collapsed or None


def _mapping(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Export is malformed: {what} is not an object.")
    return value


def _listing(value: Any, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Export is malformed: {what} is not an array.")
    return value


def _slug(hint: str) -> str:
    """Reduce a label or field name to the identifier characters the DSL allows."""
    cleaned = _IDENTIFIER_CLEAN.sub("_", hint.strip())
    cleaned = _REPEATED_UNDERSCORE.sub("_", cleaned).strip("_-")
    return cleaned[:48]


def _key(prefix: str, hint: str, used: dict[str, Any]) -> str:
    """Derive a stable, unique DSL logical key.

    ``prefix`` guarantees a leading letter, so a derived key can never look like
    a live Qlik UUID, and it keeps dimension, measure and sheet keyspaces apart.
    """
    base = f"{prefix}_{_slug(hint)}" if _slug(hint) else prefix
    candidate, attempt = base, 2
    while candidate in used:
        candidate, attempt = f"{base}_{attempt}", attempt + 1
    return candidate


def _format_preset(number_format: Any) -> str:
    """Map a stored Qlik number format to a DSL preset, or fall back to decimal."""
    if not isinstance(number_format, dict):
        return _DEFAULT_FORMAT
    preset = _FORMAT_PRESETS.get(
        (number_format.get("qType"), number_format.get("qnDec"), number_format.get("qFmt"))
    )
    return preset if preset is not None else _DEFAULT_FORMAT


def _scalar(value: Any) -> str:
    """Emit one YAML scalar; strings use JSON quoting, which is valid YAML."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _flow(values: list[Any]) -> str:
    return "[" + ", ".join(_scalar(value) for value in values) + "]"


def _comment(text: str) -> str:
    return " ".join(str(text).split())


class _Scaffold:
    """Convert one export bundle into DSL YAML text plus a report."""

    def __init__(self, app_id: str, existing_app: str | None) -> None:
        self.app_id = app_id
        self.preserve_ids = existing_app is not None
        self.app_name = (
            validate_identifier(existing_app, "existing logical app name")
            if existing_app is not None
            else "app_" + app_id.replace("-", "")[:8].lower()
        )
        self.dimensions: dict[str, dict[str, Any]] = {}
        self.measures: dict[str, dict[str, Any]] = {}
        self.sheets: dict[str, dict[str, Any]] = {}
        self.unsupported: list[dict[str, Any]] = []
        self._master_dimensions: dict[str, str] = {}
        self._master_measures: dict[str, str] = {}
        # Declarations are also indexed by their content, so a chart-level field or
        # expression that an existing entry already describes reuses that entry
        # instead of duplicating a second, identical master item.
        self._declared_dimensions: dict[tuple[str, str], str] = {}
        self._declared_measures: dict[tuple[str, str], str] = {}
        self.inline_masters = False
        self.synthesized_layout = False
        self.defaulted_formats = False

    def _object_key(
        self,
        prefix: str,
        hint: str,
        used: dict[str, Any],
        engine_id: str,
        *,
        parent_id: str | None = None,
    ) -> str:
        if not self.preserve_ids:
            return _key(prefix, hint, used)
        id_prefix = f"{parent_id or self.app_name}__{prefix}__"
        if not engine_id.startswith(id_prefix):
            raise ValueError(f"Existing {prefix} ID is outside the expected qlix namespace.")
        key = validate_identifier(engine_id[len(id_prefix) :], f"existing {prefix} key")
        if key in used:
            raise ValueError(f"Duplicate existing {prefix} ID in export.")
        return key

    # -- reporting ---------------------------------------------------------

    def _unsupported(
        self, object_id: Any, object_type: Any, title: Any, reason: str
    ) -> dict[str, Any]:
        entry = {
            "objectId": object_id if isinstance(object_id, str) else None,
            "objectType": object_type if isinstance(object_type, str) else None,
            "title": title if isinstance(title, str) else None,
            "reason": reason,
        }
        self.unsupported.append(entry)
        return entry

    def _report_children(self, item: Any, reason: str) -> None:
        """Record descendants that have no entry in the scaffold."""
        if not isinstance(item, dict):
            return
        for child in _listing(item.get("children"), "nested children"):
            if not isinstance(child, dict):
                continue
            child_props = child.get("properties")
            meta = child_props.get("qMetaDef") if isinstance(child_props, dict) else None
            title = None
            if isinstance(child_props, dict):
                title = _text(child_props.get("title")) or (
                    _text(meta.get("title")) if isinstance(meta, dict) else None
                )
            engine_type = None
            if isinstance(child_props, dict) and isinstance(child_props.get("qInfo"), dict):
                engine_type = child_props["qInfo"].get("qType")
            self._unsupported(
                child.get("id"),
                engine_type or child.get("type"),
                title,
                reason,
            )
            self._report_children(child, reason)

    # -- master library ----------------------------------------------------

    def _library(self, bundle: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize the export's master inventory into id/type/properties entries."""
        entries: list[dict[str, Any]] = []
        library = bundle.get("library")
        masters = library.get("masters") if isinstance(library, dict) else None
        if isinstance(masters, dict):
            for key in sorted(masters, key=str):
                item = masters[key]
                if not isinstance(item, dict):
                    raise ValueError(f"Export is malformed: master {key!r} is not an object.")
                entries.append(
                    {"id": key, "type": item.get("type"), "properties": item.get("properties")}
                )
            return entries
        for raw in _listing(snapshot.get("libraryObjects"), "snapshot.libraryObjects"):
            item = _mapping(raw, "snapshot.libraryObjects entry")
            entries.append(
                {
                    "id": item.get("id"),
                    "type": item.get("type"),
                    "properties": item.get("properties"),
                }
            )
        return entries

    def _convert_masters(self, bundle: dict[str, Any], snapshot: dict[str, Any]) -> None:
        for entry in self._library(bundle, snapshot):
            master_id = entry["id"]
            if not isinstance(master_id, str) or not master_id:
                raise ValueError("Export is malformed: master entry has no id.")
            props = entry["properties"]
            if not isinstance(props, dict):
                raise ValueError(f"Export is malformed: master {master_id} has no properties.")
            meta = props.get("qMetaDef")
            title = _text(meta.get("title")) if isinstance(meta, dict) else None
            try:
                if entry["type"] == "dimension":
                    self._convert_dimension(master_id, props, title)
                elif entry["type"] == "measure":
                    self._convert_measure(master_id, props, title)
                elif entry["type"] == "masterobject":
                    raise _Skip("master visualization templates are not converted")
                else:
                    raise _Skip(f"master item type {entry['type']!r} is not converted")
            except _Skip as exc:
                self._unsupported(master_id, entry["type"], title, str(exc))

    def _convert_dimension(self, master_id: str, props: dict[str, Any], title: str | None) -> None:
        definition = props.get("qDim")
        if not isinstance(definition, dict):
            raise _Skip("master dimension has no qDim definition")
        grouping = definition.get("qGrouping", "N")
        if grouping not in (None, "N"):
            raise _Skip(
                f"master dimension grouping {grouping!r} (drill-down/cyclic) is not converted"
            )
        fields = definition.get("qFieldDefs")
        if (
            not isinstance(fields, list)
            or len(fields) != 1
            or not isinstance(fields[0], str)
            or not fields[0].strip()
        ):
            raise _Skip("master dimension does not declare exactly one field")
        field = fields[0]
        if field.startswith("="):
            raise _Skip("calculated master dimensions are not converted")
        labels = definition.get("qFieldLabels")
        declared = labels[0] if isinstance(labels, list) and labels else None
        label = _text(declared) or title or field
        key = self._object_key("dim", label, self.dimensions, master_id)
        entry: dict[str, Any] = {"field": field, "label": label}
        meta = props.get("qMetaDef")
        if isinstance(meta, dict):
            description = _text(meta.get("description"))
            if description:
                entry["description"] = description
        self.dimensions[key] = entry
        self._master_dimensions[master_id] = key
        self._declared_dimensions[(field, label)] = key

    def _convert_measure(self, master_id: str, props: dict[str, Any], title: str | None) -> None:
        definition = props.get("qMeasure")
        if not isinstance(definition, dict):
            raise _Skip("master measure has no qMeasure definition")
        expression = definition.get("qDef")
        if not isinstance(expression, str) or not expression.strip():
            raise _Skip("master measure does not declare an expression")
        label = _text(definition.get("qLabel")) or title or f"Measure {len(self.measures) + 1}"
        key = self._object_key("meas", label, self.measures, master_id)
        entry: dict[str, Any] = {
            "expression": expression,
            "label": label,
            "format": _format_preset(definition.get("qNumFormat")),
        }
        if entry["format"] == _DEFAULT_FORMAT and isinstance(definition.get("qNumFormat"), dict):
            self.defaulted_formats = True
        meta = props.get("qMetaDef")
        if isinstance(meta, dict):
            description = _text(meta.get("description"))
            if description:
                entry["description"] = description
        self.measures[key] = entry
        self._master_measures[master_id] = key
        self._declared_measures[(expression, label)] = key

    # -- chart dimensions and measures -------------------------------------

    def _dimension_ref(self, entry: Any) -> str:
        if not isinstance(entry, dict):
            raise _Skip("chart dimension entry is not an object")
        master_id = entry.get("qLibraryId")
        if isinstance(master_id, str) and master_id:
            key = self._master_dimensions.get(master_id)
            if key is None:
                raise _Skip(f"references master dimension {master_id} that is not converted")
            return key
        definition = entry.get("qDef")
        if not isinstance(definition, dict):
            raise _Skip("chart dimension has no qDef")
        grouping = definition.get("qGrouping", "N")
        if grouping not in (None, "N"):
            raise _Skip("drill-down and cyclic chart dimensions are not converted")
        fields = definition.get("qFieldDefs")
        if (
            not isinstance(fields, list)
            or len(fields) != 1
            or not isinstance(fields[0], str)
            or not fields[0].strip()
        ):
            raise _Skip("chart dimension is not a single plain field")
        field = fields[0]
        if field.startswith("="):
            raise _Skip("calculated chart dimensions are not converted")
        labels = definition.get("qFieldLabels")
        declared = labels[0] if isinstance(labels, list) and labels else None
        label = _text(declared) or field
        known = self._declared_dimensions.get((field, label))
        if known is not None:
            return known
        key = _key("dim", label, self.dimensions)
        self.dimensions[key] = {"field": field, "label": label}
        self._declared_dimensions[(field, label)] = key
        self.inline_masters = True
        return key

    def _measure_ref(self, entry: Any) -> str:
        if not isinstance(entry, dict):
            raise _Skip("chart measure entry is not an object")
        master_id = entry.get("qLibraryId")
        if isinstance(master_id, str) and master_id:
            key = self._master_measures.get(master_id)
            if key is None:
                raise _Skip(f"references master measure {master_id} that is not converted")
            return key
        definition = entry.get("qDef")
        if not isinstance(definition, dict):
            raise _Skip("chart measure has no qDef")
        expression = definition.get("qDef")
        if not isinstance(expression, str) or not expression.strip():
            raise _Skip("chart measure does not declare an expression")
        label = _text(definition.get("qLabel")) or f"Measure {len(self.measures) + 1}"
        known = self._declared_measures.get((expression, label))
        if known is not None:
            return known
        key = _key("meas", label, self.measures)
        number_format = definition.get("qNumFormat")
        if number_format is None and isinstance(definition.get("quarantine"), dict):
            number_format = definition["quarantine"].get("qNumFormat")
        preset = _format_preset(number_format)
        if preset == _DEFAULT_FORMAT and number_format is not None:
            self.defaulted_formats = True
        self.measures[key] = {"expression": expression, "label": label, "format": preset}
        self._declared_measures[(expression, label)] = key
        self.inline_masters = True
        return key

    # -- chart objects -----------------------------------------------------

    def _object(self, item: Any, cells: dict[str, dict[str, Any]]) -> dict[str, Any]:
        # Resolving inline dimensions/measures appends declarations and lookup
        # entries. Keep them only if the resulting chart is retained.
        inventories: tuple[dict[Any, Any], ...] = (
            self.dimensions,
            self.measures,
            self._declared_dimensions,
            self._declared_measures,
        )
        counts = tuple(len(registry) for registry in inventories)
        inline_masters, defaulted_formats = self.inline_masters, self.defaulted_formats
        try:
            return self._convert_object(item, cells)
        except _Skip:
            for registry, count in zip(inventories, counts, strict=True):
                while len(registry) > count:
                    registry.popitem()
            self.inline_masters, self.defaulted_formats = inline_masters, defaulted_formats
            raise

    def _convert_object(self, item: Any, cells: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise _Skip("visualization entry is not an object")
        object_id = item.get("id")
        props = item.get("properties")
        if not isinstance(object_id, str) or not object_id:
            raise ValueError("Export is malformed: visualization has no id.")
        if not isinstance(props, dict):
            raise ValueError(f"Export is malformed: visualization {object_id} has no properties.")
        info = props.get("qInfo")
        if not isinstance(info, dict) or info.get("qId") != object_id:
            raise ValueError(f"Export is malformed: visualization {object_id} has no qInfo.")
        engine_type = info.get("qType")
        meta = props.get("qMetaDef")
        title = _text(props.get("title")) or (
            _text(meta.get("title")) if isinstance(meta, dict) else None
        )
        if _listing(item.get("children"), "nested children"):
            raise _Skip("objects with nested child objects are not converted")
        dsl_type = _SUPPORTED_TYPES.get(engine_type) if isinstance(engine_type, str) else None
        if dsl_type is None:
            raise _Skip(f"visualization type {engine_type!r} is not converted")
        cube = props.get("qHyperCubeDef")
        if not isinstance(cube, dict):
            raise _Skip("visualization has no hypercube definition")
        dimensions = [
            self._dimension_ref(raw) for raw in _listing(cube.get("qDimensions"), "qDimensions")
        ]
        measures = [self._measure_ref(raw) for raw in _listing(cube.get("qMeasures"), "qMeasures")]
        self._require_shape(dsl_type, dimensions, measures)
        result: dict[str, Any] = {
            "id": object_id,
            "engineType": engine_type,
            "type": dsl_type,
            "title": title,
            "dimensions": dimensions,
            "measures": measures,
        }
        if dsl_type == "bar":
            grouping = self._bar_grouping(props)
            # Stacking a single series renders like a grouped bar, and the compiler
            # refuses that shape, so the sub-type is dropped rather than invented.
            if grouping is not None and len(measures) >= 2:
                result["grouping"] = grouping
        cell = cells.get(object_id)
        if cell is not None:
            result["cell"] = cell
        return result

    @staticmethod
    def _bar_grouping(props: dict[str, Any]) -> str | None:
        declared = props.get("barGrouping")
        raw = declared.get("grouping") if isinstance(declared, dict) else None
        if isinstance(raw, str) and raw in _BAR_GROUPING:
            return _BAR_GROUPING[raw]
        cube = props.get("qHyperCubeDef")
        if isinstance(cube, dict) and cube.get("qMode") == "S":
            return "stacked"
        return None

    @staticmethod
    def _require_shape(dsl_type: str, dimensions: list[str], measures: list[str]) -> None:
        """Refuse shapes the compiler rejects, so a TODO replaces a broken entry."""
        if dsl_type == "kpi":
            if dimensions or len(measures) != 1:
                raise _Skip(
                    f"KPI shape ({len(dimensions)} dimensions, {len(measures)} measures) "
                    "is not representable"
                )
        elif dsl_type == "bar":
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
        elif dsl_type == "pie":
            if len(dimensions) != 1 or len(measures) != 1:
                raise _Skip(
                    f"pie chart shape ({len(dimensions)} dimensions, {len(measures)} measures) "
                    "is not representable"
                )
        elif dsl_type == "table" and (not dimensions or not measures):
            raise _Skip(
                f"table shape ({len(dimensions)} dimensions, {len(measures)} measures) "
                "is not representable"
            )

    # -- sheets ------------------------------------------------------------

    @staticmethod
    def _grid(props: dict[str, Any]) -> list[int]:
        columns, rows = props.get("columns"), props.get("rows")
        if (
            isinstance(columns, int)
            and isinstance(rows, int)
            and not isinstance(columns, bool)
            and not isinstance(rows, bool)
            and 1 <= columns <= 1000
            and 1 <= rows <= 1000
        ):
            return [columns, rows]
        return [24, 12]

    @staticmethod
    def _cell_layout(cell: Any, grid: list[int]) -> list[int] | None:
        """Return ``[col, row, width, height]`` for one exported sheet cell."""
        if not isinstance(cell, dict):
            return None
        col, row = cell.get("col"), cell.get("row")
        width, height = cell.get("colspan"), cell.get("rowspan")
        if any(
            not isinstance(value, int) or isinstance(value, bool)
            for value in (col, row, width, height)
        ):
            return None
        assert isinstance(col, int) and isinstance(row, int)
        assert isinstance(width, int) and isinstance(height, int)
        if col < 0 or row < 0 or width < 1 or height < 1:
            return None
        if col + width > grid[0] or row + height > grid[1]:
            return None
        return [col, row, width, height]

    def _positions(
        self, objects: list[dict[str, Any]], grid: list[int]
    ) -> tuple[list[list[int]], list[int]]:
        """Use the exported cell bounds when they are consistent, else synthesize.

        The returned grid widens with a synthesized layout so no object can fall
        outside it; the compiler refuses out-of-bounds positions.
        """
        positions: list[list[int]] = []
        occupied: set[tuple[int, int]] = set()
        consistent = True
        for item in objects:
            layout = self._cell_layout(item.get("cell"), grid)
            if layout is None:
                consistent = False
                break
            col, row, width, height = layout
            squares = {(col + x, row + y) for x in range(width) for y in range(height)}
            if squares & occupied:
                consistent = False
                break
            occupied |= squares
            positions.append(layout)
        if consistent:
            return positions, grid
        self.synthesized_layout = True
        height = max(1, min(4, 1000 // max(1, len(objects))))
        stacked = [[0, height * index, 24, height] for index in range(len(objects))]
        return stacked, [24, max(12, height * len(objects))]

    def _convert_sheet(self, sheet: Any, index: int) -> None:
        if not isinstance(sheet, dict):
            raise ValueError("Export is malformed: sheet entry is not an object.")
        sheet_id = sheet.get("id")
        props = _mapping(sheet.get("properties"), f"sheet {sheet_id}")
        if (
            not isinstance(sheet_id, str)
            or not sheet_id
            or not isinstance(props.get("qInfo"), dict)
            or props["qInfo"].get("qId") != sheet_id
        ):
            raise ValueError(f"Export is malformed: sheet {sheet_id} has no qInfo.")
        meta = props.get("qMetaDef")
        title = _text(meta.get("title")) if isinstance(meta, dict) else None
        title = title or _text(sheet.get("title")) or f"Sheet {index + 1}"
        description = _text(meta.get("description")) if isinstance(meta, dict) else None
        description = description or _text(sheet.get("description"))
        grid = self._grid(props)
        cells: dict[str, dict[str, Any]] = {}
        for raw in _listing(props.get("cells"), f"sheet {sheet_id} cells"):
            if isinstance(raw, dict) and isinstance(raw.get("name"), str):
                cells[raw["name"]] = raw
        key = self._object_key("sheet", title, self.sheets, sheet_id)
        objects: dict[str, dict[str, Any]] = {}
        converted: list[dict[str, Any]] = []
        for item in _listing(sheet.get("visualizations"), f"sheet {sheet_id} visualizations"):
            item_id = item.get("id") if isinstance(item, dict) else None
            try:
                result = self._object(item, cells)
            except _Skip as exc:
                raw_props = item.get("properties") if isinstance(item, dict) else None
                engine_type = item.get("type") if isinstance(item, dict) else None
                item_title = _text(item.get("title")) if isinstance(item, dict) else None
                if isinstance(raw_props, dict):
                    info = raw_props.get("qInfo")
                    engine_type = info.get("qType") if isinstance(info, dict) else engine_type
                    item_meta = raw_props.get("qMetaDef")
                    item_title = _text(raw_props.get("title")) or (
                        _text(item_meta.get("title")) if isinstance(item_meta, dict) else item_title
                    )
                entry = self._unsupported(item_id, engine_type, item_title, str(exc))
                kind = entry["objectType"] or "unknown"
                self._report_children(item, f"nested child of an unconverted {kind} object")
                continue
            object_key = self._object_key(
                "obj", result["title"] or result["type"], objects, result["id"], parent_id=sheet_id
            )
            objects[object_key] = result
            converted.append(result)
        self._report_children(sheet, "sheet descendant outside the declared cells")
        positions, grid = self._positions(converted, grid)
        self.sheets[key] = {
            "title": title,
            "description": description,
            "grid": grid,
            "objects": objects,
            "positions": positions,
        }

    def _convert_orphans(self, snapshot: dict[str, Any]) -> None:
        for item in _listing(snapshot.get("objects"), "snapshot.objects"):
            if not isinstance(item, dict):
                continue
            props = item.get("properties")
            info = props.get("qInfo") if isinstance(props, dict) else None
            meta = props.get("qMetaDef") if isinstance(props, dict) else None
            title = None
            if isinstance(props, dict):
                title = _text(props.get("title")) or (
                    _text(meta.get("title")) if isinstance(meta, dict) else None
                )
            self._unsupported(
                item.get("id"),
                info.get("qType") if isinstance(info, dict) else None,
                title,
                "object is not attached to a sheet",
            )
            self._report_children(item, "nested child of an orphan object")

    def _convert_conflicts(self, snapshot: dict[str, Any]) -> None:
        for raw in _listing(snapshot.get("inspectionConflicts"), "snapshot.inspectionConflicts"):
            if not isinstance(raw, dict):
                continue
            self._unsupported(
                raw.get("objectId"),
                raw.get("declaredCellType") or raw.get("observedEngineType"),
                None,
                "ownership/type conflict blocks an exact declaration; review the sheet cell",
            )

    def _convert_extra_inventories(self, bundle: dict[str, Any]) -> None:
        """Report opt-in export inventories that the sheet DSL cannot express."""
        for raw in _listing(bundle.get("variables"), "variables"):
            if not isinstance(raw, dict):
                continue
            self._unsupported(
                raw.get("name"),
                "variable",
                raw.get("name"),
                "variable definitions are not part of the sheet DSL",
            )
        for raw in _listing(bundle.get("bookmarks"), "bookmarks"):
            if not isinstance(raw, dict):
                continue
            self._unsupported(
                raw.get("id"),
                "bookmark",
                raw.get("title"),
                "bookmark selection state is never scaffolded",
            )

    # -- rendering ---------------------------------------------------------

    def _header(self) -> list[str]:
        if self.preserve_ids:
            return [
                "# Generated by qlix app scaffold with existing qlix IDs.",
                "# Match checked against the saved export only; review and run app adopt.",
                "# Not an ownership baseline or a backup.",
            ]
        lines = [
            "# Generated by `qlix app scaffold` from a saved `qlix app export` JSON.",
            "# Best-effort conversion, NOT lossless and NOT a backup: review every entry,",
            "# set a real 'app:' name, and check object IDs before relying on it.",
            "# TODO only titles, dimensions, and measures are reproduced; styling, sort",
            "# TODO order, expression titles, and master tags are not converted.",
        ]
        if self.inline_masters:
            lines.append(
                "# TODO chart-level dimensions/measures became master items; "
                "applying this file creates them."
            )
        if self.synthesized_layout:
            lines.append(
                "# TODO object positions were synthesized; "
                "the export carried no consistent sheet layout."
            )
        if self.defaulted_formats:
            lines.append("# TODO measure 'format' defaulted to decimal where no preset matched.")
        if self.unsupported:
            lines.append(
                f"# TODO {len(self.unsupported)} unsupported item(s) are listed as comments "
                "below and in the JSON report."
            )
        return lines

    def _render(self) -> str:
        lines = self._header()
        for entry in self.unsupported:
            title = f" {_scalar(entry['title'])}" if entry["title"] else ""
            detail = (
                f"unsupported {entry['objectType']}{title} "
                f"(id {entry['objectId']}): {entry['reason']}"
            )
            lines.append(f"# TODO {_comment(detail)}")
        lines.extend(("version: 1", f"app: {_scalar(self.app_name)}"))
        lines.append("dimensions:" if self.dimensions else "dimensions: {}")
        for key in sorted(self.dimensions):
            entry = self.dimensions[key]
            lines.append(f"  {_scalar(key)}:")
            lines.append(f"    field: {_scalar(entry['field'])}")
            lines.append(f"    label: {_scalar(entry['label'])}")
            if "description" in entry:
                lines.append(f"    description: {_scalar(entry['description'])}")
        lines.append("measures:" if self.measures else "measures: {}")
        for key in sorted(self.measures):
            entry = self.measures[key]
            lines.append(f"  {_scalar(key)}:")
            lines.append(f"    expression: {_scalar(entry['expression'])}")
            lines.append(f"    label: {_scalar(entry['label'])}")
            lines.append(f"    format: {entry['format']}")
            if "description" in entry:
                lines.append(f"    description: {_scalar(entry['description'])}")
        lines.append("sheets:" if self.sheets else "sheets: {}")
        for key, sheet in self.sheets.items():
            lines.append(f"  {_scalar(key)}:")
            lines.append(f"    title: {_scalar(sheet['title'])}")
            if sheet["description"]:
                lines.append(f"    description: {_scalar(sheet['description'])}")
            lines.append(f"    grid: {_flow(sheet['grid'])}")
            if not sheet["objects"]:
                lines.append("    objects: {}")
            else:
                lines.append("    objects:")
            for position, (object_key, obj) in zip(
                sheet["positions"], sheet["objects"].items(), strict=True
            ):
                lines.append(f"      {_scalar(object_key)}:")
                lines.append(f"        type: {obj['type']}")
                if obj["title"]:
                    lines.append(f"        title: {_scalar(obj['title'])}")
                if len(obj["dimensions"]) == 1:
                    lines.append(f"        dimension: {_scalar(obj['dimensions'][0])}")
                elif obj["dimensions"]:
                    lines.append(f"        dimensions: {_flow(obj['dimensions'])}")
                if len(obj["measures"]) == 1:
                    lines.append(f"        measure: {_scalar(obj['measures'][0])}")
                elif obj["measures"]:
                    lines.append(f"        measures: {_flow(obj['measures'])}")
                if "grouping" in obj:
                    lines.append(f"        grouping: {obj['grouping']}")
                lines.append(f"        position: {_flow(position)}")
        return "\n".join(lines) + "\n"

    def build(self, bundle: dict[str, Any]) -> str:
        snapshot = _mapping(bundle.get("snapshot"), "snapshot")
        self._convert_masters(bundle, snapshot)
        for index, sheet in enumerate(_listing(snapshot.get("sheets"), "snapshot.sheets")):
            self._convert_sheet(sheet, index)
        self._convert_orphans(snapshot)
        self._convert_conflicts(snapshot)
        self._convert_extra_inventories(bundle)
        text = self._render()
        # Reuse the real DSL schema and compiler: never emit a file the offline
        # pipeline rejects. A failure here is a scaffold bug, not a partial write.
        try:
            compiled = compile_spec(parse_spec(text))
        except (QlikSpecError, ValueError) as exc:
            raise ValueError(
                f"The generated scaffold does not pass offline DSL validation: {exc}"
            ) from exc
        if self.preserve_ids:
            self._verify_adoption_candidate(compiled, snapshot, bundle["library"])
        return text

    def _verify_adoption_candidate(
        self, compiled: dict[str, Any], snapshot: dict[str, Any], library: dict[str, Any]
    ) -> None:
        if snapshot.get("inspectionConflicts"):
            raise ValueError("Export has ownership or type conflicts; not an adoption candidate.")
        if not self.sheets or any(
            item["objectType"] not in {"bookmark", "variable"} for item in self.unsupported
        ):
            raise ValueError("Export has no sheets or contains unsupported frontend objects.")
        if self.inline_masters or self.synthesized_layout:
            raise ValueError(
                "The export needs synthesized masters or layout; not an adoption candidate."
            )
        try:
            observed, _ = _snapshot_index(snapshot, library, self.app_id)
            desired = _target_index(compiled)
        except QlikSpecError as exc:
            raise ValueError("Export has an inconsistent sheet or master inventory.") from exc
        if desired.keys() != observed.keys():
            raise ValueError("Compiled IDs do not match the complete exported frontend inventory.")
        for key, want in desired.items():
            actual = observed[key]
            if (actual["kind"], actual["sheetId"], _parent(actual)) != (
                want["kind"],
                want["sheetId"],
                _parent(want),
            ) or not matches_declared(want["properties"], actual["properties"]):
                raise ValueError(f"Compiled properties do not match the export for {key}.")


def _app_id(bundle: dict[str, Any], snapshot: dict[str, Any]) -> str:
    target = _mapping(bundle.get("target"), "target")
    sources = [target, snapshot, _mapping(bundle.get("library"), "library")]
    ids: set[uuid.UUID] = set()
    for source in sources:
        value = source.get("appId")
        if not isinstance(value, str):
            raise ValueError("Export is missing an app UUID in target, snapshot, or library.")
        ids.add(uuid.UUID(value))
    if len(ids) != 1:
        raise ValueError("Export target, snapshot, and library app UUIDs disagree.")
    return str(ids.pop())


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"Export file is missing or not a regular file: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Cannot read export file {path}: {exc}") from exc
    try:
        bundle = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Export file is not valid JSON ({path}, line {exc.lineno}): {exc.msg}"
        ) from exc
    if not isinstance(bundle, dict):
        raise ValueError("Export file is not a JSON object.")
    if bundle.get("kind") != EXPORT_KIND:
        raise ValueError(
            f"Unsupported export kind {bundle.get('kind')!r}; expected {EXPORT_KIND!r}."
        )
    version = bundle.get("schemaVersion")
    if isinstance(version, bool) or version != EXPORT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported export schemaVersion {version!r}.")
    return bundle


def scaffold(
    bundle: dict[str, Any], *, existing_app: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Convert one validated export bundle into YAML text and a report body."""
    snapshot = _mapping(bundle.get("snapshot"), "snapshot")
    app_id = _app_id(bundle, snapshot)
    try:
        builder = _Scaffold(app_id, existing_app)
        text = builder.build(bundle)
    except QlikSpecError as exc:
        raise ValueError(str(exc)) from exc
    report: dict[str, Any] = {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "appId": app_id,
        # The export artifact carries no app title; report the gap instead of guessing.
        "appTitle": None,
        "counts": {
            "sheets": len(builder.sheets),
            "objects": sum(len(sheet["objects"]) for sheet in builder.sheets.values()),
            "dimensions": len(builder.dimensions),
            "measures": len(builder.measures),
            "unsupported": len(builder.unsupported),
        },
        "unsupported": sorted(
            builder.unsupported,
            key=lambda entry: (entry["objectId"] or "", entry["reason"]),
        ),
        "outputPath": None,
    }
    if existing_app is not None:
        report["frontendMatchesExport"] = True
    return text, report


def run(args: argparse.Namespace) -> dict[str, Any]:
    output = args.output
    if output is not None and (output.exists() or output.is_symlink()):
        raise FileExistsError(f"Artifact already exists: {output}")
    text, report = scaffold(_load(args.export), existing_app=args.existing_app)
    if output is not None:
        durable_bytes(output, text.encode("utf-8"))
        report["outputPath"] = str(output)
    return report
