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
        progress="never",
    )
    with pytest.raises(ValueError) as caught:
        app_export.run(args)
    message = str(caught.value)
    assert "no export written" in message
    assert "Master inventory omits or misclassifies a referenced measure: sheet-1." in message
    assert not (tmp_path / "export.json").exists()


@pytest.mark.parametrize("problem", ["app", "endpoint", "raw-state", "bad-conflicts"])
def test_sso_export_rejects_bad_reply_before_artifact(tmp_path, monkeypatch, capsys, problem):
    from uuid import UUID

    from qlix import app_export, broker
    from qlix.cli import main
    from qlix.policy import ResolvedTarget

    endpoint = "https://example.invalid/proxy"
    manifest = Path(__file__).resolve().parents[1] / "examples/Qlikfile.toml"
    target = ResolvedTarget(
        "smoke", "sso", "work", UUID(APP), frozenset({"read"}), tmp_path / "policy", endpoint
    )
    reply = app_export._export_bundle(
        (
            {"appId": APP, "sheets": []},
            {"appId": APP, "masterLibraryComplete": True, "masters": {}},
            0,
        ),
        APP,
        endpoint,
    )
    if problem == "app":
        reply["target"]["appId"] = "other-app"
    elif problem == "endpoint":
        reply["target"]["endpoint"] = "https://other.invalid"
    elif problem == "raw-state":
        reply["state"] = {"private": "do not log"}
    else:
        reply["snapshot"]["inspectionConflicts"] = 1
    calls = []

    def ask(name, *, op, timeout, **params):
        assert name == "work"
        calls.append(op)
        if op == "status":
            return {"url": endpoint, "state": "ready"}
        assert op == "export_app" and params == {"endpoint": endpoint, "app": APP}
        return reply

    monkeypatch.setattr(app_export, "resolve_target", lambda *a, **k: target)
    monkeypatch.setattr(broker, "ask", ask)
    output = tmp_path / "export.json"
    assert (
        main(
            [
                "app",
                "export",
                str(manifest),
                "--target",
                "smoke",
                "--output",
                str(output),
                "--progress",
                "plain",
            ]
        )
        == 1
    )
    assert calls == ["status", "export_app"]
    assert not output.exists()
    captured = capsys.readouterr()
    assert not captured.out and "no export written" in captured.err
    assert "SSO broker" in captured.err and "Export written" not in captured.err
    assert "do not log" not in captured.err
