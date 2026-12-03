"""Read-only QIX metadata operations shared by both connection modes."""

from typing import Any

from .client import Document, EngineSession


async def list_apps(session: EngineSession) -> list[dict[str, Any]]:
    rows = (await session.rpc(-1, "GetDocList")).get("qDocList") or []
    apps = [{"id": row["qDocId"], "name": row.get("qTitle") or row.get("qDocName")} for row in rows]
    return sorted(apps, key=lambda row: ((row["name"] or "").lower(), row["id"]))


async def list_fields(session: EngineSession, doc: Document) -> list[str]:
    result = await session.rpc(doc.handle, "GetTablesAndKeys", [{}, {}, 0, True, False])
    return sorted({f["qName"] for t in (result.get("qtr") or []) for f in (t.get("qFields") or [])})


async def list_sheets(session: EngineSession, doc: Document) -> list[dict[str, Any]]:
    rows = (
        await session.rpc(
            doc.handle,
            "GetObjects",
            [{"qTypes": ["sheet"], "qIncludeSessionObjects": False}],
        )
    ).get("qList") or []
    return [
        {"id": row["qInfo"]["qId"], "title": (row.get("qMeta") or {}).get("title")} for row in rows
    ]
