"""Adoption claims existing objects only when they already match the sheet YAML."""

from __future__ import annotations

import asyncio
import copy
import json
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from test_frontend_runtime import APP, FakeDocument, run_apply

from qlix import app_adopt
from qlix.app_adopt import compare
from qlix.cli import main
from qlix.dsl.planner import canonical_json, ownership_baseline, plan_frontend
from qlix.dsl.runtime import PreflightError, capture_live, inspection_documents
from qlix.dsl.spec import parse_spec
from qlix.policy import ResolvedTarget, TargetRequest

SPEC = Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml"


def _deployed() -> tuple[FakeDocument, dict]:
    """A fake app whose pilot objects were created outside this checkout."""
    doc = FakeDocument()
    doc.normalize = False
    doc.props["other-sheet"] = {
        "qInfo": {"qId": "other-sheet", "qType": "sheet"},
        "qMetaDef": {"title": "Outside the pilot"},
        "cells": [],
    }
    doc.model_fields = ["SmokeStep", "SmokeValue"]
    spec = parse_spec(SPEC)
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library)
    deployed = run_apply(doc, (spec, snapshot, library, plan))["baseline"]
    return doc, deployed


def _plan(doc, spec, baseline=None):
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    return plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)


def test_matching_objects_adopt_to_the_deploy_time_baseline():
    doc, deployed = _deployed()
    spec = parse_spec(SPEC)
    rows, matched = compare(spec, asyncio.run(capture_live(doc)), APP)
    assert [row["status"] for row in rows] == ["matches"] * 3
    adopted = ownership_baseline(spec, APP, matched)
    assert canonical_json(adopted) == canonical_json(deployed)
    assert "other-sheet" not in matched  # Undeclared objects stay unmanaged.


def test_adoption_marks_objects_with_engine_added_array_fields_as_different():
    doc, _ = _deployed()
    edited = asyncio.run(capture_live(doc))
    object_id = next(
        object_id
        for object_id, properties in edited["objects"].items()
        if (cube := properties.get("qHyperCubeDef"))
        and cube.get("qMeasures")
        and isinstance(cube["qMeasures"][0], dict)
    )
    edited["objects"][object_id]["qHyperCubeDef"]["qMeasures"][0]["engineDefault"] = {"auto": True}
    rows, matched = compare(parse_spec(SPEC), edited, APP)
    assert {row["id"]: row["status"] for row in rows}[object_id] == "differs"
    assert object_id not in matched


def test_adopted_baseline_turns_conflicts_into_reviewed_updates():
    doc, _ = _deployed()
    spec = parse_spec(SPEC)
    _, matched = compare(spec, asyncio.run(capture_live(doc)), APP)
    adopted = ownership_baseline(spec, APP, matched)
    edited = spec.model_dump(mode="json")
    edited["sheets"]["pilot"]["title"] = "Reviewed title"
    edited_spec = parse_spec(edited)
    assert _plan(doc, edited_spec)["summary"]["conflict"] == 3
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    plan = _plan(doc, edited_spec, adopted)
    assert plan["summary"] == {"create": 0, "update": 1, "retire": 0, "noop": 2, "conflict": 0}
    (changed,) = [row for row in plan["entities"] if row["action"] == "update"]
    assert [entry["path"] for entry in changed["changes"]] == ["/qMetaDef/title"]
    assert "other-sheet" not in {row["id"] for row in plan["entities"]}

    review = (edited_spec, snapshot, library, plan)
    unmanaged = copy.deepcopy(doc.props["other-sheet"])
    success = copy.deepcopy(doc)
    result = run_apply(success, review, baseline=adopted)
    assert result["saved"] and success.saves == doc.saves + 1
    assert success.props[changed["id"]]["qMetaDef"]["title"] == "Reviewed title"
    assert success.props["other-sheet"] == unmanaged
    assert _plan(success, edited_spec, result["baseline"])["summary"]["noop"] == 3

    doc.props[changed["id"]]["qMetaDef"]["title"] = "Intervening manual edit"
    before = copy.deepcopy((doc.props, doc.calls, doc.saves, doc.records))
    with pytest.raises(PreflightError, match="No persistent write attempted"):
        run_apply(doc, review, baseline=adopted)
    assert (doc.props, doc.calls, doc.saves, doc.records) == before


@pytest.mark.parametrize("drift", [False, True])
@pytest.mark.parametrize("plain", [False, True])
def test_pem_cli_adoption_contract(tmp_path, monkeypatch, capsys, drift, plain):
    doc, deployed = _deployed()
    sheet = "bi_as_code_pilot__sheet__pilot"
    if drift:
        doc.props[sheet]["qMetaDef"]["title"] = "Manual edit"
    before = copy.deepcopy((doc.props, doc.calls, doc.saves, doc.records))
    (tmp_path / "load.qvs").write_text("LOAD 1 AS X AUTOGENERATE 1;\n")
    (tmp_path / "sheet.yaml").write_bytes(SPEC.read_bytes())
    manifest = tmp_path / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        f'app = "{APP}"\nscript = "load.qvs"\nsheets = "sheet.yaml"\n'
    )
    target = ResolvedTarget(
        "smoke", "direct", "work", UUID(APP), frozenset({"read"}), tmp_path / "policy.toml"
    )
    opened = []

    def resolve(request, *, manifest_path):
        assert request == TargetRequest("smoke", "work", APP)
        assert manifest_path == manifest
        return target

    async def open_doc(app):
        assert app == APP
        opened.append(app)
        return doc

    @asynccontextmanager
    async def session(selected, operation):
        assert selected is target and operation == "read"
        yield SimpleNamespace(open_doc=open_doc)

    monkeypatch.setattr(app_adopt, "resolve_target", resolve)
    monkeypatch.setattr(app_adopt, "open_direct_session", session)
    output = tmp_path / "baseline.json"
    argv = ["app", "adopt", str(manifest), "--target", "smoke", "--output", str(output)]
    if plain:
        argv.extend(["--progress", "plain"])
    assert main(argv) == (2 if drift else 0)
    captured = capsys.readouterr()
    if plain:
        assert "Comparing declared entities" in captured.err
        assert sheet not in captured.err and "Manual edit" not in captured.err
        if drift:
            assert "1 unmatched declared, 0 missing unmanaged; no baseline written" in captured.err
            assert "Ownership baseline written" not in captured.err
        else:
            assert "Ownership baseline written: 3 matched, 0 left unmanaged" in captured.err
    else:
        assert not captured.err
    report = json.loads(captured.out)
    assert set(report) == {"appId", "status", "objects", "unmanaged", "output"}
    assert report["unmanaged"] == []
    assert report["appId"] == APP
    assert report["status"] == ("blocked" if drift else "adoptable")
    assert report["output"] == (None if drift else str(output))
    assert all(set(row) == {"id", "kind", "status"} for row in report["objects"])
    assert {row["id"]: row["status"] for row in report["objects"]} == {
        key: "differs" if drift and key == sheet else "matches"
        for key in deployed["observedProperties"]
    }
    if drift:
        assert not output.exists()
    else:
        saved = output.read_bytes()
        assert json.loads(saved) == json.loads(canonical_json(deployed))
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
        assert main(argv) == 1  # Exclusive artifact creation; no reopen.
        assert output.read_bytes() == saved
    assert opened == [APP]
    assert (doc.props, doc.calls, doc.saves, doc.records) == before


def test_stale_sheet_cell_cannot_adopt_a_child_of_another_sheet():
    doc, _ = _deployed()
    declared = "bi_as_code_pilot__sheet__pilot"
    child = doc.props[declared]["cells"][0]["name"]
    doc.parents[child] = "other-sheet"  # Sheet layout still claims the original owner.
    state = asyncio.run(capture_live(doc))
    report = app_adopt._adoption_report(parse_spec(SPEC), state, APP)
    assert {row["id"]: row["status"] for row in report["objects"]}[child] == "different_parent"
    assert report["status"] == "blocked" and "baseline" not in report


def test_missing_differing_or_moved_objects_block_adoption():
    doc, _ = _deployed()
    spec = parse_spec(SPEC)
    state = asyncio.run(capture_live(doc))
    edited = copy.deepcopy(state)
    sheet = "bi_as_code_pilot__sheet__pilot"
    edited["objects"][sheet]["qMetaDef"]["title"] = "Manual edit"
    rows, matched = compare(spec, edited, APP)
    assert {row["id"]: row["status"] for row in rows}[sheet] == "differs"
    assert sheet not in matched

    empty = FakeDocument()
    rows, matched = compare(spec, asyncio.run(capture_live(empty)), APP)
    assert [row["status"] for row in rows] == ["missing"] * 3 and not matched


@pytest.mark.parametrize(
    "problem", ["endpoint", "app", "partial", "missing-row", "unmanaged", "spec"]
)
def test_broker_adoption_refuses_unbound_or_invalid_baselines(problem):
    doc, _ = _deployed()
    spec = parse_spec(SPEC)
    endpoint = "https://example.invalid/proxy"
    reply = asyncio.run(app_adopt.broker_adopt(doc, APP, endpoint, spec))
    assert app_adopt.validate_broker_adoption(reply, APP, endpoint, spec) == reply["adoption"]
    adoption = reply["adoption"]
    if problem == "endpoint":
        reply["endpoint"] = "https://other.invalid"
    elif problem == "app":
        adoption["appId"] = "unknown"
    elif problem == "partial":
        adoption["objects"][0]["status"] = "differs"
        adoption["status"] = "blocked"  # A blocked reply must not carry a baseline at all.
    elif problem == "missing-row":
        adoption["objects"].pop()
    elif problem == "unmanaged":
        adoption["baseline"]["observedProperties"]["other-sheet"] = doc.props["other-sheet"]
    else:
        adoption["baseline"]["spec"]["sheets"]["pilot"]["title"] = "Different intent"
    with pytest.raises(ValueError, match="nothing adopted"):
        app_adopt.validate_broker_adoption(reply, APP, endpoint, spec)


@pytest.mark.parametrize("scenario", ["noop", "edit", "drift"])
def test_0_5_2_baseline_planning_preserves_ownership(scenario):
    fixture = Path(__file__).parent / "fixtures" / "baseline-0.5.2-kpi.json"
    baseline = json.loads(fixture.read_text())
    spec_data = copy.deepcopy(baseline["spec"])
    doc = FakeDocument()
    doc.props = copy.deepcopy(baseline["observedProperties"])
    sheet = "bi_as_code_pilot__sheet__pilot"
    obj = sheet + "__obj__total"
    doc.parents[obj] = sheet
    doc.model_fields = ["SmokeValue"]
    if scenario == "edit":
        spec_data["sheets"]["pilot"]["objects"]["total"]["title"] = "Reviewed title"
    if scenario == "drift":
        doc.props[obj]["title"] = "Unreviewed title"
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    spec = parse_spec(spec_data)
    if scenario == "edit":
        plan = plan_frontend(
            spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline
        )
        assert plan["summary"] == {"create": 0, "update": 1, "retire": 0, "noop": 2, "conflict": 0}
        result = run_apply(doc, (spec, snapshot, library, plan), baseline=baseline)
        assert doc.saves == 1 and doc.props[obj]["title"] == "Reviewed title"
        snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
        assert (
            plan_frontend(
                spec, snapshot, app_id=APP, library_snapshot=library, baseline=result["baseline"]
            )["summary"]["noop"]
            == 3
        )
        return
    else:
        plan = plan_frontend(
            spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline
        )
        if scenario == "drift":
            assert plan["status"] != "reviewable"
        else:
            assert plan["summary"] == {
                "create": 0,
                "update": 0,
                "retire": 0,
                "noop": 3,
                "conflict": 0,
            }
            result = run_apply(doc, (spec, snapshot, library, plan), baseline=baseline)
            assert result["baseline"] == baseline
            assert not result["saved"]
    assert doc.calls == []
    assert doc.saves == 0


def test_legacy_apply_guard_refuses_even_a_reviewed_update(monkeypatch):
    from qlix.dsl import runtime
    from qlix.dsl.runtime import ApplyError

    fixture = Path(__file__).parent / "fixtures" / "baseline-0.5.2-kpi.json"
    baseline = json.loads(fixture.read_text())
    spec = parse_spec(baseline["spec"])
    doc = FakeDocument()
    doc.props = copy.deepcopy(baseline["observedProperties"])
    sheet = "bi_as_code_pilot__sheet__pilot"
    obj = sheet + "__obj__total"
    doc.parents[obj] = sheet
    doc.model_fields = ["SmokeValue"]
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    next(row for row in plan["entities"] if row["id"] == obj)["action"] = "update"
    monkeypatch.setattr(runtime, "plan_frontend", lambda *args, **kwargs: plan)
    with pytest.raises(ApplyError, match="no-op verification only"):
        run_apply(doc, (spec, snapshot, library, plan), baseline=baseline)
    assert doc.calls == [] and doc.saves == 0 and doc.records == []


def test_0_5_2_table_and_dimension_noop_and_post_review_drift():
    fixture = Path(__file__).parent / "fixtures" / "baseline-0.5.2-table.json"
    baseline = json.loads(fixture.read_text())
    spec = parse_spec(baseline["spec"])
    doc = FakeDocument()
    doc.props = copy.deepcopy(baseline["observedProperties"])
    sheet = "native_contract__sheet__pilot"
    for key in doc.props:
        if "__obj__" in key:
            doc.parents[key] = sheet
    doc.model_fields = ["SmokeStep", "SmokeValue"]
    snapshot, library = inspection_documents(asyncio.run(capture_live(doc)), APP)
    plan = plan_frontend(spec, snapshot, app_id=APP, library_snapshot=library, baseline=baseline)
    assert plan["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 5, "conflict": 0}
    result = run_apply(doc, (spec, snapshot, library, plan), baseline=baseline)
    assert result["baseline"] == baseline and not result["saved"]
    doc.props["native_contract__dim__step"]["qDim"]["qFieldDefs"] = ["Altered"]
    with pytest.raises(PreflightError, match="No persistent write attempted"):
        run_apply(doc, (spec, snapshot, library, plan), baseline=baseline)
    assert doc.calls == [] and doc.saves == 0
