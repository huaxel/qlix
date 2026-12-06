import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-export-fixture.py"
APP = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    ("sheets_only", "defect", "failed_check"),
    [
        (False, None, None),
        (False, "variable", "variable_definition"),
        (False, "bookmark", "bookmark_visible"),
        (False, "patch", "bookmark_metadata_only"),
        (True, None, None),
        (True, "published", "published_fixture_visible"),
        (True, "community", "community_fixture_visible"),
        (True, "binding", "app_binding"),
        (True, "variables_present", "opt_in_metadata_omitted"),
        (True, "bookmarks_present", "opt_in_metadata_omitted"),
        (True, "coverage_claim", "coverage_not_claimed"),
    ],
)
def test_export_fixture_assertions(tmp_path, sheets_only, defect, failed_check):
    report = {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP},
        "snapshot": {"appId": APP, "sheets": [{"id": "base"}, {"id": "community"}]},
        "library": {"appId": APP},
        "variables": [{"name": "vQlxExportFixture", "definition": "314159"}],
        "bookmarks": [{"id": "fixture", "title": "Private name"}],
        "scope": {
            "omitted": ["bookmarkSelections"],
            "publishedAndCommunityCoverage": "not_verified",
        },
    }
    if sheets_only:
        report["scope"]["omitted"] = ["bookmarks", "variables"]
        for key in ("variables", "bookmarks"):
            if defect != f"{key}_present":
                del report[key]
    if defect == "published":
        report["snapshot"]["sheets"].pop(0)
    elif defect == "community":
        report["snapshot"]["sheets"].pop()
    elif defect == "variable":
        report["variables"][0]["definition"] = "0"
    elif defect == "bookmark":
        report["bookmarks"].clear()
    elif defect == "binding":
        report["library"]["appId"] = "00000000-0000-4000-8000-000000000002"
    elif defect == "patch":
        report["bookmarks"][0]["patch"] = "Private selection"
    elif defect == "coverage_claim":
        report["scope"]["publishedAndCommunityCoverage"] = "verified"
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
            *(["--sheets-only"] if sheets_only else ["--bookmark", "fixture"]),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == int(failed_check is not None)
    checks = json.loads(result.stdout)
    assert {key for key, passed in checks.items() if not passed} == (
        {failed_check} if failed_check else set()
    )
    assert ("opt_in_metadata_omitted" in checks) is sheets_only
    assert "Private" not in result.stdout and not result.stderr


def test_export_refusal_names_the_underlying_reason(tmp_path, monkeypatch):
    import argparse
    from types import SimpleNamespace

    import qlix.app_export as app_export
    from qlix.dsl.runtime import ApplyError

    manifest = SimpleNamespace(
        targets={"bf": SimpleNamespace(name="bf", connection="work", app="app")}
    )
    monkeypatch.setattr(app_export, "load_manifest", lambda _path: manifest)
    monkeypatch.setattr(app_export, "resolve_target", lambda *_args, **_kwargs: object())

    def refuse(awaitable):
        awaitable.close()
        raise ApplyError("Master inventory omits or misclassifies a referenced measure: sheet-1.")

    monkeypatch.setattr(app_export, "run_stoppable", refuse)
    args = argparse.Namespace(
        manifest=tmp_path / "Qlikfile.toml",
        target="bf",
        output=tmp_path / "export.json",
        include_variables=False,
        include_bookmarks=False,
    )
    with pytest.raises(ValueError) as caught:
        app_export.run(args)
    message = str(caught.value)
    assert "no export written" in message
    assert "Master inventory omits or misclassifies a referenced measure: sheet-1." in message
    assert not (tmp_path / "export.json").exists()
