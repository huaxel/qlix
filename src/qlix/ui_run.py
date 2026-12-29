"""Invoke the packaged UI runner with an explicit, trusted local browser driver."""

import asyncio
import json
import os
import shutil
import signal
from contextlib import suppress
from pathlib import Path
from typing import Any

from .artifacts import durable_json
from .stoppable import StopRequested, run_stoppable

DEFAULT_TIMEOUT_SECONDS = 600.0


async def _run_node(
    node: str, runner: Path, manifest: Path, driver: Path, timeout_seconds: float
) -> tuple[bytes, int]:
    process = await asyncio.create_subprocess_exec(
        node,
        str(runner),
        str(manifest.resolve()),
        str(driver.resolve()),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout, _ = await process.communicate()
    except BaseException:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
        raise
    return stdout, process.returncode if process.returncode is not None else 1


def run_ui(
    manifest: Path,
    driver: Path,
    output: Path,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {output}")
    if not output.parent.is_dir():
        raise ValueError("Report parent directory must exist.")
    if not manifest.is_file() or not driver.is_file() or driver.suffix != ".mjs":
        raise ValueError("Provide an existing manifest and a trusted local .mjs driver.")
    if timeout_seconds <= 0:
        raise ValueError("UI runner timeout must be positive.")
    node = shutil.which("node")
    if node is None:
        raise ValueError("Node.js is required for UI acceptance.")
    runner = Path(__file__).with_name("dsl") / "ui_run.mjs"
    try:
        stdout, returncode = run_stoppable(
            _run_node(node, runner, manifest, driver, timeout_seconds)
        )
    except StopRequested as exc:
        raise ValueError(f"UI runner stopped: {exc}") from None
    except TimeoutError:
        raise ValueError(
            f"UI runner exceeded its {timeout_seconds:g}s deadline; driver killed."
        ) from None
    try:
        report = json.loads(stdout) if returncode == 0 else None
    except (UnicodeDecodeError, ValueError):
        report = None
    if not isinstance(report, dict) or type(report.get("passed")) is not bool:
        raise ValueError("UI runner failed to return a report; check the manifest and driver.")
    durable_json(output, report)
    return {"passed": report["passed"], "output": str(output)}
