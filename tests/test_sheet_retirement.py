"""Explicit sheet retirement: separate review action, capability, and guarded destruction."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from test_frontend_runtime import APP, FakeDocument, run_apply

from qlix import app_plan, policy
from qlix.dsl.planner import PlanningError, ownership_baseline, plan_frontend
from qlix.dsl.runtime import (
    ApplyError,
    PreflightError,
    capture_live,
    inspection_documents,
)
from qlix.dsl.spec import ValidationError, parse_spec
from qlix.policy import ResolvedTarget

OLD_SHEET = "sample__sheet__old"
OLD_OBJECT = f"{OLD_SHEET}__obj__kpi"
KEEP_SHEET = "sample__sheet__keep"
KEEP_OBJECT = f"{KEEP_SHEET}__obj__kpi"


def _spec(*, include_old: bool = True, retire: list[str] | None = None) -> dict:
    sheets = {
        "keep": {
            "title": "Keep",
            "grid": [24, 12],
            "objects": {
                "kpi": {
                    "type": "kpi",
                    "measure": "count",
                    "position": [0, 0, 6, 3],
                }
            },
        }
    }
    if include_old:
        sheets["old"] = {
            "title": "Old",
            "grid": [24, 12],
            "objects": {
                "kpi": {
                    "type": "kpi",
                    "measure": "count",
                    "position": [0, 0, 6, 3],
                }
            },
        }
    data = {
        "version": 1,
        "app": "sample",
        "dimensions": {},
        "measures": {"count": {"expression": "Sum(Count)", "label": "Count", "format": "integer"}},
        "sheets": sheets,
    }
    if retire is not None:
        data["retire_sheets"] = retire
    return data


def _live(doc: FakeDocument):
    return inspection_documents(asyncio.run(capture_live(doc)), APP)


def _plan(doc: FakeDocument, spec, baseline=None):
    snapshot, library = _live(doc)
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    return spec, snapshot, library, plan


def _create_app():
    doc = FakeDocument()
    spec = parse_spec(_spec())
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": list(doc.model_fields),
    }
    library = {"appId": APP, "masterLibraryComplete": True, "masters": {}}
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    result = run_apply(doc, (spec, snapshot, library, plan))
    return doc, result["baseline"]


def test_omitting_a_previously_owned_sheet_still_conflicts():
    doc, baseline = _create_app()
    spec = parse_spec(_spec(include_old=False))
    inputs = _plan(doc, spec, baseline)
    plan = inputs[3]
    assert plan["status"] == "conflicts"
    old = next(entity for entity in plan["entities"] if entity["id"] == OLD_SHEET)
    assert old["action"] == "conflict"
    assert any("deletion is not supported" in reason for reason in old["reasons"])
    calls_before = list(doc.calls)
    with pytest.raises(ApplyError):
        run_apply(doc, inputs, baseline=baseline)
    assert doc.calls == calls_before and not doc.destroyed


def test_explicit_retirement_destroys_descendants_and_rewrites_baseline():
    doc, baseline = _create_app()
    spec = parse_spec(_spec(include_old=False, retire=[OLD_SHEET]))
    inputs = _plan(doc, spec, baseline)
    plan = inputs[3]
    assert plan["status"] == "reviewable"
    assert plan["summary"] == {"create": 0, "update": 0, "retire": 1, "noop": 3, "conflict": 0}
    row = next(entity for entity in plan["entities"] if entity["id"] == OLD_SHEET)
    assert row["action"] == "retire"
    assert row["descendants"] == [OLD_OBJECT]

    result = run_apply(doc, inputs, baseline=baseline)
    assert result["status"] == "verified" and result["saved"] is True
    assert doc.destroyed == [OLD_OBJECT, OLD_SHEET]
    assert OLD_SHEET not in doc.props and OLD_OBJECT not in doc.props
    assert KEEP_SHEET in doc.props and KEEP_OBJECT in doc.props
    assert (OLD_SHEET in result["backup"]["objects"]) and (
        OLD_OBJECT in result["backup"]["objects"]
    )
    retirement = [attempt for attempt in result["attempts"] if attempt["action"] == "retire"]
    assert retirement == [
        {
            "id": OLD_SHEET,
            "kind": "sheet",
            "action": "retire",
            "status": "verified",
            "targets": [OLD_OBJECT, OLD_SHEET],
        }
    ]
    new_baseline = result["baseline"]
    assert new_baseline["spec"]["retire_sheets"] == []
    assert set(new_baseline["spec"]["sheets"]) == {"keep"}
    assert set(new_baseline["observedProperties"]) == {
        "sample__meas__count",
        KEEP_SHEET,
        KEEP_OBJECT,
    }

    replay = _plan(doc, spec, new_baseline)
    assert replay[3]["status"] == "reviewable"
    assert all(entity["action"] == "noop" for entity in replay[3]["entities"])
    calls_before = list(doc.calls)
    replay_result = run_apply(doc, replay, baseline=new_baseline)
    assert replay_result["saved"] is False
    assert doc.calls == calls_before and doc.destroyed == [OLD_OBJECT, OLD_SHEET]
    assert replay_result["baseline"]["spec"] == new_baseline["spec"]


def test_retirement_requires_an_owned_sheet_and_refuses_child_drift():
    doc, _ = _create_app()
    spec = parse_spec(_spec(include_old=False, retire=[OLD_SHEET]))
    unowned = _plan(doc, spec, None)[3]
    row = next(entity for entity in unowned["entities"] if entity["id"] == OLD_SHEET)
    assert unowned["status"] == "conflicts"
    assert row["action"] == "conflict"
    assert "not owned by the explicit baseline" in row["reasons"][0]

    doc, baseline = _create_app()
    doc.props[OLD_OBJECT]["title"] = "Changed outside the baseline"
    drifted = _plan(doc, spec, baseline)[3]
    row = next(entity for entity in drifted["entities"] if entity["id"] == OLD_SHEET)
    assert drifted["status"] == "conflicts"
    assert row["action"] == "conflict"
    assert row["descendantDrift"][OLD_OBJECT][0]["path"] == "/title"
    assert not doc.destroyed


def test_retirement_refuses_unowned_children_and_inbound_references():
    doc, baseline = _create_app()
    spec = parse_spec(_spec(include_old=False, retire=[OLD_SHEET]))
    doc.props["extra-child"] = {
        "qInfo": {"qId": "extra-child", "qType": "text"},
        "title": "Undeclared child",
    }
    doc.parents["extra-child"] = OLD_SHEET
    extra = _plan(doc, spec, baseline)[3]
    row = next(entity for entity in extra["entities"] if entity["id"] == OLD_SHEET)
    assert extra["status"] == "conflicts"
    assert row["unmanagedChildren"] == ["extra-child"]

    doc, baseline = _create_app()
    doc.props["ref-story"] = {
        "qInfo": {"qId": "ref-story", "qType": "story"},
        "navigation": {"action": "goToSheet", "sheet": OLD_SHEET, "chartId": ""},
    }
    referenced = _plan(doc, spec, baseline)[3]
    row = next(entity for entity in referenced["entities"] if entity["id"] == OLD_SHEET)
    assert referenced["status"] == "conflicts"
    assert row["action"] == "conflict"
    assert row["references"] == [
        {
            "id": "ref-story",
            "kind": "object",
            "sheetId": None,
            "path": "/navigation/sheet",
            "target": OLD_SHEET,
        }
    ]


def test_retirement_failure_is_journaled_and_live_drift_refuses_before_destroy():
    doc, baseline = _create_app()
    spec = parse_spec(_spec(include_old=False, retire=[OLD_SHEET]))
    inputs = _plan(doc, spec, baseline)
    saves_before = doc.saves
    doc.fail_destroy = True
    with pytest.raises(RuntimeError, match="Simulated retirement failure"):
        run_apply(doc, inputs, baseline=baseline)
    assert doc.saves == saves_before
    journal = doc.records[-1]
    assert journal["status"] == "failed" and journal["saveAttempted"] is False
    assert OLD_SHEET in journal["backup"]["objects"]
    attempt = journal["attempts"][-1]
    assert attempt["action"] == "retire" and attempt["status"] == "attempted"
    assert attempt["targets"] == [OLD_OBJECT]

    doc, baseline = _create_app()
    inputs = _plan(doc, parse_spec(_spec(include_old=False, retire=[OLD_SHEET])), baseline)
    doc.props[OLD_OBJECT]["title"] = "Drifted after review"
    with pytest.raises(PreflightError, match="No persistent write attempted"):
        run_apply(doc, inputs, baseline=baseline)
    assert not doc.destroyed


def test_retire_directive_validation_and_schema():
    spec = _spec(include_old=False, retire=[OLD_SHEET, OLD_SHEET])
    with pytest.raises(ValidationError, match="unique"):
        parse_spec(spec)
    spec = _spec(include_old=False, retire=["ab"])
    with pytest.raises(ValidationError, match="Qlik object and library IDs"):
        parse_spec(spec)
    spec = _spec(include_old=True, retire=[OLD_SHEET])
    with pytest.raises(ValidationError, match="declared twice"):
        parse_spec(spec)
    from qlix.dsl.compiler import compile_spec
    from qlix.dsl.schema import frontend_json_schema

    compiled = compile_spec(parse_spec(_spec(include_old=False, retire=[OLD_SHEET])))
    assert [sheet["id"] for sheet in compiled["sheets"]] == [KEEP_SHEET]
    schema = frontend_json_schema()
    assert schema["properties"]["retire_sheets"]["uniqueItems"] is True


def test_base_line_spec_cannot_declare_retire_directives():
    spec = parse_spec(_spec(include_old=False, retire=[OLD_SHEET]))
    baseline = ownership_baseline(spec, APP)
    baseline["spec"]["retire_sheets"] = [OLD_SHEET]
    snapshot = {
        "appId": APP,
        "sheets": [],
        "libraryObjects": [],
        "modelFields": ["Count"],
    }
    library = {"appId": APP, "masterLibraryComplete": True, "masters": {}}
    with pytest.raises(PlanningError, match="Baseline spec cannot declare retire_sheets"):
        plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)


def test_retirement_has_a_separate_policy_capability_and_plan_command(tmp_path):
    assert policy.FRONTEND_RETIRE in policy.KNOWN_CAPABILITIES
    assert policy.FRONTEND_RETIRE in policy.ADAPTER_OPERATIONS["direct"]
    assert policy.frontend_plan_capabilities({"entities": [{"action": "retire"}]}) == frozenset(
        {"frontend_retire"}
    )
    assert policy.frontend_plan_capabilities(
        {"entities": [{"action": "retire"}, {"action": "update"}]}
    ) == frozenset({"frontend_retire", "frontend_apply"})
    assert policy.frontend_plan_capabilities({"entities": [{"action": "noop"}]}) == frozenset(
        {"frontend_apply"}
    )

    review = {
        "plan": {
            "summary": {"create": 0, "update": 0, "retire": 1, "noop": 0, "conflict": 0},
            "entities": [{"id": OLD_SHEET, "kind": "sheet", "action": "retire"}],
        }
    }
    report = {
        "status": "needs_review",
        "phases": {"script": "noop", "reload": "unverified", "frontend": "reviewable"},
        "target": {"appId": APP, "endpoint": "wss://engine.invalid:4747"},
        "planHash": "9" * 64,
        "frontendReview": review,
    }
    target = ResolvedTarget(
        "smoke",
        "direct",
        "work",
        UUID(APP),
        frozenset({"read", "frontend_apply"}),
        tmp_path / "policy.toml",
    )
    explanation = app_plan.explain_plan(
        report, target, tmp_path / "Qlikfile.toml", tmp_path / "r.json"
    )
    assert "does not grant frontend_retire" in explanation
    assert not any(line.startswith("qlix app apply") for line in explanation.splitlines())
    allowed = ResolvedTarget(
        "smoke",
        "direct",
        "work",
        UUID(APP),
        frozenset({"read", "frontend_retire"}),
        tmp_path / "policy.toml",
    )
    explanation = app_plan.explain_plan(
        report, allowed, tmp_path / "Qlikfile.toml", tmp_path / "r.json"
    )
    assert "qlix app apply" in explanation
    assert "--phase frontend" in explanation


def test_combined_app_apply_requires_frontend_retire_for_a_pure_retirement(tmp_path, monkeypatch):
    import json
    from hashlib import sha256

    from qlix import app_apply
    from qlix.cli import main
    from qlix.script_plan import plan_script

    root = tmp_path / "repo"
    root.mkdir()
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    manifest = root / "Qlikfile.toml"
    script = root / "load.qvs"
    sheets = root / "sheets.yaml"
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        'script = "load.qvs"\nsheets = "sheets.yaml"\n'
    )
    script.write_bytes(b"LET x = 1;")
    import yaml

    sheets.write_text(yaml.safe_dump(_spec(include_old=False, retire=[OLD_SHEET])))
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o600)
    policy_file = tmp_path / "policy.toml"
    endpoint = "wss://engine.invalid:4747"

    def write_policy(capability):
        policy_file.write_text(
            f'''version = 1
[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "{endpoint}"
cert_dir = "{tmp_path}"
user_directory = "TEST"
user_id = "service"
apps = ["{APP}"]
capabilities = ["{capability}"]
'''
        )

    write_policy("frontend_retire")
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    digest = sha256(script.read_bytes()).hexdigest()
    binding = {"appId": APP, "endpoint": endpoint}
    report = {
        "schemaVersion": 1,
        "kind": "qlix/app-plan",
        "target": binding,
        "sourceSha256": {"script": digest, "sheets": sha256(sheets.read_bytes()).hexdigest()},
        "observed": {"scriptSha256": digest, "lastReloadTime": "stamp"},
        "scriptPlan": plan_script(script.read_bytes(), APP, {**binding, "sha256": digest}),
        "frontendReview": {
            "lastReloadTime": "stamp",
            "reviewHash": "a" * 64,
            "plan": {
                "summary": {"create": 0, "update": 0, "retire": 1, "noop": 0, "conflict": 0},
                "entities": [{"id": OLD_SHEET, "kind": "sheet", "action": "retire"}],
            },
        },
    }
    report["planHash"] = app_apply._hash(report)
    review = tmp_path / "review.json"
    review.write_text(json.dumps(report))
    verified = []

    def verify(spec, target, digest_value, frontend, confirm):
        verified.append((target.name, digest_value, frontend["reviewHash"], confirm))

    async def apply(target, spec, frontend, directory, *, progress, on_prepared):
        on_prepared()
        assert target.capabilities == frozenset({"frontend_retire"})
        return {"status": "verified", "saved": True}

    monkeypatch.setattr(app_apply.app_frontend, "_verify", verify)
    monkeypatch.setattr(app_apply.app_frontend, "_apply", apply)
    args = [
        "app",
        "apply",
        str(manifest),
        "--target",
        "smoke",
        "--phase",
        "frontend",
        "--review-plan",
        str(review),
        "--confirm-plan",
        report["planHash"],
        "--run-dir",
        str(run),
    ]
    assert main(args) == 0
    assert verified == [("smoke", digest, "a" * 64, "a" * 64)]
    assert json.loads((run / "run.json").read_text())["status"] == "verified"

    # An ordinary apply grant is not permission to destroy a sheet.
    write_policy("frontend_apply")
    refused_run = tmp_path / "refused"
    refused_run.mkdir(mode=0o700)
    refused = args[:-1] + [str(refused_run)]
    assert main(refused) != 0
