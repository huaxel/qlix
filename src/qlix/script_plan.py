"""Bind exact candidate bytes and an observed live script hash to one Qlik target."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from .checks import check_script, script_syntax_locations
from .endpoint import endpoint
from .engine.certificate import canonical_engine_endpoint
from .engine.load_script import get_script
from .manifest import load_manifest
from .policy import (
    READ,
    SCRIPT_SYNTAX,
    ResolvedTarget,
    TargetRequest,
    broker_script_plan_basis,
    direct_endpoint,
    open_direct_session,
    resolve_target,
)
from .script_identity import script_digest


class ScriptSyntaxRejected(ValueError):
    """The Engine rejected the exact candidate before review."""

    def __init__(self, count: int, locations: list[dict[str, int | bool]]) -> None:
        super().__init__(
            f"Engine rejected the candidate script ({count} syntax errors). No plan written."
        )
        self.count = count
        self.locations = locations

    def as_report(self) -> dict[str, Any]:
        return {
            "status": "syntax_rejected",
            "error": str(self),
            "errorCount": self.count,
            **({"syntaxLocations": self.locations} if self.locations else {}),
        }


def require_syntax_acceptance(candidate: bytes, result: object) -> None:
    if (
        not isinstance(result, dict)
        or result.get("scriptSha256") != hashlib.sha256(candidate).hexdigest()
    ):
        raise ValueError("Syntax check did not identify the exact candidate.")
    count = result.get("errorCount")
    valid = result.get("valid")
    if type(count) is not int or count < 0 or valid is not (count == 0):
        raise ValueError("Engine returned an invalid syntax verdict.")
    if count:
        locations = script_syntax_locations(result.get("syntaxLocations"))
        raise ScriptSyntaxRejected(count, locations[:count])


def resolve_script_target(
    name: str, manifest_path: Path, source: Path, operation: str
) -> ResolvedTarget:
    target = load_manifest(manifest_path).targets.get(name)
    if target is None:
        raise ValueError(f"Qlikfile has no target {name!r}.")
    if source.resolve() != target.script:
        raise ValueError("The script path must match the selected Qlikfile target's script.")
    return resolve_target(
        TargetRequest(target.name, target.connection, target.app),
        manifest_path=manifest_path,
        operation=operation,
    )


async def check_direct_script_syntax(target: ResolvedTarget, candidate: bytes) -> None:
    """Validate one exact candidate in an isolated Engine session, never opening its app."""
    target.require_operation(READ)
    text = candidate.decode("utf-8")
    if not text.strip():
        raise ValueError("Candidate script is empty.")
    async with open_direct_session(target, SCRIPT_SYNTAX) as temporary_session:
        verdict = await check_script(temporary_session, text)
        require_syntax_acceptance(candidate, verdict)


async def direct_plan_basis(
    target: ResolvedTarget, *, syntax_candidate: bytes | None = None
) -> dict[str, Any]:
    """Optionally stage syntax in a separate transient session before reading the app."""
    base = direct_endpoint(target)
    if syntax_candidate is not None:
        await check_direct_script_syntax(target, syntax_candidate)
    async with open_direct_session(target, READ) as session:
        document = await session.open_doc(str(target.app_id))
        live = await get_script(session, document.handle)
    return {
        "appId": str(target.app_id),
        "endpoint": base,
        "sha256": script_digest(live),
    }


async def target_plan_basis(
    target: ResolvedTarget, *, syntax_candidate: bytes | None = None
) -> dict[str, Any]:
    """Collect a plan basis through the transport selected by trusted policy."""
    if target.transport == "direct":
        return await direct_plan_basis(target, syntax_candidate=syntax_candidate)
    text = syntax_candidate.decode("utf-8") if syntax_candidate is not None else None
    if text is not None and not text.strip():
        raise ValueError("Candidate script is empty.")
    observed = await broker_script_plan_basis(target, text)
    if syntax_candidate is not None:
        require_syntax_acceptance(syntax_candidate, observed.get("syntax"))
    return observed


def _canonical_endpoint(value: str) -> str:
    if value.startswith("wss://"):
        return canonical_engine_endpoint(value)
    return endpoint(value)


def plan_script(
    candidate: bytes, app: UUID, observed: Mapping[str, Any], *, syntax_checked: bool = False
) -> dict[str, Any]:
    """Bind review inputs, including any prior syntax acceptance, not write authority."""
    candidate.decode("utf-8")  # Refuse candidates that cannot be sent as exact UTF-8 later.
    if not candidate.strip():
        raise ValueError("Candidate script is empty.")
    if observed.get("appId") != str(app):
        raise ValueError("Observed script hash is bound to another app.")
    target = observed.get("endpoint")
    live_digest = observed.get("sha256")
    if not isinstance(target, str) or _canonical_endpoint(target) != target:
        raise ValueError("Observed script hash is missing a canonical endpoint.")
    if not isinstance(live_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", live_digest):
        raise ValueError("Observed script hash is invalid.")
    candidate_digest = script_digest(candidate.decode("utf-8"))
    plan: dict[str, Any] = {
        "schemaVersion": 1,
        "kind": "qlix/script-plan",
        "target": {"appId": str(app), "endpoint": target},
        "observedScriptSha256": live_digest,
        "candidateScriptSha256": candidate_digest,
        "candidateBytes": len(candidate),
        "status": "noop" if candidate_digest == live_digest else "changed",
        "syntaxChecked": syntax_checked,
        "reloaded": False,
        "saved": False,
    }
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    plan["planHash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return plan
