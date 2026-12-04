import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-export-fixture.py"
APP = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize("missing", [None, "community", "variable", "bookmark", "binding", "patch"])
def test_export_fixture_assertions(tmp_path, missing):
    report = {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP},
        "snapshot": {"appId": APP, "sheets": [{"id": "base"}, {"id": "community"}]},
        "library": {"appId": APP},
        "variables": [{"name": "vQlxExportFixture", "definition": "314159"}],
        "bookmarks": [{"id": "fixture", "title": "Private name"}],
        "scope": {"omitted": ["bookmarkSelections"]},
    }
    if missing == "community":
        report["snapshot"]["sheets"].pop()
    elif missing == "variable":
        report["variables"][0]["definition"] = "0"
    elif missing == "bookmark":
        report["bookmarks"].clear()
    elif missing == "binding":
        report["library"]["appId"] = "00000000-0000-4000-8000-000000000002"
    elif missing == "patch":
        report["bookmarks"][0]["patch"] = "Private selection"
    artifact = tmp_path / "frontend.json"
    artifact.write_text(json.dumps(report), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(artifact),
            "--app",
            APP,
            "--published-sheet",
            "base",
            "--community-sheet",
            "community",
            "--bookmark",
            "fixture",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == int(missing is not None)
    assert all(json.loads(result.stdout).values()) == (missing is None)
    assert "Private" not in result.stdout and not result.stderr
