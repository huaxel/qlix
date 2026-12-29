"""Reload one explicitly authorized app, independently of script or sheet edits."""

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
from .dsl.compiler import compile_spec_to_dict
from .dsl.field_audit import collect_fields
from .dsl.planner import load_plan_json
from .dsl.spec import QlikSpecError, parse_spec
from .engine.client import Document, EngineSession
from .engine.load_script import get_script, save_script
from .engine.reload import ReloadRejectedError, ReloadUncertainError, reload_open_document
from .exit_codes import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK
from .manifest import load_manifest
from .policy import (
    RELOAD,
    ResolvedTarget,
    TargetRequest,
    direct_endpoint,
    direct_sessions,
    resolve_target,
)
from .progress import Progress
from .script_apply import verify_review
from .stoppable import run_stoppable


class ReloadCheckError(ValueError):
    """The target or model did not match the reviewed constraints."""


async def _check_script(session: EngineSession, document: Document, expected: str) -> None:
    actual = sha256((await get_script(session, document.handle)).encode("utf-8")).hexdigest()
    if actual != expected:
        raise ReloadCheckError("The app script no longer matches the reviewed digest.")


async def _check_fields(document: Document, fields: tuple[str, ...]) -> None:
    missing = 0
    for field in fields:
        if not await document.field_exists(field):
            missing += 1
    if missing:
        raise ReloadCheckError(f"The model is missing {missing} required field(s).")


def require_blank_model(layout: dict[str, Any], tables: dict[str, Any]) -> None:
    """Require positive evidence of a blank app; absent flags are not evidence.

    Qlik Sense omits ``qHasData`` and ``qIsOpenedWithoutData`` from the layout of
    a never-reloaded app instead of reporting ``false``. An empty
    ``GetTablesAndKeys`` inventory is then the evidence that no data is loaded.
    """
    table_list = tables.get("qtr")
    if (
        layout.get("qHasData") not in (None, False)
        or layout.get("qIsOpenedWithoutData") not in (None, False)
        or layout.get("qLastReloadTime") not in (None, "")
        or not isinstance(table_list, list)
        or table_list
        or tables.get("qk")
    ):
        raise ReloadCheckError(
            "First reload requires a fully opened app with no data or reload timestamp."
        )


async def _reload_time(document: Document) -> str:
    value = (await document.get_app_layout()).get("qLastReloadTime")
    if not isinstance(value, str) or not value:
        raise ReloadCheckError("Engine did not report the last reload time.")
    return value


async def _execute(
    target: ResolvedTarget,
    plan: dict[str, Any],
    fields: tuple[str, ...],
    directory: Path,
    *,
    expected_before: str | None = None,
    first_reload_claim: Path | None = None,
    progress: Callable[[str], None] = lambda _: None,
    on_attempt: Callable[[], None] | None = None,
) -> dict[str, Any]:
    endpoint = direct_endpoint(target)
    app = str(target.app_id)
    binding = {"endpoint": endpoint, "appId": app}
    if plan["target"] != binding:
        raise ReloadCheckError("The reviewed plan does not match the reload endpoint and app.")
    expected = plan["candidateScriptSha256"]
    record = {"target": binding, "planHash": plan["planHash"], "scriptSha256": expected}
    journal = directory / "journal.json"

    def checkpoint(stage: str) -> None:
        durable_json(journal, {**record, "stage": stage}, replace=journal.exists())

    def on_progress(finished: bool, errors: int) -> None:
        state = "finished; checking result" if finished else "running"
        progress(f"Engine reload: {state} (reported errors: {errors})")

    if first_reload_claim is not None and expected_before is not None:
        raise ReloadCheckError("First reload cannot carry a previous reload timestamp.")

    with direct_sessions(target, RELOAD) as connect:
        # Another run may have claimed the receipt since review. The later
        # no-clobber install remains authoritative even if this precheck passes.
        if first_reload_claim is not None and os.path.lexists(first_reload_claim):
            raise FileExistsError(f"First reload already attempted. Inspect {first_reload_claim}.")
        async with connect() as session:
            document = await session.open_doc(app)

            async def check_basis(expected_time: str | None) -> str | None:
                if first_reload_claim is not None:
                    require_blank_model(
                        await document.get_app_layout(), await document.get_tables_and_keys()
                    )
                    stamp = None
                else:
                    stamp = await _reload_time(document)
                    if expected_time is not None and stamp != expected_time:
                        raise ReloadCheckError(
                            "The app was reloaded after review; no reload attempted."
                        )
                await _check_script(session, document, expected)
                return stamp

            before = await check_basis(expected_before)

            async def admit_reload() -> None:
                # The setup RPC can take time. Neither the run nor the one-shot
                # receipt is consumed until the review still matches after it.
                await check_basis(before)
                if on_attempt is not None:
                    on_attempt()
                checkpoint("reload_attempted")
                progress("Waiting for the Engine reload result")
                if first_reload_claim is not None:
                    durable_json(first_reload_claim, {**record, "status": "attempted"})

            await reload_open_document(
                session, document.handle, before_reload=admit_reload, on_progress=on_progress
            )
            checkpoint("reload_acknowledged")
            progress("Reload acknowledged; checking fields and reload time")
            await _check_fields(document, fields)
            after = await _reload_time(document)
            if after == before:
                raise ReloadCheckError("Reload time did not advance; no save attempted.")
            checkpoint("save_attempted")
            await _check_script(session, document, expected)
            progress("Saving the reloaded app")
            await save_script(session, document.handle)
            checkpoint("save_acknowledged")
        progress("Reopening the saved app for verification")
        async with connect() as session:
            document = await session.open_doc(app)
            await _check_script(session, document, expected)
            if await _reload_time(document) != after:
                raise ReloadCheckError("Reopened app did not report the saved reload time.")
            await _check_fields(document, fields)
        record["lastReloadTime"] = after
        checkpoint("verified")
    return {
        **record,
        "status": "verified",
        "checkedFields": len(fields),
        "reloaded": True,
        "saved": True,
    }


def run(args: argparse.Namespace) -> int:
    progress = Progress(args.progress)
    progress("Checking reviewed reload plan and target")
    directory: Path | None = None
    try:
        manifest = load_manifest(args.manifest)
        requested = manifest.targets.get(args.target)
        if requested is None:
            raise ValueError(f"Qlikfile has no target {args.target!r}.")
        plan = verify_review(requested.script.read_bytes(), load_plan_json(args.review_plan))
        if plan["status"] != "noop" or args.confirm_plan != plan["planHash"]:
            raise ReloadCheckError(
                "Reload requires the exact hash of a reviewed no-op script plan."
            )
        target = resolve_target(
            TargetRequest(requested.name, requested.connection, requested.app),
            manifest_path=args.manifest,
            operation=RELOAD,
        )
        if plan["target"] != {"endpoint": direct_endpoint(target), "appId": str(target.app_id)}:
            raise ReloadCheckError("The reviewed plan does not match the reload endpoint and app.")
        spec = parse_spec(requested.sheets.read_text(encoding="utf-8"))
        compile_spec_to_dict(spec)
        fields = tuple(sorted({use.name for use in collect_fields(spec)}))
        parent = args.artifacts_dir.resolve(strict=True)
        path = parent / uuid.uuid4().hex
        path.mkdir(mode=0o700)
        directory = path
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        durable_json(directory / "reviewed-plan.json", plan)
        report = run_stoppable(_execute(target, plan, fields, directory, progress=progress))
        progress("Reload saved and verified")
        print(json.dumps({**report, "artifacts": str(directory)}, indent=2))
        return EXIT_OK
    except ReloadCheckError as exc:
        code, error = EXIT_CHECK_FAILED, str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        code = EXIT_ERROR
        error = (
            str(exc)
            if isinstance(
                exc,
                (ValueError, OSError, QlikSpecError, ReloadRejectedError, ReloadUncertainError),
            )
            else f"Reload stopped ({type(exc).__name__})."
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
                    if directory is not None
                    else {}
                ),
            }
        ),
        file=sys.stderr,
    )
    return code
