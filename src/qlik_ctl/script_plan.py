"""Bind exact candidate bytes and an observed live script hash to one Qlik target."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from .broker import endpoint


def plan_script(candidate: bytes, app: UUID, observed: Mapping[str, Any]) -> dict[str, Any]:
    """Produce review evidence, not authorization or a syntax/reload verdict."""
    candidate.decode("utf-8")  # Refuse candidates that cannot be sent as exact UTF-8 later.
    if not candidate.strip():
        raise ValueError("Candidate script is empty.")
    if observed.get("appId") != str(app):
        raise ValueError("Observed script hash is bound to another app.")
    target = observed.get("endpoint")
    live_digest = observed.get("sha256")
    if not isinstance(target, str) or endpoint(target) != target:
        raise ValueError("Observed script hash is missing a canonical endpoint.")
    if not isinstance(live_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", live_digest):
        raise ValueError("Observed script hash is invalid.")
    candidate_digest = hashlib.sha256(candidate).hexdigest()
    plan: dict[str, Any] = {
        "schemaVersion": 1,
        "kind": "qlik-ctl/script-plan",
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
