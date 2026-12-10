"""Create missing document variables only from a policy-pinned payload."""

import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from uuid import uuid4

from .engine.client import Document, EngineSession
from .engine.inspection import list_variables
from .manifest import load_manifest
from .policy import (
    VARIABLE_CREATE,
    DirectWriteBusyError,
    ResolvedTarget,
    TargetRequest,
    direct_sessions,
    resolve_target,
)


def reviewed(target: ResolvedTarget, data: bytes) -> dict[str, str]:
    target.require_operation(VARIABLE_CREATE)
    if hashlib.sha256(data).hexdigest() != target.variable_create_sha256:
        raise ValueError("Variable payload differs from trusted grant.")
    try:
        p = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("Invalid variable payload JSON.") from None
    if (
        not isinstance(p, dict)
        or set(p) != {"targetAppId", "variables"}
        or p["targetAppId"] != str(target.app_id)
        or not isinstance(p["variables"], list)
        or not 1 <= len(p["variables"]) <= 64
    ):
        raise ValueError("Invalid variable payload or target.")
    result: dict[str, str] = {}
    seen: set[str] = set()
    for row in p["variables"]:
        if not isinstance(row, dict) or set(row) != {"name", "definition"}:
            raise ValueError("Invalid variable entry.")
        name, definition = row["name"], row["definition"]
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", name)
            or not isinstance(definition, str)
            or name.casefold() in seen
        ):
            raise ValueError("Invalid or duplicate variable.")
        seen.add(name.casefold())
        result[name] = definition
    return result


class _SaveUnverifiedError(RuntimeError):
    """The Engine acknowledged DoSave, but the reopened outcome was not verified."""


async def _definitions_match(
    session: EngineSession, doc: Document, variables: dict[str, str]
) -> bool:
    observed = {
        row["name"]: row["definition"]
        for row in await list_variables(session, doc)
        if not row.get("scriptCreated")
    }
    return all(observed.get(name) == definition for name, definition in variables.items())


async def create(session: EngineSession, doc: Document, variables: dict[str, str]) -> None:
    """Create and save once in the writing session; the caller must verify after reopening."""
    existing = {v["name"].casefold() for v in await list_variables(session, doc)}
    for name in variables:
        if name.casefold() in existing or await doc.variable_exists(name):
            raise ValueError("A requested variable already exists; no write attempted.")
    for name, definition in variables.items():
        result = await session.rpc(
            doc.handle,
            "CreateVariableEx",
            [
                {
                    "qInfo": {"qId": str(uuid4()), "qType": "variable"},
                    "qName": name,
                    "qDefinition": definition,
                }
            ],
        )
        returned = result.get("qReturn") if isinstance(result, dict) else None
        handle = returned.get("qHandle") if isinstance(returned, dict) else None
        if type(handle) is not int or handle <= 0:
            raise ValueError("Creation unacknowledged; inspect before retrying.")
    if not await _definitions_match(session, doc, variables):
        raise ValueError("Variable readback mismatch; save not attempted.")
    await doc.do_save()


async def run(manifest: Path, target_name: str, payload: Path) -> None:
    req = load_manifest(manifest).targets.get(target_name)
    if req is None:
        raise ValueError("The Qlikfile does not declare the requested target.")
    target = resolve_target(
        TargetRequest(req.name, req.connection, req.app),
        manifest_path=manifest,
        operation=VARIABLE_CREATE,
    )
    values = reviewed(target, payload.read_bytes())
    app = str(target.app_id)
    acknowledged = False
    with direct_sessions(target, VARIABLE_CREATE) as connect:
        try:
            async with connect() as writer:
                await create(writer, await writer.open_doc(app), values)
                acknowledged = True
            async with connect() as reader:
                verified = await _definitions_match(reader, await reader.open_doc(app), values)
        except Exception as exc:
            if acknowledged:
                # Includes writer cleanup and a failure to open the verification session.
                raise _SaveUnverifiedError from exc
            raise
        if not verified:
            raise _SaveUnverifiedError


def run_command(manifest: Path, target_name: str, payload: Path) -> int:
    try:
        asyncio.run(run(manifest, target_name, payload))
    except DirectWriteBusyError:
        message = "Endpoint is busy; no variables were created."
    except _SaveUnverifiedError:
        message = (
            "Save acknowledged, but the requested definitions could not be verified after reopen; "
            "inspect the target before retrying."
        )
    except Exception as exc:
        # Do not echo definitions, server responses, or credential paths.
        message = (
            f"Variable creation stopped ({type(exc).__name__}); inspect the target before retrying."
        )
    else:
        print(json.dumps({"status": "created"}))
        return 0
    print(json.dumps({"error": message}), file=sys.stderr)
    return 1
