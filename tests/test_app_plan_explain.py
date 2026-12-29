"""The operator view is additive and never suggests an ungranted apply."""

import json
import shlex
from pathlib import Path
from uuid import UUID

import pytest

from qlix import app_plan
from qlix.cli import _parser, main
from qlix.policy import ResolvedTarget

APP = UUID("00000000-0000-0000-0000-000000000001")
ENDPOINT = "wss://engine.invalid:4747"
HASH = "9" * 64
FIXTURE = Path(__file__).resolve().parents[1] / "examples/native-contract.Qlikfile.toml"


@pytest.mark.parametrize(
    ("status", "phases", "grant", "expected"),
    [
        ("needs_review", ("changed", "after_script_save", "deferred"), "script_save", "script"),
        ("needs_review", ("changed", "after_script_save", "deferred"), None, None),
        ("needs_review", ("noop", "first_reload", "deferred"), "reload", "reload"),
        ("needs_review", ("noop", "unverified", "reviewable"), "frontend_apply", "frontend"),
        ("blocked", ("noop", "unverified", "missing_fields"), "frontend_apply", None),
        ("no_changes_observed", ("noop", "unverified", "noop"), "frontend_apply", None),
    ],
)
def test_explain_plan_cli_stays_additive(
    tmp_path, monkeypatch, capsys, status, phases, grant, expected
):
    target = ResolvedTarget(
        "native-contract",
        "direct",
        "synthetic",
        APP,
        frozenset({"read", *([grant] if grant else [])}),
        tmp_path / "policy.toml",
    )
    report = {
        "status": status,
        "phases": dict(zip(("script", "reload", "frontend"), phases, strict=True)),
        "target": {"appId": str(APP), "endpoint": ENDPOINT},
        "planHash": HASH,
        "frontendReview": {
            "plan": {"summary": {"create": 1, "update": 0, "retire": 0, "noop": 0, "conflict": 0}}
        }
        if phases[2] == "reviewable"
        else None,
        "missingFieldLocations": ["sheets.pilot.object"] if status == "blocked" else [],
    }

    async def plan(selected, *args, **kwargs):
        assert selected is target
        return report

    monkeypatch.setattr(app_plan, "resolve_target", lambda *a, **k: target)
    monkeypatch.setattr(app_plan, "plan_app", plan)
    base = ["app", "plan", str(FIXTURE), "--target", target.name]
    for flag in ([], ["--explain"]):
        output = tmp_path / f"review -- quoted' {len(flag)}.json"
        assert main(base + ["--output", str(output), *flag]) == (2 if status == "blocked" else 0)
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {
            key: report[key] for key in ("status", "phases", "planHash")
        } | {"output": str(output)}
        assert json.loads(output.read_text()) == report
        if not flag:
            assert not captured.err
            continue
        assert "direct PEM" in captured.err and HASH in captured.err
        assert "Not verified" in captured.err
        commands = [line for line in captured.err.splitlines() if line.startswith("qlix app apply")]
        if expected is None:
            assert not commands
            if grant is None:
                assert "does not grant script_save" in captured.err
        else:
            (command,) = commands
            args = _parser().parse_args(shlex.split(command)[1:])
            assert args.phase == expected
            assert args.run_dir == Path("$RUN")
            assert args.target == target.name and args.confirm_plan == HASH
            assert args.review_plan == output and args.manifest == FIXTURE


def test_app_plan_reports_invalid_sheet_yaml_without_traceback(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / "Qlikfile.toml"
    script = tmp_path / "load.qvs"
    sheets = tmp_path / "sheets.yaml"
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "p"\n'
        'script = "load.qvs"\nsheets = "sheets.yaml"\n'
    )
    script.write_text("LET x = 1;\n")
    sheets.write_text("version: 1\napp: x\nsheets: [bad\n")
    target = ResolvedTarget(
        "smoke", "direct", "p", APP, frozenset({"read"}), tmp_path / "policy.toml"
    )
    monkeypatch.setattr(app_plan, "resolve_target", lambda *a, **k: target)
    output = tmp_path / "out.json"
    code = main(["app", "plan", str(manifest), "--target", "smoke", "--output", str(output)])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == "" and "Traceback" not in captured.err
    assert json.loads(captured.err)["error"]
    assert not output.exists()


def test_app_adopt_reports_invalid_sheet_yaml_without_traceback(tmp_path, capsys):
    manifest = tmp_path / "Qlikfile.toml"
    script = tmp_path / "load.qvs"
    sheets = tmp_path / "sheets.yaml"
    manifest.write_text(
        f'version = 1\n[targets.smoke]\nconnection = "p"\n'
        f'script = "load.qvs"\nsheets = "sheets.yaml"\napp = "{APP}"\n'
    )
    script.write_text("LET x = 1;\n")
    sheets.write_text("version: 1\napp: x\nsheets: [bad\n")
    code = main(
        ["app", "adopt", str(manifest), "--target", "smoke", "--output", str(tmp_path / "b.json")]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == "" and "Traceback" not in captured.err
    assert json.loads(captured.err)["error"]


def test_broker_public_error_preserves_safe_spec_reason():
    from qlix import broker
    from qlix.dsl.runtime import ApplyError, PreflightError

    assert broker._public_error(ApplyError("Live state changed.")) == "Live state changed."
    refusal = PreflightError("No persistent write attempted.", ApplyError("detail"))
    assert broker._public_error(refusal) == "No persistent write attempted. Detail: detail"


def test_upgrade_explanation_separates_compiler_yaml_and_combined_updates():
    import asyncio
    import copy

    from test_frontend_runtime import FakeDocument

    from qlix.app_frontend import build_frontend_review
    from qlix.dsl.planner import canonical_json, explain_update_causes
    from qlix.dsl.runtime import capture_live, inspection_documents
    from qlix.dsl.spec import parse_spec

    baseline = json.loads(
        (Path(__file__).parent / "fixtures/baseline-0.5.2-table.json").read_text()
    )
    doc = FakeDocument()
    doc.props = copy.deepcopy(baseline["observedProperties"])
    sheet = "native_contract__sheet__pilot"
    doc.parents.update({k: sheet for k in doc.props if "__obj__" in k})
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), baseline["appId"])
    data = copy.deepcopy(baseline["spec"])
    data["sheets"]["pilot"]["title"] = "New sheet title"
    data["sheets"]["pilot"]["objects"]["total"]["title"] = "New KPI title"
    review = build_frontend_review(
        parse_spec(data),
        {"appId": baseline["appId"], "endpoint": ENDPOINT},
        HASH,
        "stamp",
        snapshot,
        library,
        baseline,
    )
    original = canonical_json(review)
    assert explain_update_causes(review) == {
        sheet: "YAML edit",
        sheet + "__obj__rows": "compiler upgrade",
        sheet + "__obj__total": "compiler upgrade + YAML edit",
    }
    target = ResolvedTarget(
        "native-contract",
        "direct",
        "synthetic",
        UUID(baseline["appId"]),
        frozenset({"read", "frontend_apply"}),
        FIXTURE,
    )
    report = {
        "status": "needs_review",
        "phases": {"script": "noop", "reload": "unverified", "frontend": "reviewable"},
        "target": review["target"],
        "planHash": HASH,
        "frontendReview": review,
    }
    explanation = app_plan.explain_plan(report, target, FIXTURE, Path("review.json"))
    assert "compiler upgrade + YAML edit" in explanation
    assert (
        "No apply command suggested: this review includes compiler-generated changes" in explanation
    )
    assert "plan with the compiler that produced the baseline" in explanation
    assert not any(line.startswith("qlix app apply") for line in explanation.splitlines())
    assert canonical_json(review) == original
