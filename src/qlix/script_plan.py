"""Bind exact candidate bytes and an observed live script hash to one Qlik target."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from .broker import endpoint
from .engine.certificate import canonical_engine_endpoint
from .engine.load_script import get_script
from .manifest import load_manifest
from .policy import (
    READ,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    open_direct_session,
    resolve_target,
)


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


async def direct_plan_basis(target: ResolvedTarget) -> dict[str, Any]:
    base = direct_endpoint(target)
    async with open_direct_session(target, READ) as session:
        document = await session.open_doc(str(target.app_id))
        live = await get_script(session, document.handle)
    return {
        "appId": str(target.app_id),
        "endpoint": base,
        "sha256": hashlib.sha256(live.encode("utf-8")).hexdigest(),
    }


def _canonical_endpoint(value: str) -> str:
    if value.startswith("wss://"):
        return canonical_engine_endpoint(value)
    return endpoint(value)


def plan_script(candidate: bytes, app: UUID, observed: Mapping[str, Any]) -> dict[str, Any]:
    """Produce review evidence, not authorization or a syntax/reload verdict."""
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
    candidate_digest = hashlib.sha256(candidate).hexdigest()
    plan: dict[str, Any] = {
        "schemaVersion": 1,
        "kind": "qlix/script-plan",
        "target": {"appId": str(app), "endpoint": target},
        "observedScriptSha256": live_digest,
        "candidateScriptSha256": candidate_digest,
        "candidateBytes": len(candidate),
        "status": "noop" if candidate_digest == live_digest else "changed",
        "syntaxChecked": False,
        "reloaded": False,
        "saved": False,
    }
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    plan["planHash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return plan
