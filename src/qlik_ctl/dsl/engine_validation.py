"""Conservative checks for Qlik Engine layout metadata."""

from __future__ import annotations

from typing import Any


def clear_validation_error(value: Any) -> bool:
    """Absent/null or an explicit integer zero is clear; all other shapes fail closed."""
    return value is None or (
        isinstance(value, dict)
        and type(value.get("qErrorCode")) is int
        and value["qErrorCode"] == 0
    )
