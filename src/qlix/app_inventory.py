"""What an app currently declares: sheets, master items, and variables.

Metadata only. No row data, no evaluated variable value, and no object
property is read, so this is safe to run before deciding how to change an app.
Engine, association, and chart definitions are deliberately elsewhere: use
``qlix model`` for the data model and ``qlix app export`` for frontend objects.
"""

from __future__ import annotations

from typing import Any

from .engine.client import Document, EngineSession
from .engine.inspection import list_masters, list_sheets, list_variables

# Every Engine method this inventory may call, in call order. Adding a reader
# means changing this list: it is the documented bound on what was read.
ENGINE_METHODS = (
    "GetObjects",
    "CreateSessionObject",
    "GetLayout",
    "DestroySessionObject",
    "GetDimension",
    "GetMeasure",
    "GetProperties",
    "GetVariables",
)


async def read_inventory(
    session: EngineSession, doc: Document, *, transport: str, connection: str | None = None
) -> dict[str, Any]:
    """Read one app's declared inventory through metadata calls only."""
    sheets = sorted(await list_sheets(session, doc), key=lambda row: row["id"])
    masters = await list_masters(doc)
    variables = await list_variables(session, doc)
    return {
        "schemaVersion": 1,
        "kind": "qlix.app-inventory",
        "app": {"id": doc.app_id},
        "scope": {
            "transport": transport,
            "connection": connection,
            "writes": "none",
            "rowData": "not_read",
            "variableValues": "not_evaluated",
            "objectProperties": "not_read",
            "visibility": "engine-visible-to-connected-identity",
            "engineMethods": list(ENGINE_METHODS),
        },
        "counts": {
            "sheets": len(sheets),
            "dimensions": len(masters["dimensions"]),
            "measures": len(masters["measures"]),
            "variables": len(variables),
        },
        "sheets": sheets,
        "dimensions": masters["dimensions"],
        "measures": masters["measures"],
        "variables": variables,
        "unknowns": [
            "Chart and object properties are not read; use qlix app export for a "
            "frontend snapshot.",
            "Variable values are not evaluated; only definitions are reported.",
            "Published and community sheet visibility is not verified.",
        ],
    }
