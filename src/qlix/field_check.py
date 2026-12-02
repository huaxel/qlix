"""Compare a frontend spec with field names or an inspection snapshot."""

from dataclasses import asdict
from pathlib import Path
from typing import Any

from .dsl.field_audit import audit_field_inventory
from .dsl.planner import decode_plan_json
from .dsl.spec import parse_spec


def check_fields(spec: Path, inventory: Path, require_semantic_contracts: bool) -> dict[str, Any]:
    value = decode_plan_json(inventory.read_text(encoding="utf-8"))
    if isinstance(value, dict):
        app_id = value.get("appId")
        if not isinstance(app_id, str) or not app_id.strip():
            raise ValueError("Inspection snapshot must include a non-empty appId.")
        value = value.get("modelFields")
    if not isinstance(value, list) or not all(isinstance(field, str) for field in value):
        raise ValueError("Expected an array of names or inspection snapshot with modelFields.")
    if any(not field.strip() or field != field.strip() for field in value):
        raise ValueError("Field names must be non-empty and trimmed.")
    if len(set(value)) != len(value):
        raise ValueError("Field inventory contains duplicate names.")
    report = audit_field_inventory(parse_spec(spec), value)
    return {
        "valid": report.is_complete
        and (report.semantic_contract_complete or not require_semantic_contracts),
        **asdict(report),
    }
