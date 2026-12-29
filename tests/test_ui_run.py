import json
import shutil
import time
from pathlib import Path

import pytest

from qlix.cli import main
from qlix.ui_run import run_ui

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
APP = "00000000-0000-0000-0000-000000000001"
BASE = "https://example.invalid/proxy"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_runner_requires_valid_manifest_before_loading_driver(tmp_path, capsys):
    manifest, driver, report = (tmp_path / name for name in ("manifest", "driver.mjs", "report"))
    marker = tmp_path / "driver-loaded"
    driver.write_text(
        'import {writeFileSync} from "node:fs";\n'
        f'writeFileSync({json.dumps(str(marker))}, "loaded");\n'
        "export async function withTab(target, run) {\n"
        f'  if (target.appId !== "{APP}" || target.baseUrl !== "{BASE}") throw Error();\n'
        '  await run({playwright: {evaluate: async () => "https://other.invalid",\n'
        "    locator: () => ({}), getByText: () => ({isVisible: async () => false})}});\n"
        "}\n"
    )
    manifest.write_text("{}")
    args = ["dsl", "ui-run", str(manifest), "--driver", str(driver), "--output", str(report)]
    assert main(args) == 1
    assert not marker.exists() and not report.exists()
    assert (
        main(
            [
                "dsl",
                "ui-manifest",
                str(EXAMPLES / "synthetic-smoke.yaml"),
                str(EXAMPLES / "synthetic-smoke-ui.yaml"),
                "--base-url",
                BASE,
                "--app",
                APP,
                "--output",
                str(tmp_path / "valid.json"),
            ]
        )
        == 0
    )
    (tmp_path / "valid.json").replace(manifest)
    capsys.readouterr()
    assert main(args) == 1  # Real runner refused an unrelated starting page.
    assert marker.exists()
    assert json.loads(capsys.readouterr().out)["passed"] is False
    assert json.loads(report.read_text())["error"] == "unauthorized_start_route"
    assert report.stat().st_mode & 0o777 == 0o600
    marker.unlink()
    assert main(args) == 1
    assert not marker.exists()  # An existing output never starts a browser driver.


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_runner_timeout_kills_a_hung_driver(tmp_path):
    manifest, driver, report = (tmp_path / name for name in ("manifest", "driver.mjs", "report"))
    assert (
        main(
            [
                "dsl",
                "ui-manifest",
                str(EXAMPLES / "synthetic-smoke.yaml"),
                str(EXAMPLES / "synthetic-smoke-ui.yaml"),
                "--base-url",
                BASE,
                "--app",
                APP,
                "--output",
                str(manifest),
            ]
        )
        == 0
    )
    driver.write_text(
        "export async function withTab() {\n"
        "  setInterval(() => {}, 1000);\n"
        "  await new Promise(() => {});\n"
        "}\n"
    )
    started = time.monotonic()
    with pytest.raises(ValueError, match="deadline"):
        run_ui(manifest, driver, report, timeout_seconds=0.5)
    assert time.monotonic() - started < 5
    assert not report.exists()
