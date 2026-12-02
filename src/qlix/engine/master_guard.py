"""Read and verify a reviewed master definition before reusing its properties."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .client import Document, require


async def verify_and_get_live_measure(
    doc: Document, library_id: str, expected_qdef: str | None = None
) -> dict[str, Any]:
    require(
        isinstance(expected_qdef, str) and bool(expected_qdef),
        "Missing reviewed measure definition.",
    )
    handle = await doc.get_measure(library_id)
    props = await handle.get_properties()
    payload = props.get("qMeasure")
    if not isinstance(payload, dict) or payload.get("qDef") != expected_qdef:
        raise SystemExit(f"Master measure {library_id} definition drifted; refusing mutation.")
    return deepcopy(payload)


async def verify_and_get_live_dimension(
    doc: Document, library_id: str, expected_fields: list[str] | None = None
) -> dict[str, Any]:
    require(
        isinstance(expected_fields, list)
        and bool(expected_fields)
        and all(isinstance(field, str) and field for field in expected_fields),
        "Missing or invalid reviewed dimension definition.",
    )
    handle = await doc.get_dimension(library_id)
    props = await handle.get_properties()
    payload = props.get("qDim")
    if not isinstance(payload, dict) or payload.get("qFieldDefs") != expected_fields:
        raise SystemExit(
            f"Master dimension {library_id} field definitions drifted; refusing mutation."
        )
    return deepcopy(payload)
