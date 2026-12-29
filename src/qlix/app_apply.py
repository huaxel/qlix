"""Run exactly one approved deploy phase; persist verified transitions before resuming."""

from __future__ import annotations

import argparse
import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any

from . import app_frontend, app_reload, broker, script_apply
from .app_create import CreationReceiptError, creation_evidence, first_reload_claim
from .artifacts import durable_json
from .dsl.field_audit import collect_fields
from .dsl.planner import canonical_json, load_plan_json
from .dsl.runtime import PreflightError, require_live_supported
from .dsl.spec import QlikSpecError, parse_spec
from .engine.reload import ReloadRejectedError, ReloadUncertainError
from .exit_codes import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK
from .manifest import load_manifest
from .policy import (
    FRONTEND_APPLY,
    FRONTEND_RETIRE,
    RELOAD,
    SCRIPT_SAVE,
    TargetRequest,
    direct_endpoint,
    frontend_plan_capabilities,
    resolve_target,
)
from .progress import Progress
from .stoppable import run_stoppable

_OPERATION = {"script": SCRIPT_SAVE, "reload": RELOAD, "frontend": FRONTEND_APPLY}


def _hash(value: object) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _review(
    report: dict[str, Any], confirm: str, binding: dict[str, str], script: bytes, sheet: bytes
) -> tuple[dict[str, Any], str | None]:
    stored_hash = report.get("planHash")
    if (
        report.get("kind") != "qlix/app-plan"
        or report.get("schemaVersion") != 1
        or stored_hash != confirm
        or stored_hash != _hash({k: v for k, v in report.items() if k != "planHash"})
    ):
        raise app_frontend.ReviewError("Use the exact reviewed combined app plan hash.")
    if report.get("target") != binding or report.get("sourceSha256") != {
        "script": sha256(script).hexdigest(),
        "sheets": sha256(sheet).hexdigest(),
    }:
        raise app_frontend.ReviewError("App plan does not match the target or tracked sources.")
    reviewed_script, observed = report.get("scriptPlan"), report.get("observed")
    if not isinstance(reviewed_script, dict) or not isinstance(observed, dict):
        raise app_frontend.ReviewError("App plan lacks its observed script state or script review.")
    script_plan = script_apply.verify_review(script, reviewed_script)
    stamp = observed.get("lastReloadTime")
    if (
        script_plan["target"] != binding
        or observed.get("scriptSha256") != script_plan["observedScriptSha256"]
        or (stamp is not None and (not isinstance(stamp, str) or not stamp.strip()))
    ):
        raise app_frontend.ReviewError("App plan observations do not match the reviewed script.")
    return script_plan, stamp


def _transition(
    previous: dict[str, Any] | None,
    phase: str,
    stamp: str | None,
    script_status: str,
    origin: dict[str, Any],
    *,
    first_reload: bool = False,
) -> None:
    if previous is not None:
        if any(previous.get(key) != value for key, value in origin.items()):
            raise app_frontend.ReviewError(
                "Run directory is bound to another app or source revision."
            )
        if previous.get("status") != "verified":
            raise app_frontend.ReviewError(
                "Prior phase is not verified; inspect recovery records. No retry attempted."
            )
    prior_phase = previous.get("phase") if previous is not None else None
    if phase == "script" and (previous is not None or script_status != "changed"):
        raise app_frontend.ReviewError(
            "Script phase requires a new run and a reviewed script change."
        )
    if phase == "reload" and (
        prior_phase != "script" or script_status != "noop" or (stamp is None and not first_reload)
    ):
        raise app_frontend.ReviewError(
            "Reload requires a verified script phase and a fresh no-op script plan with a reload marker or acknowledged creation receipt."
        )
    if phase == "frontend":
        if script_status != "noop" or stamp is None or prior_phase not in {None, "reload"}:
            raise app_frontend.ReviewError(
                "Frontend requires a current review or a fresh review after verified reload."
            )
        if previous is not None and stamp != previous.get("lastReloadTime"):
            raise app_frontend.ReviewError(
                "Frontend review does not reflect this run's verified reload."
            )


def run(args: argparse.Namespace) -> int:
    progress = Progress(args.progress)
    progress("Checking reviewed plan, target and permissions")
    directory: Path | None = None
    lock: int | None = None
    try:
        manifest = load_manifest(args.manifest)
        declared = manifest.targets.get(args.target)
        if declared is None:
            raise ValueError(f"Qlikfile has no target {args.target!r}.")
        phase = args.phase
        report = load_plan_json(args.review_plan)
        operation = _OPERATION[phase]
        if phase == "frontend":
            reviewed_frontend = report.get("frontendReview")
            reviewed_plan = (
                reviewed_frontend.get("plan") if isinstance(reviewed_frontend, dict) else None
            )
            capabilities = frontend_plan_capabilities(
                reviewed_plan if isinstance(reviewed_plan, dict) else {}
            )
            operation = (
                FRONTEND_RETIRE if capabilities == frozenset({FRONTEND_RETIRE}) else FRONTEND_APPLY
            )
        target = resolve_target(
            TargetRequest(declared.name, declared.connection, declared.app),
            manifest_path=args.manifest,
            operation=operation,
        )
        script, sheet = declared.script.read_bytes(), declared.sheets.read_bytes()
        binding = {"appId": str(target.app_id), "endpoint": direct_endpoint(target)}
        script_plan, stamp = _review(report, args.confirm_plan, binding, script, sheet)
        first_reload = "firstReload" in report
        claim = None
        if first_reload:
            evidence = report["firstReload"]
            source = evidence.get("creationTarget") if isinstance(evidence, dict) else None
            if (
                phase != "reload"
                or stamp is not None
                or not isinstance(source, str)
                or report.get("phases", {}).get("reload") != "first_reload"
                or evidence != creation_evidence(target, source)
            ):
                raise app_frontend.ReviewError(
                    "First-reload review does not match the creation receipt or phase."
                )
            claim = first_reload_claim(target, source)
        frontend = report.get("frontendReview")
        spec = parse_spec(sheet.decode("utf-8"))
        require_live_supported(spec)
        if phase == "frontend":
            if not isinstance(frontend, dict) or frontend.get("lastReloadTime") != stamp:
                raise app_frontend.ReviewError("This app plan lacks a current frontend review.")
            frontend_hash = frontend.get("reviewHash")
            if not isinstance(frontend_hash, str):
                raise app_frontend.ReviewError("The frontend review has no valid hash.")
            app_frontend._verify(
                spec,
                target,
                script_plan["candidateScriptSha256"],
                frontend,
                frontend_hash,
            )
            for capability in sorted(frontend_plan_capabilities(frontend["plan"])):
                target.require_operation(capability)
        directory = args.run_dir.absolute()
        if not directory.is_dir():
            raise ValueError("Create an empty private --run-dir before applying.")
        broker.private_dir(directory)
        lock = broker.lock(directory / ".apply.lock")
        state_path = directory / "run.json"
        previous = load_plan_json(state_path) if state_path.exists() else None
        origin = {"schemaVersion": 1, "target": binding, "sourceSha256": report["sourceSha256"]}
        _transition(
            previous, phase, stamp, script_plan["status"], origin, first_reload=first_reload
        )
        phase_directory = directory / phase
        if os.path.lexists(phase_directory):
            raise FileExistsError(
                f"Phase path already exists: {phase_directory}. Inspect it before retrying."
            )
        record = {**origin, "phase": phase, "status": "started", "planHash": args.confirm_plan}

        def start_phase() -> None:
            # Both locks are held. Claim before dispatch, never on a frontend preflight refusal.
            phase_directory.mkdir(mode=0o700)
            durable_json(phase_directory / "reviewed-app-plan.json", report)
            durable_json(state_path, record, replace=previous is not None)
            progress(f"Running approved {phase} phase; recovery journal started")

        if phase == "script":
            result = run_stoppable(
                script_apply._apply_direct(
                    script,
                    script_plan,
                    phase_directory,
                    target,
                    progress=progress,
                    on_leased=start_phase,
                )
            )
        elif phase == "reload":
            fields = tuple(sorted({use.name for use in collect_fields(spec)}))
            result = run_stoppable(
                app_reload._execute(
                    target,
                    script_plan,
                    fields,
                    phase_directory,
                    expected_before=stamp,
                    first_reload_claim=claim,
                    progress=progress,
                    on_attempt=start_phase,
                )
            )
        else:
            assert isinstance(frontend, dict)
            result = run_stoppable(
                app_frontend._apply(
                    target,
                    spec,
                    frontend,
                    phase_directory,
                    progress=progress,
                    on_prepared=start_phase,
                )
            )
        if result.get("status") != "verified":
            raise RuntimeError("The phase did not report a verified result.")
        durable_json(
            state_path,
            {**record, "status": "verified", "lastReloadTime": result.get("lastReloadTime")},
            replace=True,
        )
        progress(f"Verified {phase} phase; " + ("saved" if result["saved"] else "no save needed"))
        print(
            json.dumps(
                {
                    "phase": phase,
                    "status": "verified",
                    "saved": result["saved"],
                    "runDirectory": str(directory),
                },
                indent=2,
            )
        )
        return EXIT_OK
    except (
        app_frontend.ReviewError,
        app_reload.ReloadCheckError,
        CreationReceiptError,
        PreflightError,
    ) as exc:
        code = EXIT_CHECK_FAILED
        error = exc.public_reason if isinstance(exc, PreflightError) else str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        code = EXIT_ERROR
        error = (
            str(exc)
            if isinstance(
                exc,
                (ValueError, OSError, QlikSpecError, ReloadRejectedError, ReloadUncertainError),
            )
            else f"Deployment stopped ({type(exc).__name__})."
        )
    finally:
        if lock is not None:
            os.close(lock)
    print(
        json.dumps(
            {
                "error": error,
                **(
                    {
                        "runDirectory": str(directory),
                        "recovery": "Inspect run.json and phase journals before retrying; no rollback.",
                    }
                    if directory
                    else {}
                ),
            }
        ),
        file=sys.stderr,
    )
    return code
