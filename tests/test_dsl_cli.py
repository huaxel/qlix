import json
from pathlib import Path

from jsonschema import Draft202012Validator

from qlik_ctl.cli import main

APP = "00000000-0000-0000-0000-000000000001"
SPEC = Path(__file__).resolve().parents[1] / "examples/synthetic-smoke.yaml"


def test_schema_and_deterministic_compile(capsys):
    assert main(["dsl", "schema"]) == 0
    Draft202012Validator.check_schema(json.loads(capsys.readouterr().out))
    args = ["dsl", "compile", str(SPEC)]
    assert main(args) == 0
    first = capsys.readouterr().out
    assert json.loads(first)
    assert main(args) == 0
    assert capsys.readouterr().out == first
    assert main([*args, "--check"]) == 0
    assert capsys.readouterr().out == ""


def test_invalid_spec_fails_cleanly(tmp_path, capsys):
    spec = tmp_path / "bad.yaml"
    spec.write_text("version: 1\nversion: 2\n", encoding="utf-8")
    assert main(["dsl", "compile", str(spec)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "duplicate" in json.loads(captured.err)["error"].lower()


def test_plan_rejects_snapshot_for_other_app(tmp_path, capsys):
    snapshot = tmp_path / "app.json"
    snapshot.write_text(json.dumps({"appId": "other", "sheets": []}), encoding="utf-8")
    args = ["dsl", "plan", str(SPEC), "--app", APP, "--snapshot", str(snapshot)]
    assert main(args) == 1
    assert "app" in json.loads(capsys.readouterr().err)["error"].lower()


def test_field_audit_reports_undeclared_dependencies(tmp_path, capsys):
    inventory = tmp_path / "fields.json"
    inventory.write_text("[]", encoding="utf-8")
    args = ["dsl", "validate-fields", str(SPEC), str(inventory)]
    assert main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["measures_without_dependencies"] == ["constant"]
    assert not report["missing_fields"]
    inventory.write_text('{"appId":"a","modelFields":[],"modelFields":[]}', encoding="utf-8")
    assert main(args) == 1
    assert "Duplicate JSON key" in capsys.readouterr().err


def test_ui_manifest_is_private_and_never_replaces_existing_file(tmp_path):
    suite = SPEC.with_name("synthetic-smoke-ui.yaml")
    output = tmp_path / "manifest.json"
    args = [
        "dsl",
        "ui-manifest",
        str(SPEC),
        str(suite),
        "--app",
        APP,
        "--base-url",
        "https://example.invalid/proxy",
        "--output",
        str(output),
    ]
    assert main(args) == 0
    original = output.read_bytes()
    assert len(json.loads(original)["steps"]) == 2
    assert output.stat().st_mode & 0o777 == 0o600
    assert main(args) == 1
    assert output.read_bytes() == original
