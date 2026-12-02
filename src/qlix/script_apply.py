"""Apply an exactly reviewed script plan without reloading the app."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from . import broker
from .artifacts import durable_bytes, durable_json
from .checks import check_script
from .dsl.planner import PlanningError, canonical_json, load_plan_json
from .engine.client import QlikSessionLimitError, browser_page, engine_session
from .engine.load_script import get_script, save_script, set_script
from .script_plan import plan_script


def verify_review(candidate: bytes, reviewed: dict[str, Any]) -> dict[str, Any]:
    target = reviewed.get("target")
    if not isinstance(target, dict) or not isinstance(target.get("appId"), str):
        raise ValueError("Reviewed script plan has no target app UUID.")
    computed = plan_script(
        candidate,
        uuid.UUID(target["appId"]),
        {
            "appId": target["appId"],
            "endpoint": target.get("endpoint"),
            "sha256": reviewed.get("observedScriptSha256"),
        },
    )
    if canonical_json(computed) != canonical_json(reviewed):
        raise ValueError("Reviewed script plan does not match the candidate or its plan hash.")
    return computed


def _digest(script: str) -> str:
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


async def _apply(candidate: bytes, plan: dict[str, Any], directory: Path) -> dict[str, Any]:
    target, app = plan["target"]["endpoint"], plan["target"]["appId"]
    observed, desired = plan["observedScriptSha256"], plan["candidateScriptSha256"]
    script = candidate.decode("utf-8")
    journal = directory / "journal.json"
    record = {"planHash": plan["planHash"], "target": plan["target"], "reloaded": False}

    def checkpoint(stage: str) -> None:
        durable_json(journal, {**record, "stage": stage}, replace=journal.exists())

    await broker.browser_environment()
    async with browser_page(target):
        if plan["status"] == "changed":
            # Anchor the proxy route, but don't open the persistent app in this session.
            async with engine_session(target, app) as session:
                syntax = await check_script(session, script)
                if syntax.get("valid") is not True or syntax.get("scriptSha256") != desired:
                    raise ValueError(
                        "Transient syntax check did not validate the reviewed candidate."
                    )
        async with engine_session(target, app) as session:
            doc = await session.open_doc(app)
            before = await get_script(session, doc.handle)
            if _digest(before) != observed:
                raise ValueError("Live script changed after review; no write attempted.")
            if plan["status"] == "noop":
                checkpoint("verified_noop")
                return {**record, "status": "noop", "saved": False}
            durable_bytes(directory / "before.qvs", before.encode("utf-8"))
            checkpoint("set_script_attempted")
            if _digest(await get_script(session, doc.handle)) != observed:
                raise ValueError("Live script changed during backup; no SetScript call sent.")
            await set_script(session, doc.handle, script)
            if _digest(await get_script(session, doc.handle)) != desired:
                raise ValueError("Engine script readback did not match; save not attempted.")
            checkpoint("save_attempted")
            if _digest(await get_script(session, doc.handle)) != desired:
                raise ValueError("Engine script changed before save; save not attempted.")
            await save_script(session, doc.handle)
            checkpoint("save_acknowledged")
        async with engine_session(target, app) as session:
            doc = await session.open_doc(app)
            if _digest(await get_script(session, doc.handle)) != desired:
                raise ValueError("Reopened app script did not match the reviewed candidate.")
        checkpoint("verified")
    return {**record, "status": "verified", "saved": True}


def run(args: argparse.Namespace) -> int:
    directory: Path | None = None
    try:
        if args.apply != bool(args.confirm_plan):
            raise ValueError("Use --apply and --confirm-plan together; omit both for preview.")
        candidate = args.file.read_bytes()
        plan = verify_review(candidate, load_plan_json(args.review_plan))
        if not args.apply:
            print(json.dumps({**plan, "mode": "offline-preview"}, indent=2))
            return 0
        if args.confirm_plan != plan["planHash"]:
            raise ValueError("Live apply requires the exact reviewed plan hash.")
        if not args.base_url or broker.endpoint(args.base_url) != plan["target"]["endpoint"]:
            raise ValueError("Live apply requires --base-url matching the reviewed endpoint.")
        if args.artifacts_dir is None:
            raise ValueError("Live apply requires --artifacts-dir for private recovery files.")
        target = plan["target"]["endpoint"]
        try:
            lock = broker.lock_endpoint(target)
        except BlockingIOError:
            raise ValueError(
                "Another local broker or apply holds this endpoint; coordinate before applying."
            ) from None
        try:
            parent = args.artifacts_dir.resolve(strict=True)
            run_directory = parent / uuid.uuid4().hex
            run_directory.mkdir(mode=0o700, exist_ok=False)
            directory = run_directory
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            durable_json(directory / "reviewed-plan.json", plan)
            try:
                result = asyncio.run(_apply(candidate, plan, directory))
            except QlikSessionLimitError:
                broker.note_session_limit(target)
                raise ValueError("Engine refused the session; endpoint cooldown started.") from None
        finally:
            os.close(lock)
        print(json.dumps({**result, "artifacts": str(directory)}, indent=2))
        return 0
    except (PlanningError, ValueError, OSError) as exc:
        error = str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        error = f"Script apply stopped ({type(exc).__name__})."
    print(
        json.dumps(
            {
                "error": error,
                **(
                    {
                        "artifacts": str(directory),
                        "recovery": "Inspect journal and live state; no automatic rollback.",
                    }
                    if directory is not None
                    else {}
                ),
            }
        ),
        file=sys.stderr,
    )
    return 1
