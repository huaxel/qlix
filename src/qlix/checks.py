"""Generic syntax and frontend dependency checks without persistent writes."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Any

from .dsl.bookmark_audit import collect_bookmarks
from .dsl.expression_audit import collect_expressions, collect_variables
from .dsl.field_audit import collect_fields
from .dsl.spec import FrontendSpec, parse_spec
from .engine.client import Document, EngineSession, QlikEngineError
from .engine.load_script import get_script, set_script


def _unwrap(value: Any) -> Any:
    for _ in range(2):
        if isinstance(value, dict):
            value = value.get("qReturn", value.get("qResult", value))
    return value


# Preserve QIX coordinates as reported; qLineInTab is not a file line number.
_SCRIPT_POSITION_KEYS = ("qTabIx", "qLineInTab", "qColInLine", "qTextPos", "qErrLen")
_SCRIPT_POSITION_LIMIT = 50


def script_syntax_locations(errors: object) -> list[dict[str, int | bool]]:
    """Project only documented coordinates, never raw diagnostics or script text."""
    if not isinstance(errors, list):
        return []
    locations: list[dict[str, int | bool]] = []
    for entry in errors[:_SCRIPT_POSITION_LIMIT]:
        if not isinstance(entry, dict):
            continue
        position: dict[str, int | bool] = {}
        for key in _SCRIPT_POSITION_KEYS:
            value = entry.get(key)
            if type(value) is int and 0 <= value <= 2**31 - 1:
                position[key] = value
        if not position.keys() & {"qLineInTab", "qTextPos"}:
            continue
        if type(entry.get("qSecondaryFailure")) is bool:
            position["qSecondaryFailure"] = entry["qSecondaryFailure"]
        locations.append(position)
    return locations


async def check_script(
    session: EngineSession, script: str, *, seed_zero: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Use a transient app only; no reload, save, or persistent app access."""
    if (
        len(seed_zero) > 256
        or len(set(seed_zero)) != len(seed_zero)
        or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", name) for name in seed_zero)
    ):
        raise ValueError("Invalid, duplicate, or excessive syntax-only variable names.")
    created = _unwrap(await session.rpc(-1, "CreateSessionApp"))
    handle = created.get("qHandle") if isinstance(created, dict) else None
    session_id = created.get("qGenericId") if isinstance(created, dict) else None
    if (
        type(handle) is not int
        or handle <= 0
        or not isinstance(session_id, str)
        or not session_id.startswith("SessionApp_")
    ):
        raise QlikEngineError("CreateSessionApp returned no transient document handle and ID.")
    for name in seed_zero:
        variable = _unwrap(
            await session.rpc(
                handle,
                "CreateVariableEx",
                [
                    {
                        "qInfo": {"qId": f"qlix-syntax-{name}", "qType": "Variable"},
                        "qName": name,
                        "qDefinition": "0",
                    }
                ],
            )
        )
        created_handle = variable.get("qHandle") if isinstance(variable, dict) else None
        if type(created_handle) is not int or created_handle <= 0:
            raise QlikEngineError("Could not seed a syntax-only variable.")
    await set_script(session, handle, script)
    # CheckScriptSyntax takes no text: it checks this temporary document's current script.
    staged = await get_script(session, handle)
    if staged != script:
        raise QlikEngineError(
            "Temporary app script differs from the candidate; syntax not checked."
        )
    result = _unwrap(await session.rpc(handle, "CheckScriptSyntax"))
    errors = result.get("qErrors") if isinstance(result, dict) else None
    if not isinstance(errors, list):
        raise QlikEngineError("CheckScriptSyntax did not return an error list.")
    # Engine diagnostics can embed script text, paths, or credentials.
    locations = script_syntax_locations(errors)
    return {
        "valid": not errors,
        "errorCount": len(errors),
        **({"syntaxLocations": locations} if locations else {}),
        "scriptSha256": sha256(staged.encode("utf-8")).hexdigest(),
        **({"seededVariableCount": len(seed_zero)} if seed_zero else {}),
    }


async def check_frontend(doc: Document, spec_text: str) -> dict[str, Any]:
    """Check a YAML document without returning raw Engine diagnostics."""
    return await check_frontend_spec(doc, parse_spec(spec_text))


async def check_frontend_spec(doc: Document, spec: FrontendSpec) -> dict[str, Any]:
    """Return locations and counts, never expressions, field values, or raw diagnostics."""
    issues: list[dict[str, Any]] = []
    for use in collect_expressions(spec):
        result = await doc.check_expression(use.expression)
        if result["qErrorMsg"] or result["qBadFieldNames"] or result["qDangerousFieldNames"]:
            issues.append(
                {
                    "location": use.location,
                    "syntaxError": bool(result["qErrorMsg"]),
                    "badFieldCount": len(result["qBadFieldNames"]),
                    "dangerousFieldCount": len(result["qDangerousFieldNames"]),
                }
            )

    variables = collect_variables(spec)
    fields = collect_fields(spec)
    bookmarks = collect_bookmarks(spec)
    missing_variables = {
        name
        for name in sorted({use.name for use in variables})
        if not await doc.variable_exists(name)
    }
    missing_fields = {
        name for name in sorted({use.name for use in fields}) if not await doc.field_exists(name)
    }
    missing_bookmarks = {
        key
        for key in sorted({use.bookmark_id for use in bookmarks})
        if not await doc.bookmark_exists(key)
    }
    return {
        "appId": doc.app_id,
        "valid": not (issues or missing_variables or missing_fields or missing_bookmarks),
        "expressionIssues": issues,
        "missingVariableLocations": [
            use.location for use in variables if use.name in missing_variables
        ],
        "missingFieldLocations": [use.location for use in fields if use.name in missing_fields],
        "missingBookmarkLocations": [
            use.location for use in bookmarks if use.bookmark_id in missing_bookmarks
        ],
    }


def validate_frontend_check_report(report: object, app_id: str) -> dict[str, Any]:
    """Require a verdict for the expected app and expose only known findings."""
    location_keys = (
        "missingVariableLocations",
        "missingFieldLocations",
        "missingBookmarkLocations",
    )
    if not isinstance(report, dict) or report.get("appId") != app_id:
        raise ValueError("Broker returned no expression check for the selected app.")
    cleaned: dict[str, Any] = {"appId": app_id}
    for key in location_keys:
        values = report.get(key)
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError("Broker returned an invalid frontend dependency report.")
        cleaned[key] = values
    issues = report.get("expressionIssues")
    if not isinstance(issues, list):
        raise ValueError("Broker returned an invalid expression report.")
    expression_issues = []
    for issue in issues:
        count_keys = ("badFieldCount", "dangerousFieldCount")
        if (
            not isinstance(issue, dict)
            or not isinstance(issue.get("location"), str)
            or type(issue.get("syntaxError")) is not bool
            or any(type(issue.get(key)) is not int or issue[key] < 0 for key in count_keys)
        ):
            raise ValueError("Broker returned an invalid expression finding.")
        expression_issues.append(
            {key: issue[key] for key in ("location", "syntaxError", *count_keys)}
        )
    valid = not (issues or any(cleaned[key] for key in location_keys))
    if report.get("valid") is not valid:
        raise ValueError("Broker returned an inconsistent expression verdict.")
    return {**cleaned, "valid": valid, "expressionIssues": expression_issues}
