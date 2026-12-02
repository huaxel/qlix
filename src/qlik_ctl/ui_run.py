"""Invoke the packaged UI runner with an explicit, trusted local browser driver."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .artifacts import durable_json


def run_ui(manifest: Path, driver: Path, output: Path) -> dict[str, Any]:
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Artifact already exists: {output}")
    if not output.parent.is_dir():
        raise ValueError("Report parent directory must exist.")
    if not manifest.is_file() or not driver.is_file() or driver.suffix != ".mjs":
        raise ValueError("Provide an existing manifest and a trusted local .mjs driver.")
    node = shutil.which("node")
    if node is None:
        raise ValueError("Node.js is required for UI acceptance.")
    runner = Path(__file__).with_name("dsl") / "ui_run.mjs"
    result = subprocess.run(
        [node, str(runner), str(manifest.resolve()), str(driver.resolve())],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    try:
        report = json.loads(result.stdout) if result.returncode == 0 else None
    except (UnicodeDecodeError, ValueError):
        report = None
    if not isinstance(report, dict) or type(report.get("passed")) is not bool:
        raise ValueError("UI runner failed to return a report; check the manifest and driver.")
    durable_json(output, report)
    return {"passed": report["passed"], "output": str(output)}
