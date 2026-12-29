"""Bind the existing guarded frontend runtime to a policy-scoped PEM target."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

from .artifacts import durable_json
from .checks import check_frontend_spec
from .dsl.compiler import compile_spec
from .dsl.expression_structure import ExpressionStructureError
from .dsl.planner import canonical_json, load_plan_json, plan_frontend
from .dsl.runtime import (
    PreflightError,
    apply_frontend,
    capture_live,
    inspection_documents,
    require_live_supported,
)
from .dsl.spec import FrontendSpec, QlikSpecError, parse_spec
from .engine.client import Document, EngineSession
from .engine.load_script import get_script
from .exit_codes import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK
from .frontend_apply import RecoveryJournal
from .manifest import load_manifest
from .policy import (
    FRONTEND_APPLY,
    FRONTEND_RETIRE,
    READ,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    direct_sessions,
    frontend_plan_capabilities,
    open_direct_session,
    resolve_target,
)
from .script_identity import script_digest
from .stoppable import run_stoppable


class ReviewError(ValueError):
    """The review or the observed app does not match the requested change."""


class _ExpressionsRejected(ReviewError):
    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__("Engine rejected frontend expressions or dependencies. No review written.")
        self.report = report


def _binding(target: ResolvedTarget) -> dict[str, str]:
    return {"appId": str(target.app_id), "endpoint": direct_endpoint(target)}


async def _model_state(session: EngineSession, doc: Document, digest: str) -> str:
    actual = script_digest(await get_script(session, doc.handle))
    if actual != digest:
        raise ReviewError("Saved app script does not match the tracked script.")
    timestamp = (await doc.get_app_layout()).get("qLastReloadTime")
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise ReviewError("Engine did not report the last reload time.")
    return timestamp


def build_frontend_review(
    spec: FrontendSpec,
    binding: dict[str, str],
    digest: str,
    timestamp: str,
    snapshot: dict[str, Any],
    library: dict[str, Any],
    baseline: dict[str, Any] | None,
) -> dict[str, Any]:
    plan = plan_frontend(
        spec, snapshot, app_id=binding["appId"], library_snapshot=library, baseline=baseline
    )
    body = {
        "schemaVersion": 1,
        "kind": "qlix/frontend-review",
        "target": binding,
        "scriptSha256": digest,
        "lastReloadTime": timestamp,
        "snapshot": snapshot,
        "library": library,
        "baseline": baseline,
        "plan": plan,
    }
    return {**body, "reviewHash": sha256(canonical_json(body).encode("utf-8")).hexdigest()}


async def _plan(
    target: ResolvedTarget,
    spec: FrontendSpec,
    digest: str,
    baseline: dict[str, Any] | None,
    *,
    check_expressions: bool = False,
) -> dict[str, Any]:
    if check_expressions:
        compile_spec(spec)  # Reject definite local errors before connecting.
    binding = _binding(target)
    async with open_direct_session(target, READ) as session:
        doc = await session.open_doc(binding["appId"])
        timestamp = await _model_state(session, doc, digest)
        if check_expressions:
            report = await check_frontend_spec(doc, spec)
            if await _model_state(session, doc, digest) != timestamp:
                raise ReviewError("App reloaded while checking frontend expressions.")
            if not report["valid"]:
                raise _ExpressionsRejected(report)
        snapshot, library = inspection_documents(await capture_live(doc), binding["appId"])
        if await _model_state(session, doc, digest) != timestamp:
            raise ReviewError("App reloaded while the frontend snapshot was captured.")
    return build_frontend_review(spec, binding, digest, timestamp, snapshot, library, baseline)


def _verify(
    spec: FrontendSpec, target: ResolvedTarget, digest: str, review: dict[str, Any], confirm: str
) -> None:
    timestamp, snapshot, library, baseline = (
        review.get(key) for key in ("lastReloadTime", "snapshot", "library", "baseline")
    )
    if (
        review.get("target") != _binding(target)
        or review.get("scriptSha256") != digest
        or not isinstance(timestamp, str)
        or not timestamp.strip()
        or not isinstance(snapshot, dict)
        or not isinstance(library, dict)
        or (baseline is not None and not isinstance(baseline, dict))
    ):
        raise ReviewError(
            "Frontend review does not match the endpoint, app, script, or snapshot contract."
        )
    computed = build_frontend_review(
        spec, _binding(target), digest, timestamp, snapshot, library, baseline
    )
    if (
        canonical_json(computed) != canonical_json(review)
        or computed["reviewHash"] != confirm
        or computed["plan"]["status"] != "reviewable"
    ):
        raise ReviewError("Apply requires the exact conflict-free frontend review and hash.")


def _apply_operation(review: object) -> str:
    plan = review.get("plan") if isinstance(review, dict) else None
    capabilities = frontend_plan_capabilities(plan if isinstance(plan, dict) else {})
    return FRONTEND_RETIRE if capabilities == frozenset({FRONTEND_RETIRE}) else FRONTEND_APPLY


async def _apply(
    target: ResolvedTarget,
    spec: FrontendSpec,
    review: dict[str, Any],
    directory: Path,
    *,
    progress: Callable[[str], None] = lambda _: None,
    on_prepared: Callable[[], None] | None = None,
) -> dict[str, Any]:
    capabilities = frontend_plan_capabilities(review["plan"])
    for operation in sorted(capabilities):
        target.require_operation(operation)
    lease_operation = (
        FRONTEND_RETIRE if capabilities == frozenset({FRONTEND_RETIRE}) else FRONTEND_APPLY
    )
    binding = _binding(target)
    journal = RecoveryJournal(directory, binding["endpoint"])

    def checkpoint(record: dict[str, Any]) -> None:
        if record["status"] == "prepared" and on_prepared is not None:
            # Claim the combined phase only after its read-only admission passes.
            on_prepared()
        if record["status"] == "verified":
            # The runtime verified its own session only; no ownership evidence yet.
            record = {k: v for k, v in record.items() if k != "baseline"}
            record["status"] = "reopen-unverified"
        journal.checkpoint(record)
        if record["status"] == "prepared":
            counts = review["plan"]["summary"]
            planned = f"{counts['create']} to create, {counts['update']} to update"
            if counts.get("retire", 0):
                planned += f", {counts['retire']} to retire"
            progress(f"Recovery backup ready; planned entities: {planned}")
        elif record["status"] == "mutating":
            attempts = record["attempts"]
            last = attempts[-1]
            if last["status"] == "verified":
                progress(f"Write {len(attempts)} passed readback ({last['action']} {last['kind']})")

    with direct_sessions(target, lease_operation) as connect:
        progress("Checking live frontend against the reviewed plan")
        async with connect() as session:
            doc = await session.open_doc(binding["appId"])

            async def verify_target() -> None:
                if (
                    await _model_state(session, doc, review["scriptSha256"])
                    != review["lastReloadTime"]
                ):
                    raise ReviewError("App reload time changed after frontend review.")

            await verify_target()
            result = await apply_frontend(
                doc,
                spec,
                review["snapshot"],
                app_id=binding["appId"],
                reviewed_plan=review["plan"],
                confirm_plan=review["plan"]["planHash"],
                checkpoint=checkpoint,
                baseline=review["baseline"],
                library_snapshot=review["library"],
                verify_target=verify_target,
                progress=progress,
            )
        progress("Reopening the app to verify the frontend against the plan")
        # Verify the reviewed outcome from a new session before publishing ownership evidence.
        async with connect() as session:
            doc = await session.open_doc(binding["appId"])
            if await _model_state(session, doc, review["scriptSha256"]) != review["lastReloadTime"]:
                raise ReviewError("The app data model changed before frontend reopen verification.")
            snapshot, library = inspection_documents(
                await capture_live(doc, progress=progress), binding["appId"]
            )
            if await _model_state(session, doc, review["scriptSha256"]) != review["lastReloadTime"]:
                raise ReviewError("The app data model changed during frontend reopen verification.")
            if snapshot["modelFields"] != review["snapshot"]["modelFields"]:
                raise ReviewError("Reopened app field inventory differs from the frontend review.")
            replay = plan_frontend(
                spec,
                snapshot,
                app_id=binding["appId"],
                baseline=result["baseline"],
                library_snapshot=library,
            )
            if replay["status"] != "reviewable" or any(
                row["action"] != "noop" for row in replay["entities"]
            ):
                raise ReviewError(
                    "Reopened app did not match the saved frontend; inspect recovery artifacts."
                )
        durable_json(directory / "baseline.json", result["baseline"])
        journal.checkpoint(result)
        progress("Reopen check passed; ownership baseline written")
        return {"status": "verified", "saved": result["saved"], "reviewHash": review["reviewHash"]}


def run(args: argparse.Namespace) -> int:
    directory: Path | None = None
    try:
        manifest = load_manifest(args.manifest)
        declared = manifest.targets.get(args.target)
        if declared is None:
            raise ValueError(f"Qlikfile has no target {args.target!r}.")
        planning = args.app_op == "frontend-plan"
        review = None if planning else load_plan_json(args.review_plan)
        target = resolve_target(
            TargetRequest(declared.name, declared.connection, declared.app),
            manifest_path=args.manifest,
            operation=READ if planning else _apply_operation(review),
        )
        spec = parse_spec(declared.sheets)
        require_live_supported(spec)
        digest = script_digest(declared.script.read_bytes().decode("utf-8"))
        if planning:
            if args.output.exists() or args.output.is_symlink():
                raise FileExistsError(f"Artifact already exists: {args.output}")
            baseline = load_plan_json(args.baseline) if args.baseline else None
            review = run_stoppable(
                _plan(target, spec, digest, baseline, check_expressions=args.check_expressions)
            )
            durable_json(args.output, review)
            plan = review["plan"]
            print(
                json.dumps(
                    {
                        "status": plan["status"],
                        "summary": plan["summary"],
                        "reviewHash": review["reviewHash"],
                        "output": str(args.output),
                    },
                    indent=2,
                )
            )
            return EXIT_OK if plan["status"] == "reviewable" else EXIT_CHECK_FAILED
        assert isinstance(review, dict)
        _verify(spec, target, digest, review, args.confirm_plan)
        for operation in sorted(frontend_plan_capabilities(review["plan"])):
            target.require_operation(operation)
        parent = args.artifacts_dir.resolve(strict=True)
        path = parent / uuid.uuid4().hex
        path.mkdir(mode=0o700)
        directory = path
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        durable_json(directory / "reviewed-frontend.json", review)
        result = run_stoppable(_apply(target, spec, review, directory))
        print(json.dumps({**result, "artifacts": str(directory)}, indent=2))
        return EXIT_OK
    except _ExpressionsRejected as exc:
        print(json.dumps({"status": "expressions_rejected", "checks": exc.report}, indent=2))
        return EXIT_CHECK_FAILED
    except (ReviewError, PreflightError, ExpressionStructureError) as exc:
        code = EXIT_CHECK_FAILED
        error = exc.public_reason if isinstance(exc, PreflightError) else str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        code = EXIT_ERROR
        error = (
            str(exc)
            if isinstance(exc, (ValueError, OSError, QlikSpecError))
            else f"Frontend stopped ({type(exc).__name__})."
        )
    print(
        json.dumps(
            {
                "error": error,
                **(
                    {
                        "artifacts": str(directory),
                        "recovery": "Inspect the journal and live state before retrying; no rollback.",
                    }
                    if directory
                    else {}
                ),
            }
        ),
        file=sys.stderr,
    )
    return code
