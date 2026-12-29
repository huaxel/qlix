"""Read-only combined QVS and frontend planning with an explicit reload boundary."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from .app_create import creation_evidence
from .app_frontend import ReviewError, build_frontend_review
from .app_reload import require_blank_model
from .artifacts import durable_json
from .checks import check_frontend_spec
from .dsl.compiler import compile_spec_to_dict
from .dsl.expression_structure import ExpressionStructureError
from .dsl.field_audit import collect_fields
from .dsl.planner import canonical_json, explain_update_causes, load_plan_json
from .dsl.runtime import capture_live, inspection_documents, require_live_supported
from .dsl.spec import parse_spec
from .engine.client import Document, EngineSession, QlikEngineError
from .engine.load_script import get_script
from .exit_codes import EXIT_CHECK_FAILED, EXIT_OK
from .manifest import load_manifest
from .policy import (
    READ,
    RELOAD,
    SCRIPT_SAVE,
    SCRIPT_SYNTAX,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    frontend_plan_capabilities,
    open_direct_session,
    resolve_target,
)
from .progress import Progress
from .script_identity import script_digest
from .script_plan import ScriptSyntaxRejected, check_direct_script_syntax, plan_script
from .stoppable import StopRequested, run_stoppable


async def _observe(session: EngineSession, doc: Document) -> tuple[str, str | None]:
    digest = script_digest(await get_script(session, doc.handle))
    stamp = (await doc.get_app_layout()).get("qLastReloadTime")
    return digest, stamp if isinstance(stamp, str) and stamp.strip() else None


async def plan_app(
    target: ResolvedTarget,
    script: bytes,
    sheet_source: bytes,
    baseline: dict[str, Any] | None,
    *,
    first_reload_from: str | None = None,
    check_expressions: bool = False,
    check_script_syntax: bool = False,
    progress: Callable[[str], None] = lambda _: None,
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
    frontend_checks: dict[str, Any] | None = {"status": "deferred"} if check_expressions else None
    missing: list[str] = []
    if check_script_syntax:
        progress("Checking candidate script syntax in a temporary session app")
        await check_direct_script_syntax(target, script)
    progress("Connecting to Qlik for read-only planning")
    async with open_direct_session(target, READ) as session:
        doc = await session.open_doc(app)
        progress("Checking script and reload state")
        observed, timestamp = await _observe(session, doc)
        script_plan = plan_script(
            script,
            target.app_id,
            {**binding, "sha256": observed},
            syntax_checked=check_script_syntax,
        )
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
            progress("Reading frontend objects and master items")
            snapshot, library = inspection_documents(
                await capture_live(doc, progress=progress), app
            )
            if await _observe(session, doc) != (observed, timestamp):
                raise ReviewError(
                    "Script or reload time changed while planning; re-inspect before review."
                )
            names = set(snapshot["modelFields"])
            missing = sorted(
                {use.location for use in collect_fields(spec) if use.name not in names}
            )
            if check_expressions and not missing:
                progress("Checking Qlik formulas and dependencies against the loaded model")
                values = await check_frontend_spec(doc, spec)
                if await _observe(session, doc) != (observed, timestamp):
                    raise ReviewError("Script or reload time changed during expression validation.")
                frontend_checks = {
                    "status": "accepted" if values["valid"] else "rejected",
                    **values,
                }
            if missing:
                status, reload_step, frontend_step = "blocked", "unverified", "missing_fields"
            elif frontend_checks is not None and frontend_checks["status"] == "rejected":
                status, reload_step, frontend_step = "blocked", "unverified", "expressions_rejected"
            else:
                progress("Comparing frontend with the desired YAML")
                frontend = build_frontend_review(
                    spec, binding, observed, timestamp, snapshot, library, baseline
                )
                summary = frontend["plan"]["summary"]
                if frontend["plan"]["status"] != "reviewable":
                    status, frontend_step = "blocked", "conflicts"
                elif summary["create"] or summary["update"] or summary.get("retire"):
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
        **({"frontendChecks": frontend_checks} if frontend_checks is not None else {}),
    }
    return {**report, "planHash": sha256(canonical_json(report).encode("utf-8")).hexdigest()}


def explain_plan(
    report: dict[str, Any], target: ResolvedTarget, manifest: Path, output: Path
) -> str:
    """Explain what this review can support; no write, approval or run validation."""
    phases = report["phases"]
    lines = [
        f"Target: {target.name} ({report['target']['appId']}, direct PEM)",
        f"Endpoint: {report['target']['endpoint']}",
        f"Review: {output} ({report['status']})",
        f"Confirm with the combined plan hash: {report['planHash']}",
        f"Script: {phases['script']}; reload: {phases['reload']}; frontend: {phases['frontend']}",
    ]
    if report.get("scriptPlan", {}).get("syntaxChecked") is True:
        lines.append("Script syntax: accepted in a temporary Engine app.")
    compiler_upgrade = False
    if report["frontendReview"] is not None:
        counts = report["frontendReview"]["plan"]["summary"]
        lines.append(
            "Frontend: "
            + ", ".join(
                f"{counts.get(key, 0)} {key}"
                for key in ("create", "update", "retire", "noop", "conflict")
            )
        )
        if counts["update"] and phases["frontend"] == "reviewable":
            for key, cause in explain_update_causes(report["frontendReview"]).items():
                lines.append(f"  {ascii(key)}: {cause}")
                compiler_upgrade |= cause.startswith("compiler upgrade")
    lines.append(
        "Not verified by this plan: browser rendering or which script produced the loaded model."
    )
    phase = None
    if report["status"] == "blocked":
        reason = {
            "no_reload_marker": "No reload marker; a blank app needs an acknowledged first-reload review.",
            "missing_fields": f"{len(report['missingFieldLocations'])} field reference location(s) are missing; inspect the review and the loaded model.",
            "conflicts": "Inspect adoption or ownership drift in the frontend review.",
            "expressions_rejected": "The loaded model rejected frontend formulas or dependencies; see frontendChecks.",
        }.get(phases["frontend"], "Inspect the private review.")
        lines.append(f"Blocked: {reason} No frontend apply suggested.")
    elif phases["script"] == "changed":
        phase = "script"
        lines.append(
            "Use a new empty private RUN directory; save first, then plan the reload again."
        )
    elif phases["reload"] == "first_reload":
        phase = "reload"
        lines.append("Use the same private RUN directory as the verified script save.")
    elif phases["frontend"] == "reviewable" and compiler_upgrade:
        lines.append(
            "No apply command suggested: this review includes compiler-generated changes. "
            "For a routine YAML edit, plan with the compiler that produced the baseline. "
            "If migrating, review and approve the full compiler upgrade scope explicitly."
        )
    elif phases["frontend"] == "reviewable":
        phase = "frontend"
        lines.append(
            "For a frontend-only change, use a new empty private RUN directory. "
            "If deploying a script change, use this phase only after its verified reload in the same RUN directory."
        )
    else:
        lines.append(
            "No script or frontend change observed. This does not certify reload provenance."
        )
    if phases["reload"] == "unverified":
        lines.append(
            "If a script phase just ran, review reload separately using that run's verified state."
        )
    if phase is not None:
        required_capabilities = (
            frontend_plan_capabilities(report["frontendReview"]["plan"])
            if phase == "frontend"
            else frozenset(({"script": SCRIPT_SAVE, "reload": RELOAD}[phase],))
        )
        missing_capabilities = sorted(
            capability
            for capability in required_capabilities
            if capability not in target.capabilities
        )
        if missing_capabilities:
            lines.append(
                "No apply command suggested: trusted policy does not grant "
                f"{missing_capabilities[0]}."
            )
        else:
            flags = shlex.join(
                [
                    "qlix",
                    "app",
                    "apply",
                    "--target",
                    target.name,
                    "--phase",
                    phase,
                    f"--review-plan={output}",
                    "--confirm-plan",
                    report["planHash"],
                ]
            )
            # Keep flags before '--' so a manifest path starting with '-' is still positional.
            command = f'{flags} --run-dir "$RUN" -- {shlex.quote(str(manifest))}'
            lines.extend(("After reviewing this exact plan and approving the phase:", command))
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {args.output}")
    progress = Progress(args.progress)
    progress("Reading manifest and target binding")
    manifest = load_manifest(args.manifest)
    requested = manifest.targets.get(args.target)
    if requested is None:
        raise ValueError(f"Qlikfile has no target {args.target!r}.")
    baseline = load_plan_json(args.baseline) if args.baseline else None
    target = resolve_target(
        TargetRequest(requested.name, requested.connection, requested.app),
        manifest_path=args.manifest,
        operation=SCRIPT_SYNTAX if args.check_script_syntax else READ,
    )
    try:
        report = run_stoppable(
            plan_app(
                target,
                requested.script.read_bytes(),
                requested.sheets.read_bytes(),
                baseline,
                first_reload_from=args.first_reload_from,
                check_expressions=args.check_expressions,
                check_script_syntax=args.check_script_syntax,
                progress=progress,
            )
        )
    except ScriptSyntaxRejected as exc:
        print(json.dumps(exc.as_report(), indent=2))
        return EXIT_CHECK_FAILED
    except (ExpressionStructureError, QlikEngineError, ReviewError, StopRequested) as exc:
        raise ValueError(str(exc)) from exc
    durable_json(args.output, report)
    progress(f"Review written: {report['status']}")
    print(
        json.dumps(
            {key: report[key] for key in ("status", "phases", "planHash")}
            | {"output": str(args.output)},
            indent=2,
        )
    )
    if args.explain:
        print(explain_plan(report, target, args.manifest, args.output), file=sys.stderr)
    return EXIT_CHECK_FAILED if report["status"] == "blocked" else EXIT_OK
