"""Read-only QRS discovery using the existing authenticated broker page."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote
from uuid import UUID

from .client import Document, QlikApiError, qrs_json, valid_base_url


def _rows(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise QlikApiError(f"QRS returned an invalid {label} inventory.")
    return value


async def list_apps(page: Any, base_url: str) -> list[dict[str, str]]:
    rows = _rows(await qrs_json(page, f"{valid_base_url(base_url)}/qrs/app"), "app")
    apps: dict[str, str] = {}
    for row in rows:
        name = row.get("name")
        raw_id = row.get("id")
        if not isinstance(name, str) or not isinstance(raw_id, str):
            raise QlikApiError("QRS app inventory omitted an app ID or name.")
        try:
            app_id = str(UUID(raw_id))
        except ValueError:
            raise QlikApiError("QRS app inventory returned an invalid app ID.") from None
        if app_id in apps:
            raise QlikApiError("QRS app inventory contains duplicate IDs.")
        apps[app_id] = name
    return [
        {"id": key, "name": name}
        for key, name in sorted(apps.items(), key=lambda pair: (pair[1].casefold(), pair[0]))
    ]


async def snapshot_masters(page: Any, base_url: str, doc: Document) -> dict[str, Any]:
    """Use QRS to discover Engine IDs. Refuse incomplete or ambiguous readback."""
    app_id = str(UUID(doc.app_id))
    query = quote(f"app.id eq {app_id}", safe="")
    url = f"{valid_base_url(base_url)}/qrs/app/object/full?filter={query}"
    rows = _rows(await qrs_json(page, url), "object")
    library: dict[str, Any] = {}
    for row in rows:
        kind = row.get("objectType")
        if kind not in ("measure", "dimension"):
            continue
        key = row.get("engineObjectId")
        if not isinstance(key, str) or not key or key in library:
            raise QlikApiError("QRS master inventory contains an invalid or duplicate Engine ID.")
        handle = await (doc.get_measure(key) if kind == "measure" else doc.get_dimension(key))
        properties = await handle.get_properties()
        info = properties.get("qInfo")
        if not isinstance(info, dict) or info.get("qId") != key or info.get("qType") != kind:
            raise QlikApiError("QRS master identity disagrees with Engine readback.")
        payload = properties.get("qMeasure" if kind == "measure" else "qDim")
        if not isinstance(payload, dict):
            raise QlikApiError("Engine master readback omitted its definition.")
        coloring = payload.get("coloring")
        library[key] = {
            "type": kind,
            "name": row.get("name"),
            "label": payload.get("qLabel") or payload.get("title"),
            "qDef": payload.get("qDef") or payload.get("qFieldDefs"),
            "color": payload.get("color"),
            "coloringBase": coloring.get("baseColor") if isinstance(coloring, dict) else None,
            "properties": properties,
        }
    # QRS permission filtering is not proof of completeness. Cross-check QIX discovery.
    engine_ids = await doc.list_master_ids()
    if any(
        set(engine_ids.get(kind, ()))
        != {key for key, item in library.items() if item["type"] == kind}
        for kind in ("measure", "dimension")
    ):
        raise QlikApiError("QRS master inventory disagrees with Engine discovery.")
    return {"appId": app_id, "masterLibraryComplete": True, "masters": library}
