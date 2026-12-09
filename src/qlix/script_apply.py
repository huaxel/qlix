"""Apply an exactly reviewed script plan without reloading the app."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from . import broker
from .artifacts import durable_bytes, durable_json
from .checks import check_script
from .dsl.planner import PlanningError, canonical_json, load_plan_json
from .engine.client import (
    EngineSession,
    QlikEngineError,
    QlikSessionLimitError,
    browser_page,
    engine_session,
)
from .engine.load_script import get_script, save_script, set_script
from .policy import SCRIPT_SAVE, ResolvedTarget, direct_endpoint, open_direct_session
from .script_plan import plan_script, resolve_script_target
from .stoppable import StopRequested, run_stoppable


def verify_review(candidate: bytes, reviewed: dict[str, Any]) -> dict[str, Any]:
    target = reviewed.get("target")
    if not isinstance(target, dict) or not isinstance(target.get("appId"), str):
        raise ValueError("Reviewed script plan has no target app UUID.")
    syntax_checked = reviewed.get("syntaxChecked")
    if type(syntax_checked) is not bool:
        raise ValueError("Reviewed script plan has an invalid syntax marker.")
    computed = plan_script(
        candidate,
        uuid.UUID(target["appId"]),
        {
            "appId": target["appId"],
            "endpoint": target.get("endpoint"),
            "sha256": reviewed.get("observedScriptSha256"),
        },
        syntax_checked=syntax_checked,
    )
    if canonical_json(computed) != canonical_json(reviewed):
        raise ValueError("Reviewed script plan does not match the candidate or its plan hash.")
    return computed


def _digest(script: str) -> str:
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


async def _apply(candidate: bytes, plan: dict[str, Any], directory: Path) -> dict[str, Any]:
    target, app = plan["target"]["endpoint"], plan["target"]["appId"]
    await broker.browser_environment()
    async with browser_page(target):
        return await apply_with_sessions(
            candidate, plan, directory, lambda: engine_session(target, app)
        )


async def _apply_direct(
    candidate: bytes,
    plan: dict[str, Any],
    directory: Path,
    target: ResolvedTarget,
    *,
    progress: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    target.require_operation(SCRIPT_SAVE)
    endpoint = direct_endpoint(target)
    if plan["target"] != {"endpoint": endpoint, "appId": str(target.app_id)}:
        raise ValueError("Reviewed script plan does not match the direct endpoint and app.")
    lease = broker.lock_endpoint(endpoint)
    try:
        return await apply_with_sessions(
            candidate,
            plan,
            directory,
            lambda: open_direct_session(target, SCRIPT_SAVE),
            progress=progress,
        )
    except QlikSessionLimitError:
        broker.note_session_limit(endpoint)
        raise
    finally:
        os.close(lease)


def prepare_brokered_script(
    req: dict[str, Any], endpoint: str, app: str
) -> tuple[bytes, dict[str, Any], Path]:
    text, reviewed = req.get("script"), req.get("reviewed")
    if not isinstance(text, str) or not isinstance(reviewed, dict):
        raise ValueError("Invalid brokered script apply input.")
    candidate = text.encode("utf-8")
    plan = verify_review(candidate, reviewed)
    if plan["target"] != {"endpoint": endpoint, "appId": app}:
        raise ValueError("Reviewed script plan does not match the broker endpoint and app.")
    if req.get("confirm") != plan["planHash"]:
        raise ValueError("Broker requires the exact reviewed script plan hash.")
    directory = broker.recovery_directory(req.get("recovery_dir"))
    durable_json(directory / "reviewed-plan.json", plan)
    return candidate, plan, directory


async def apply_with_sessions(
    candidate: bytes,
    plan: dict[str, Any],
    directory: Path,
    session_context: Callable[[], AbstractAsyncContextManager[EngineSession]],
    *,
    progress: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    app = plan["target"]["appId"]
    observed, desired = plan["observedScriptSha256"], plan["candidateScriptSha256"]
    script = candidate.decode("utf-8")
    journal = directory / "journal.json"
    record = {"planHash": plan["planHash"], "target": plan["target"], "reloaded": False}

    def checkpoint(stage: str) -> None:
        durable_json(journal, {**record, "stage": stage}, replace=journal.exists())

    if plan["status"] == "changed":
        progress("Checking candidate script syntax in a temporary session app")
        # Use the reviewed route, but don't open the persistent app in this session.
        async with session_context() as session:
            syntax = await check_script(session, script)
            if syntax.get("valid") is not True or syntax.get("scriptSha256") != desired:
                raise ValueError("Transient syntax check did not validate the reviewed candidate.")
    progress("Checking live script against the review")
    async with session_context() as session:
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
        progress("Previous script backed up; setting the reviewed script")
        await set_script(session, doc.handle, script)
        if _digest(await get_script(session, doc.handle)) != desired:
            raise ValueError("Engine script readback did not match; save not attempted.")
        checkpoint("save_attempted")
        if _digest(await get_script(session, doc.handle)) != desired:
            raise ValueError("Engine script changed before save; save not attempted.")
        progress("Script readback matched; saving the app")
        await save_script(session, doc.handle)
        checkpoint("save_acknowledged")
    progress("Save acknowledged; reopening the app to verify the script")
    async with session_context() as session:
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
        target = None
        if args.target is not None:
            if args.base_url is not None or args.connection is not None:
                raise ValueError("--target cannot be combined with --base-url or --connection.")
            target = resolve_script_target(
                args.target, args.qlikfile or Path("Qlikfile.toml"), args.file, SCRIPT_SAVE
            )
            if plan["target"] != {"endpoint": direct_endpoint(target), "appId": str(target.app_id)}:
                raise ValueError("Reviewed script plan does not match the direct endpoint and app.")
        else:
            if args.qlikfile is not None:
                raise ValueError("--qlikfile requires --target.")
            if not args.base_url or broker.endpoint(args.base_url) != plan["target"]["endpoint"]:
                raise ValueError("Live apply requires --base-url matching the reviewed endpoint.")
        if args.artifacts_dir is None:
            raise ValueError("Live apply requires --artifacts-dir for private recovery files.")
        parent = args.artifacts_dir.resolve(strict=True)
        run_directory = parent / uuid.uuid4().hex
        run_directory.mkdir(mode=0o700, exist_ok=False)
        directory = run_directory
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if args.connection:
            result = broker.ask(
                args.connection,
                timeout=300,
                op="apply_script",
                app=plan["target"]["appId"],
                script=candidate.decode("utf-8"),
                reviewed=plan,
                confirm=args.confirm_plan,
                recovery_dir=str(directory),
            )
        else:
            durable_json(directory / "reviewed-plan.json", plan)
            result = run_stoppable(
                _apply_direct(candidate, plan, directory, target)
                if target is not None
                else _apply(candidate, plan, directory)
            )
        print(json.dumps({**result, "artifacts": str(directory)}, indent=2))
        return 0
    except QlikSessionLimitError:
        error = "Engine refused the session; endpoint cooldown started."
    except (PlanningError, ValueError, OSError, QlikEngineError, StopRequested) as exc:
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
