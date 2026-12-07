"""Read-only QIX metadata operations shared by both connection modes."""

from typing import Any

from .client import Document, EngineSession, QlikEngineError


async def list_apps(session: EngineSession) -> list[dict[str, Any]]:
    rows = (await session.rpc(-1, "GetDocList")).get("qDocList") or []
    apps = [{"id": row["qDocId"], "name": row.get("qTitle") or row.get("qDocName")} for row in rows]
    return sorted(apps, key=lambda row: ((row["name"] or "").lower(), row["id"]))


async def list_fields(session: EngineSession, doc: Document) -> list[str]:
    result = await session.rpc(doc.handle, "GetTablesAndKeys", [{}, {}, 0, True, False])
    return sorted({f["qName"] for t in (result.get("qtr") or []) for f in (t.get("qFields") or [])})


async def list_sheets(session: EngineSession, doc: Document) -> list[dict[str, Any]]:
    reply = await session.rpc(
        doc.handle,
        "GetObjects",
        [{"qTypes": ["sheet"], "qIncludeSessionObjects": False}],
    )
    rows = (reply.get("qList") if isinstance(reply, dict) else None) or []
    if not isinstance(rows, list):
        raise QlikEngineError("GetObjects did not return a sheet list.")
    sheets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        info = row.get("qInfo") if isinstance(row, dict) else None
        key = info.get("qId") if isinstance(info, dict) else None
        if not isinstance(key, str) or not key or key in seen:
            raise QlikEngineError("GetObjects returned a missing or duplicate sheet ID.")
        seen.add(key)
        meta = row.get("qMeta")
        title = meta.get("title") if isinstance(meta, dict) else None
        sheets.append({"id": key, "title": _text(title, "Sheet title")})
    return sheets


def _text(value: Any, label: str) -> str | None:
    """Report a text property verbatim; refuse a value the Engine typed differently."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise QlikEngineError(f"{label} is not a string.")
    return value


def _texts(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise QlikEngineError(f"{label} is not a list of strings.")
    return list(value)


async def _master_properties(
    doc: Document, kind: str, ids: list[str]
) -> list[tuple[str, dict[str, Any]]]:
    """Read each master's properties and refuse a reply that misidentifies it."""
    read: list[tuple[str, dict[str, Any]]] = []
    for key in ids:
        if not isinstance(key, str) or not key:
            raise QlikEngineError(f"Master {kind} inventory contains an invalid ID.")
        handle = await (doc.get_measure(key) if kind == "measure" else doc.get_dimension(key))
        properties = await handle.get_properties()
        info = properties.get("qInfo") if isinstance(properties, dict) else None
        if not isinstance(info, dict) or (info.get("qId"), info.get("qType")) != (key, kind):
            raise QlikEngineError(f"Master {kind} properties disagree with the inventory: {key}.")
        read.append((key, properties))
    return read


def _meta(properties: dict[str, Any]) -> dict[str, Any]:
    meta = properties.get("qMetaDef")
    return meta if isinstance(meta, dict) else {}


async def list_masters(doc: Document) -> dict[str, list[dict[str, Any]]]:
    """Read master dimension and measure definitions.

    The ID inventory is read once so a dimension and a measure can never come
    from two different snapshots. The display title, description and tags live
    in ``qMetaDef``; the field expression or measure expression lives in
    ``qDim``/``qMeasure``. Nothing is resolved or evaluated, and definitions can
    contain private literals.
    """
    inventory = await doc.list_master_ids()
    return {
        "dimensions": await _list_dimensions(doc, inventory["dimension"]),
        "measures": await _list_measures(doc, inventory["measure"]),
    }


async def _list_dimensions(doc: Document, ids: list[str]) -> list[dict[str, Any]]:
    dimensions: list[dict[str, Any]] = []
    for key, properties in await _master_properties(doc, "dimension", ids):
        payload = properties.get("qDim")
        if not isinstance(payload, dict):
            raise QlikEngineError(f"Master dimension {key} has no definition.")
        meta = _meta(properties)
        dimensions.append(
            {
                "id": key,
                "title": _text(meta.get("title"), "Master dimension title"),
                "fieldDefs": _texts(
                    payload.get("qFieldDefs"), "Master dimension field definitions"
                ),
                "fieldLabels": _texts(payload.get("qFieldLabels"), "Master dimension field labels"),
                "grouping": _text(payload.get("qGrouping"), "Master dimension grouping"),
                "description": _text(meta.get("description"), "Master dimension description"),
                "tags": _texts(meta.get("tags"), "Master dimension tags"),
            }
        )
    return sorted(dimensions, key=lambda row: row["id"])


async def _list_measures(doc: Document, ids: list[str]) -> list[dict[str, Any]]:
    """Read master measure definitions. Definitions can contain private literals."""
    measures: list[dict[str, Any]] = []
    for key, properties in await _master_properties(doc, "measure", ids):
        payload = properties.get("qMeasure")
        if not isinstance(payload, dict):
            raise QlikEngineError(f"Master measure {key} has no definition.")
        definition = _text(payload.get("qDef"), "Master measure definition")
        if definition is None:
            raise QlikEngineError(f"Master measure {key} has no definition.")
        meta = _meta(properties)
        measures.append(
            {
                "id": key,
                "title": _text(meta.get("title"), "Master measure title"),
                "label": _text(payload.get("qLabel"), "Master measure label"),
                "definition": definition,
                "description": _text(meta.get("description"), "Master measure description"),
                "tags": _texts(meta.get("tags"), "Master measure tags"),
            }
        )
    return sorted(measures, key=lambda row: row["id"])


async def list_variables(session: EngineSession, doc: Document) -> list[dict[str, Any]]:
    """Read variable definitions without requesting or evaluating any value.

    Config, reserved and session variables are excluded so an ordinary app script
    does not turn into a dump of the server configuration. Definitions are
    reported verbatim and may contain sensitive literals.
    """
    reply = await session.rpc(
        doc.handle,
        "GetVariables",
        [
            {
                "qType": "variable",
                "qShowReserved": False,
                "qShowConfig": False,
                "qShowSession": False,
            }
        ],
    )
    rows = reply.get("qList") if isinstance(reply, dict) else None
    if not isinstance(rows, list):
        raise QlikEngineError("GetVariables did not return a variable inventory.")
    definitions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise QlikEngineError("GetVariables returned an invalid variable entry.")
        for flag in ("qIsConfig", "qIsReserved", "qIsScriptCreated"):
            if flag in row and not isinstance(row[flag], bool):
                raise QlikEngineError("GetVariables returned an invalid variable classification.")
        if row.get("qIsConfig") or row.get("qIsReserved"):
            continue
        name, definition = row.get("qName"), row.get("qDefinition")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in definitions
            or not isinstance(definition, str)
        ):
            raise QlikEngineError("GetVariables returned a missing or ambiguous definition.")
        definitions[name] = {"name": name, "definition": definition}
        if "qIsScriptCreated" in row:
            definitions[name]["scriptCreated"] = row["qIsScriptCreated"]
    return [definitions[name] for name in sorted(definitions)]
