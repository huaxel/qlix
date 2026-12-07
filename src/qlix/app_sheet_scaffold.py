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
    return [{"id": name, "type": entries[name]} for name in entries]


def scaffold(
    bundle: Any, *, app: str, selector: str | None = None, all_sheets: bool = False
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return a specification dict and one report row per sheet."""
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
            # Nothing is claimed yet: every live object stays unmanaged until an
            # operator promotes it deliberately.
            "objects": {},
            "unmanaged": unmanaged,
        }
        rows.append(
            {
                "key": key,
                "id": sheet_id,
                "title": title,
                "unmanaged": len(unmanaged),
            }
        )
    spec = {
        "version": 1,
        "app": app,
        "dimensions": {},
        "measures": {},
        "sheets": spec_sheets,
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
