import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from qlix import app_frontend, app_plan
from qlix.cli import main
from qlix.direct_config import DirectProfile
from qlix.policy import READ, ResolvedTarget

APP = UUID("00000000-0000-0000-0000-000000000001")
SCRIPT = "LET v = 1;\n"


@pytest.fixture
def pem_target(tmp_path, monkeypatch):
    manifest = tmp_path / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.demo]\nconnection = "fixture"\n'
        'script = "load.qvs"\nsheets = "sheet.yaml"\n',
        encoding="utf-8",
    )
    (tmp_path / "load.qvs").write_text(SCRIPT, encoding="utf-8")
    source = Path(__file__).resolve().parents[1] / "examples/synthetic-smoke.yaml"
    (tmp_path / "sheet.yaml").write_bytes(source.read_bytes())
    target = ResolvedTarget(
        "demo",
        "direct",
        "fixture",
        APP,
        frozenset({READ}),
        tmp_path / "policy.toml",
        direct=DirectProfile("wss://engine.invalid:4747", tmp_path, "TEST", "fixture"),
    )

    class FixtureEngine:
        app_id = str(APP)
        handle = 7
        error = ""
        timestamp = "2026-12-09T12:00:00Z"
        script = SCRIPT
        drift = False

        def __init__(self):
            self.formulas = []
            self.captures = 0

        async def open_doc(self, app_id):
            assert app_id == str(APP)
            return self

        async def rpc(self, handle, method):
            assert (handle, method) == (self.handle, "GetScript")
            return {"qScript": self.script}

        async def get_app_layout(self):
            return {"qLastReloadTime": self.timestamp}

        async def check_expression(self, expression):
            self.formulas.append(expression)
            if self.drift:
                self.timestamp = "2026-12-09T13:00:00Z"
            return {"qErrorMsg": self.error, "qBadFieldNames": [], "qDangerousFieldNames": []}

    doc = FixtureEngine()

    @asynccontextmanager
    async def session(selected, operation):
        assert selected is target and operation == READ
        yield doc

    async def capture(selected, **kwargs):
        assert selected is doc
        doc.captures += 1
        return None

    def documents(state, app_id):
        return (
            {"appId": app_id, "sheets": [], "libraryObjects": [], "modelFields": []},
            {"appId": app_id, "masterLibraryComplete": True, "masters": {}},
        )

    for module in (app_plan, app_frontend):
        monkeypatch.setattr(module, "resolve_target", lambda *a, **k: target)
        monkeypatch.setattr(module, "open_direct_session", session)
        monkeypatch.setattr(module, "capture_live", capture)
        monkeypatch.setattr(module, "inspection_documents", documents)
    return manifest, doc


def test_pem_frontend_plan_rejects_before_snapshotting(pem_target, tmp_path, capsys):
    manifest, doc = pem_target
    doc.error = "private Engine diagnostic"
    artifact = tmp_path / "review.json"
    args = ["app", "frontend-plan", str(manifest), "--target", "demo", "--output", str(artifact)]
    assert main([*args, "--check-expressions"]) == 2
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["status"] == "expressions_rejected"
    assert "private Engine diagnostic" not in captured.out + captured.err
    assert not artifact.exists() and doc.captures == 0
    assert "1" in doc.formulas

    doc.error = ""
    assert main([*args, "--check-expressions"]) == 0
    checked = json.loads(artifact.read_text())
    unchecked = tmp_path / "unchecked.json"
    assert main([*args[:-1], str(unchecked)]) == 0
    assert checked == json.loads(unchecked.read_text())


def test_pem_combined_plan_blocks_bad_formulas_but_defers_when_script_changed(
    pem_target, tmp_path, capsys
):
    manifest, doc = pem_target
    doc.error = "invalid"
    artifact = tmp_path / "review.json"
    args = ["app", "plan", str(manifest), "--target", "demo", "--check-expressions", "--output"]
    assert main([*args, str(artifact), "--explain"]) == 2
    report = json.loads(artifact.read_text())
    assert report["status"] == "blocked"
    assert report["frontendReview"] is None
    assert report["frontendChecks"]["status"] == "rejected"
    assert report["phases"]["frontend"] == "expressions_rejected"
    assert "qlix app apply" not in capsys.readouterr().err

    doc.script = "LET v = 2;"
    doc.formulas.clear()
    deferred = tmp_path / "deferred.json"
    assert main([*args, str(deferred)]) == 0
    report = json.loads(deferred.read_text())
    assert report["phases"]["script"] == "changed"
    assert report["frontendChecks"] == {"status": "deferred"}
    assert doc.formulas == []


@pytest.mark.parametrize("command", ["plan", "frontend-plan"])
def test_pem_plan_refuses_reload_drift_during_validation(command, pem_target, tmp_path, capsys):
    manifest, doc = pem_target
    doc.drift = True
    artifact = tmp_path / "review.json"
    assert (
        main(
            [
                "app",
                command,
                str(manifest),
                "--target",
                "demo",
                "--check-expressions",
                "--output",
                str(artifact),
            ]
        )
        != 0
    )
    assert not artifact.exists()
    assert "reload" in capsys.readouterr().err.lower()
