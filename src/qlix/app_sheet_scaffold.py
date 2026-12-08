"""Scaffold one live sheet into an adoptable DSL specification.

The input is the JSON artifact written by ``qlix app export``. The output declares
the sheet by its live ID and lists every live object as ``unmanaged``, so the
specification adopts immediately and nothing is described that qlix cannot yet
express.

Promoting an object is then a deliberate edit: move its ID out of ``unmanaged``,
declare it under ``objects`` with its real type and position, and run
``qlix app adopt`` again. Objects left unmanaged are preserved verbatim and never
written.

This module is offline: it reads a saved artifact, connects to nothing, and never
writes to Qlik.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from .app_scaffold_objects import ObjectBuilder, declare_sheet_objects, reconcile
from .artifacts import durable_bytes
from .dsl.spec import QlikSpecError, parse_spec, validate_identifier

EXPORT_KIND = "qlix/frontend-export"
EXPORT_SCHEMA_VERSION = 1
REPORT_KIND = "qlix/sheet-scaffold"
REPORT_SCHEMA_VERSION = 1

_SLUG = re.compile(r"[^a-z0-9]+")
_HEADER = """\
# Scaffolded from a qlix app export. Every listed object is unmanaged: preserved
# verbatim and never written. Promote one by moving its ID into `objects` with
# its real type and position, then adopt again.
"""


class ScaffoldError(ValueError):
    """The export cannot produce a specification for the requested sheets."""


def _slug(text: str, used: set[str]) -> str:
    """Build a stable, valid DSL key from a live sheet title.

    Titles are Qlik data: they carry accents, punctuation and length the identifier
    rule does not allow. The conversion keeps the readable part and only falls back
    to a counter for collisions, so a re-run produces the same keys.
    """
    ascii_text = "".join(
        character
        for character in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(character)
    )
    base = _SLUG.sub("_", ascii_text.casefold()).strip("_") or "sheet"
    if base[0].isdigit():
        base = f"sheet_{base}"
    base = base[:56].rstrip("_") or "sheet"
    key, suffix = base, 2
    while key in used:
        key = f"{base}_{suffix}"[:64].rstrip("_")
        suffix += 1
    used.add(key)
    return key


def _sheets(bundle: Any) -> list[dict[str, Any]]:
    if not isinstance(bundle, dict):
        raise ScaffoldError("The export is not a JSON object.")
    if bundle.get("kind") != EXPORT_KIND:
        raise ScaffoldError(f"The artifact is not a {EXPORT_KIND} export.")
    if bundle.get("schemaVersion") != EXPORT_SCHEMA_VERSION:
        raise ScaffoldError("Unsupported export schemaVersion.")
    snapshot = bundle.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ScaffoldError("The export has no snapshot.")
    sheets = snapshot.get("sheets")
    if not isinstance(sheets, list):
        raise ScaffoldError("The export has no sheet list.")
    return sheets


def _select(
    sheets: list[dict[str, Any]], selector: str | None, all_sheets: bool
) -> list[dict[str, Any]]:
    if all_sheets:
        return sheets
    if selector is None:
        raise ScaffoldError("Pass --sheet (an ID or exact title) or --all.")
    matches = [sheet for sheet in sheets if selector in (sheet.get("id"), sheet.get("title"))]
    if not matches:
        raise ScaffoldError(f"No sheet matches {selector!r} in the export.")
    if len(matches) > 1:
        raise ScaffoldError(f"Selector {selector!r} matches more than one sheet; use its ID.")
    return matches


def _unmanaged(sheet: dict[str, Any]) -> list[dict[str, str]]:
    properties = sheet.get("properties")
    if not isinstance(properties, dict):
        raise ScaffoldError(f"Sheet {sheet.get('id')!r} has no properties.")
    cells = properties.get("cells")
    if not isinstance(cells, list):
        raise ScaffoldError(f"Sheet {sheet.get('id')!r} has no cell list.")
    entries: dict[str, str] = {}
    for cell in cells:
        if not isinstance(cell, dict):
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} has a malformed cell.")
        name, kind = cell.get("name"), cell.get("type")
        if not isinstance(name, str) or not name.strip() or not isinstance(kind, str):
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} has a cell without an ID or type.")
        if name in entries:
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} lists cell {name!r} twice.")
        entries[name] = kind
    children = sheet.get("children", [])
    if not isinstance(children, list):
        raise ScaffoldError(f"Sheet {sheet.get('id')!r} has malformed children.")
    for child in children:
        if not isinstance(child, dict):
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} has a malformed child.")
        name, kind = child.get("id"), child.get("type")
        if not isinstance(name, str) or not name.strip() or not isinstance(kind, str):
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} has a child without an ID or type.")
        if name in entries:
            raise ScaffoldError(f"Sheet {sheet.get('id')!r} lists object {name!r} twice.")
        entries[name] = kind
    return [{"id": name, "type": entries[name]} for name in entries]


def _object_index(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map every live object ID to its properties and nested children."""
    index: dict[str, dict[str, Any]] = {}
    for sheet in bundle["snapshot"]["sheets"]:
        stack = list(sheet.get("visualizations") or [])
        while stack:
            node = stack.pop()
            object_id = node.get("id")
            if isinstance(object_id, str):
                index[object_id] = {
                    "properties": node.get("properties") or {},
                    "children": node.get("children") or [],
                }
            stack.extend(node.get("children") or [])
    return index


def _library(bundle: dict[str, Any]) -> dict[str, Any]:
    library = bundle.get("library") or {}
    masters = library.get("masters")
    return masters if isinstance(masters, dict) else {}


def scaffold(
    bundle: Any,
    *,
    app: str,
    selector: str | None = None,
    all_sheets: bool = False,
    declare: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return a specification dict and one report row per sheet.

    With ``declare`` the scaffold also proposes a DSL declaration for every object it
    can reproduce, verified by compiling it and comparing with the export. Objects it
    cannot reproduce stay ``unmanaged`` and say why.
    """
    validate_identifier(app, "app")
    sheets = _select(_sheets(bundle), selector, all_sheets)
    used: set[str] = set()
    spec_sheets: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    for sheet in sheets:
        sheet_id = sheet.get("id")
        if not isinstance(sheet_id, str) or not sheet_id.strip():
            raise ScaffoldError("A selected sheet has no ID.")
        title = sheet.get("title")
        title = title if isinstance(title, str) and title.strip() else sheet_id
        properties = sheet["properties"]
        grid = [properties.get("columns"), properties.get("rows")]
        if not all(isinstance(value, int) and not isinstance(value, bool) for value in grid):
            raise ScaffoldError(f"Sheet {sheet_id!r} has no integer column and row count.")
        key = _slug(title, used)
        unmanaged = _unmanaged(sheet)
        spec_sheets[key] = {
            "id": sheet_id,
            "title": title,
            "grid": grid,
            "objects": {},
            "unmanaged": unmanaged,
        }
        description = (properties.get("qMetaDef") or {}).get("description")
        if isinstance(description, str) and description:
            spec_sheets[key]["description"] = description
        rows.append({"key": key, "id": sheet_id, "title": title, "unmanaged": len(unmanaged)})
    spec = {
        "version": 1,
        "app": app,
        "dimensions": {},
        "measures": {},
        "sheets": spec_sheets,
    }
    if declare:
        index = _object_index(bundle)
        library = _library(bundle)
        builder = ObjectBuilder(app)
        spec["dimensions"] = builder.dimensions
        spec["measures"] = builder.measures
        skip_reasons: dict[str, str] = {}
        for row in rows:
            sheet = next(item for item in sheets if item.get("id") == row["id"])
            objects, skipped = declare_sheet_objects(sheet, index, library, builder)
            skip_reasons.update({item["id"]: item["status"] for item in skipped})
            spec_sheets[row["key"]]["objects"] = objects
            # Preserve non-cell children as well as cells the converter could not reproduce.
            declared_ids = {item["id"] for item in objects.values()}
            spec_sheets[row["key"]]["unmanaged"] = [
                item
                for item in spec_sheets[row["key"]]["unmanaged"]
                if item["id"] not in declared_ids
            ]
        spec, outcomes = reconcile(spec, index)
        sheets_by_key: Any = spec["sheets"]
        for row in rows:
            sheet_spec = sheets_by_key[row["key"]]
            declared_ids = {declaration["id"] for declaration in sheet_spec["objects"].values()}
            # A filter pane's child listboxes are declared through it, and adopt counts
            # them as entities, so report them alongside the objects.
            children = sum(
                len(declaration.get("listbox_ids") or {})
                for declaration in sheet_spec["objects"].values()
            )
            row["declared"] = len(declared_ids)
            row["declared_entities"] = len(declared_ids) + children
            row["unmanaged"] = len(sheet_spec["unmanaged"])
            # Reasons belong to this sheet only; the reconcile report is app-wide.
            row["skipped"] = {
                item["id"]: outcomes.get(item["id"]) or skip_reasons.get(item["id"]) or "unmanaged"
                for item in sheet_spec["unmanaged"]
            }
    # Fail closed: a scaffold that the compiler cannot parse is not written.
    try:
        parse_spec(spec)
    except QlikSpecError as exc:
        raise ScaffoldError(f"The scaffolded specification is invalid: {exc}") from exc
    return spec, rows


def dump(spec: dict[str, Any]) -> str:
    """Serialise the specification as YAML with a short header."""
    import yaml

    body = yaml.safe_dump(spec, sort_keys=False, allow_unicode=True, width=1000)
    return _HEADER + body


def run(args: argparse.Namespace) -> int:
    output: Path = args.output
    if output.exists() or output.is_symlink():
        raise ScaffoldError(f"Artifact already exists: {output}")
    export = Path(args.export)
    if not export.is_file():
        raise ScaffoldError(f"Export artifact is not a regular file: {export}")
    bundle = json.loads(export.read_text(encoding="utf-8"))
    spec, rows = scaffold(
        bundle,
        app=args.app,
        selector=args.sheet,
        all_sheets=args.all,
        declare=args.declare,
    )
    durable_bytes(output, dump(spec).encode("utf-8"))
    print(
        json.dumps(
            {
                "kind": REPORT_KIND,
                "schemaVersion": REPORT_SCHEMA_VERSION,
                "app": args.app,
                "sheets": rows,
                "output": str(output),
                "next": "qlix app adopt QLIKFILE --target NAME --output BASELINE",
            },
            indent=2,
        )
    )
    return 0
