"""Guarded Qlik frontend apply: default offline dry-run; explicit confirmed live writes."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import broker
from .artifacts import durable_json
from .dsl.planner import (
    canonical_json,
    load_plan_json,
    plan_frontend,
)
from .dsl.runtime import PreflightError, apply_frontend, require_live_supported
from .dsl.spec import FrontendSpec, QlikSpecError, parse_spec
from .engine.client import QlikSessionLimitError, engine_session
from .stoppable import StopRequested, run_stoppable


class RecoveryJournal:
    def __init__(self, directory: Path, endpoint: str | None = None) -> None:
        self.endpoint = endpoint
        self.directory = directory
        self.started = False

    def checkpoint(self, record: dict[str, Any]) -> None:
        if self.endpoint is not None:
            record["endpoint"] = self.endpoint
        if not self.started:
            durable_json(self.directory / "backup.json", record["backup"])
            self.started = True
        durable_json(self.directory / "journal.json", record, replace=True)


async def execute(
    args: argparse.Namespace,
    spec: FrontendSpec,
    snapshot: dict[str, Any],
    reviewed: dict[str, Any],
    baseline: dict[str, Any] | None,
    library: dict[str, Any] | None,
    journal: RecoveryJournal,
) -> dict[str, Any]:
    await broker.browser_environment()
    async with engine_session(args.base_url, args.app_id) as session:
        doc = await session.open_doc(args.app_id)
        return await apply_frontend(
            doc,
            spec,
            snapshot,
            app_id=args.app_id,
            reviewed_plan=reviewed,
            confirm_plan=args.confirm_plan,
            checkpoint=journal.checkpoint,
            baseline=baseline,
            library_snapshot=library,
        )


@dataclass(frozen=True)
class BrokeredApply:
    spec: FrontendSpec
    snapshot: dict[str, Any]
    reviewed: dict[str, Any]
    baseline: dict[str, Any] | None
    library: dict[str, Any] | None
    confirm: str
    app: str
    journal: RecoveryJournal


def prepare_brokered_apply(req: dict[str, Any], endpoint: str, app: str) -> BrokeredApply:
    if req.get("endpoint") != endpoint:
        raise ValueError("Broker endpoint does not match the confirmed apply target.")
    spec_data, snapshot, reviewed = (req.get(key) for key in ("spec", "snapshot", "reviewed"))
    baseline, library = req.get("baseline"), req.get("library")
    confirm, path = req.get("confirm"), req.get("recovery_dir")
    if (
        not isinstance(spec_data, dict)
        or not isinstance(snapshot, dict)
        or not isinstance(reviewed, dict)
        or any(item is not None and not isinstance(item, dict) for item in (baseline, library))
        or not isinstance(confirm, str)
        or not isinstance(path, str)
    ):
        raise ValueError("Invalid brokered frontend apply input.")
    spec = parse_spec(spec_data)
    require_live_supported(spec)
    computed = plan_frontend(
        spec, snapshot, app_id=app, baseline=baseline, library_snapshot=library
    )
    if (
        computed["status"] != "reviewable"
        or confirm != computed["planHash"]
        or canonical_json(computed) != canonical_json(reviewed)
    ):
        raise ValueError("Broker requires the exact conflict-free reviewed plan.")
    directory = broker.recovery_directory(path)
    return BrokeredApply(
        spec,
        snapshot,
        reviewed,
        baseline,
        library,
        confirm,
        app,
        RecoveryJournal(directory, endpoint),
    )


async def brokered_apply(doc: Any, prepared: BrokeredApply) -> dict[str, Any]:
    try:
        result = await apply_frontend(
            doc,
            prepared.spec,
            prepared.snapshot,
            app_id=prepared.app,
            reviewed_plan=prepared.reviewed,
            confirm_plan=prepared.confirm,
            checkpoint=prepared.journal.checkpoint,
            baseline=prepared.baseline,
            library_snapshot=prepared.library,
        )
    except PreflightError as exc:
        raise ValueError(exc.public_reason) from None
    durable_json(prepared.journal.directory / "baseline.json", result["baseline"])
    return {"saved": result["saved"]}


def run(args: argparse.Namespace) -> int:
    run_directory: Path | None = None
    # A lost broker reply means the broker may still be writing into run_directory.
    broker_outcome_unknown = False
    try:
        args.app_id = str(args.app)
        if args.apply:
            if not args.base_url or args.artifacts_dir is None:
                raise ValueError("Live apply requires --base-url and --artifacts-dir.")
            args.base_url = broker.endpoint(args.base_url)
        if args.apply != bool(args.confirm_plan):
            raise ValueError(
                "Use --apply and --confirm-plan together; neither is needed for dry-run."
            )
        spec = parse_spec(args.spec)
        snapshot, reviewed = load_plan_json(args.snapshot), load_plan_json(args.review_plan)
        baseline = load_plan_json(args.baseline) if args.baseline else None
        library = load_plan_json(args.library_snapshot) if args.library_snapshot else None
        computed = plan_frontend(
            spec, snapshot, app_id=args.app_id, baseline=baseline, library_snapshot=library
        )
        if canonical_json(computed) != canonical_json(reviewed):
            raise ValueError(
                "Reviewed plan differs from regenerated inputs; produce and review a new plan."
            )
        if not args.apply:
            print(json.dumps(computed, ensure_ascii=False, indent=2))
            return 2 if computed["status"] == "conflicts" else 0
        if computed["status"] != "reviewable" or args.confirm_plan != computed["planHash"]:
            raise ValueError(
                "Live apply requires a conflict-free plan and its exact reviewed planHash."
            )
        require_live_supported(spec)
        if not args.connection and any(
            isinstance(entity, dict) and entity.get("action") == "retire"
            for entity in computed.get("entities", [])
        ):
            # The in-process browser route has no policy or broker scope, so it
            # cannot honour the separate retirement grant. Refuse before writing.
            raise ValueError(
                "Sheet retirement needs a separate grant. Use --connection NAME with a "
                "broker started with --frontend-retire-app APP_UUID, or `qlix app apply` "
                "with the frontend_retire policy capability."
            )
        # Only now, after explicit confirmation, create private recovery artifacts.
        run_directory = args.artifacts_dir.resolve() / uuid.uuid4().hex
        run_directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        journal = RecoveryJournal(run_directory, args.base_url)
        if args.connection:
            try:
                result = broker.ask(
                    args.connection,
                    timeout=300,
                    op="apply_frontend",
                    app=args.app_id,
                    endpoint=args.base_url,
                    spec=spec.model_dump(mode="json"),
                    snapshot=snapshot,
                    reviewed=reviewed,
                    baseline=baseline,
                    library=library,
                    confirm=args.confirm_plan,
                    recovery_dir=str(run_directory),
                )
            except (OSError, KeyboardInterrupt):
                broker_outcome_unknown = True
                raise
        else:
            result = run_stoppable(
                execute(args, spec, snapshot, reviewed, baseline, library, journal)
            )
            durable_json(run_directory / "baseline.json", result["baseline"])
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "status": "verified",
                        "appId": args.app_id,
                        "planHash": args.confirm_plan,
                        "saved": result["saved"],
                        "recoveryDirectory": str(run_directory),
                        "baseline": str(run_directory / "baseline.json"),
                    },
                    indent=2,
                )
            )
        else:
            print(f"Verified frontend; saved={result['saved']}; recovery/baseline: {run_directory}")
        return 0
    except QlikSessionLimitError:
        print("Error: Engine refused the session; endpoint cooldown started.", file=sys.stderr)
    except (QlikSpecError, OSError, ValueError, StopRequested) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        if broker_outcome_unknown:
            print(
                "Error: interrupted while waiting for the broker; apply outcome is unknown.",
                file=sys.stderr,
            )
        else:
            print("Error: interrupted; cleanup ran.", file=sys.stderr)
    except Exception as exc:
        # Never echo arbitrary backend response bodies. A timeout is not a rollback.
        print(f"Engine/apply failure ({type(exc).__name__}).", file=sys.stderr)
    if run_directory is not None:
        if not broker_outcome_unknown and _remove_if_empty(run_directory):
            # The backup is journaled before the first write, so empty means none was attempted.
            print(
                "No recovery artifacts were written; no persistent write attempted.",
                file=sys.stderr,
            )
        else:
            print(
                f"Inspect recovery artifacts and live state: {run_directory}; no automatic rollback.",
                file=sys.stderr,
            )
    return 1


def _remove_if_empty(directory: Path) -> bool:
    try:
        directory.rmdir()  # atomic: fails if anything was written
    except OSError:
        return False
    return True
