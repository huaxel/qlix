"""Guarded Qlik frontend apply: default offline dry-run; explicit confirmed live writes."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from . import broker
from .artifacts import durable_json
from .dsl.planner import (
    canonical_json,
    load_plan_json,
    plan_frontend,
)
from .dsl.runtime import apply_frontend, require_live_supported
from .dsl.spec import FrontendSpec, QlikSpecError, parse_spec
from .engine.client import QlikSessionLimitError, engine_session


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


def run(args: argparse.Namespace) -> int:
    run_directory: Path | None = None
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
        try:
            lock = broker.lock_endpoint(args.base_url)
        except BlockingIOError:
            raise ValueError(
                "Another local broker or apply holds this endpoint; coordinate before applying."
            ) from None
        try:
            # Only now, after explicit confirmation, create private recovery artifacts.
            run_directory = args.artifacts_dir.resolve() / uuid.uuid4().hex
            run_directory.mkdir(parents=True, mode=0o700, exist_ok=False)
            journal = RecoveryJournal(run_directory, args.base_url)
            try:
                result = asyncio.run(
                    execute(args, spec, snapshot, reviewed, baseline, library, journal)
                )
            except QlikSessionLimitError:
                broker.note_session_limit(args.base_url)
                raise ValueError("Engine refused the session; endpoint cooldown started.") from None
            durable_json(run_directory / "baseline.json", result["baseline"])
        finally:
            os.close(lock)
        print(f"Verified frontend; saved={result['saved']}; recovery/baseline: {run_directory}")
        return 0
    except (QlikSpecError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except Exception as exc:
        # Never echo arbitrary backend response bodies. A timeout is not a rollback.
        print(f"Engine/apply failure ({type(exc).__name__}).", file=sys.stderr)
    if run_directory is not None:
        print(
            f"Inspect recovery artifacts and live state: {run_directory}; no automatic rollback.",
            file=sys.stderr,
        )
    return 1
