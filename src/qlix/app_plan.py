"""Read-only combined QVS and frontend planning with an explicit reload boundary."""

from __future__ import annotations

import argparse
import json
from hashlib import sha256
from typing import Any

from .app_create import creation_evidence
from .app_frontend import ReviewError, build_frontend_review
from .app_reload import require_blank_model
from .artifacts import durable_json
from .dsl.compiler import compile_spec_to_dict
from .dsl.field_audit import collect_fields
from .dsl.planner import canonical_json, load_plan_json
from .dsl.runtime import capture_live, inspection_documents, require_live_supported
from .dsl.spec import parse_spec
from .engine.client import Document, EngineSession, QlikEngineError
from .engine.load_script import get_script
from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK
from .manifest import load_manifest
from .policy import (
    READ,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    open_direct_session,
    resolve_target,
)
from .script_plan import plan_script
from .stoppable import StopRequested, run_stoppable


async def _observe(session: EngineSession, doc: Document) -> tuple[str, str | None]:
    digest = sha256((await get_script(session, doc.handle)).encode("utf-8")).hexdigest()
    stamp = (await doc.get_app_layout()).get("qLastReloadTime")
    return digest, stamp if isinstance(stamp, str) and stamp.strip() else None


async def plan_app(
    target: ResolvedTarget,
    script: bytes,
    sheet_source: bytes,
    baseline: dict[str, Any] | None,
    *,
    first_reload_from: str | None = None,
) -> dict[str, Any]:
    spec = parse_spec(sheet_source.decode("utf-8"))
    compile_spec_to_dict(spec)
    require_live_supported(spec)
    endpoint = direct_endpoint(target)
    app = str(target.app_id)
    binding = {"appId": app, "endpoint": endpoint}
    first_reload = (
        creation_evidence(target, first_reload_from) if first_reload_from is not None else None
    )
    if first_reload is not None and baseline is not None:
        raise ReviewError("First reload does not accept a frontend ownership baseline.")
    frontend = None
    missing: list[str] = []
    async with open_direct_session(target, READ) as session:
        doc = await session.open_doc(app)
        observed, timestamp = await _observe(session, doc)
        script_plan = plan_script(script, target.app_id, {**binding, "sha256": observed})
        if first_reload is not None:
            if script_plan["status"] != "noop" or timestamp is not None:
                raise ReviewError(
                    "First reload requires a saved matching script and no prior reload timestamp."
                )
            require_blank_model(await doc.get_app_layout(), await doc.get_tables_and_keys())
            if await _observe(session, doc) != (observed, timestamp):
                raise ReviewError("The app changed during first-reload review.")
            status, reload_step, frontend_step = "needs_review", "first_reload", "deferred"
        elif script_plan["status"] == "changed":
            status, reload_step, frontend_step = "needs_review", "after_script_save", "deferred"
        elif timestamp is None:
            status, reload_step, frontend_step = "blocked", "unverified", "no_reload_marker"
        else:
            snapshot, library = inspection_documents(await capture_live(doc), app)
            if await _observe(session, doc) != (observed, timestamp):
                raise ReviewError(
                    "Script or reload time changed while planning; re-inspect before review."
                )
            names = set(snapshot["modelFields"])
            missing = sorted(
                {use.location for use in collect_fields(spec) if use.name not in names}
            )
            if missing:
                status, reload_step, frontend_step = "blocked", "unverified", "missing_fields"
            else:
                frontend = build_frontend_review(
                    spec, binding, observed, timestamp, snapshot, library, baseline
                )
                summary = frontend["plan"]["summary"]
                if frontend["plan"]["status"] != "reviewable":
                    status, frontend_step = "blocked", "conflicts"
                elif summary["create"] or summary["update"]:
                    status, frontend_step = "needs_review", "reviewable"
                else:
                    status, frontend_step = "no_changes_observed", "noop"
                reload_step = "unverified"
    report = {
        "schemaVersion": 1,
        "kind": "qlix/app-plan",
        "status": status,
        "target": binding,
        "sourceSha256": {
            "script": sha256(script).hexdigest(),
            "sheets": sha256(sheet_source).hexdigest(),
        },
        "observed": {"scriptSha256": observed, "lastReloadTime": timestamp},
        **({"firstReload": first_reload} if first_reload is not None else {}),
        "phases": {
            "script": script_plan["status"],
            "reload": reload_step,
            "frontend": frontend_step,
        },
        "scriptPlan": script_plan,
        "frontendReview": frontend,
        "missingFieldLocations": missing,
    }
    return {**report, "planHash": sha256(canonical_json(report).encode("utf-8")).hexdigest()}


def run(args: argparse.Namespace) -> int:
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {args.output}")
    manifest = load_manifest(args.manifest)
    requested = manifest.targets.get(args.target)
    if requested is None:
        raise ValueError(f"Qlikfile has no target {args.target!r}.")
    baseline = load_plan_json(args.baseline) if args.baseline else None
    target = resolve_target(
        TargetRequest(requested.name, requested.connection, requested.app),
        manifest_path=args.manifest,
    )
    try:
        report = run_stoppable(
            plan_app(
                target,
                requested.script.read_bytes(),
                requested.sheets.read_bytes(),
                baseline,
                first_reload_from=args.first_reload_from,
            )
        )
    except (QlikEngineError, ReviewError, StopRequested) as exc:
        raise ValueError(str(exc)) from exc
    durable_json(args.output, report)
    print(
        json.dumps(
            {key: report[key] for key in ("status", "phases", "planHash")}
            | {"output": str(args.output)},
            indent=2,
        )
    )
    return EXIT_CHECK_FAILED if report["status"] == "blocked" else EXIT_OK
