"""Adoption claims existing objects only when they already match the sheet YAML."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from test_frontend_runtime import APP, FakeDocument, run_apply

from qlix.app_adopt import compare
from qlix.dsl.planner import canonical_json, ownership_baseline, plan_frontend
from qlix.dsl.runtime import capture_live, inspection_documents
from qlix.dsl.spec import parse_spec

SPEC = Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml"


def _deployed() -> tuple[FakeDocument, dict]:
    """A fake app whose pilot objects were created outside this checkout."""
    doc = FakeDocument()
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


def test_adopted_baseline_turns_conflicts_into_reviewed_updates():
    doc, _ = _deployed()
    spec = parse_spec(SPEC)
    _, matched = compare(spec, asyncio.run(capture_live(doc)), APP)
    adopted = ownership_baseline(spec, APP, matched)
    edited = spec.model_dump(mode="json")
    edited["sheets"]["pilot"]["title"] = "Reviewed title"
    edited_spec = parse_spec(edited)
    assert _plan(doc, edited_spec)["summary"]["conflict"] == 3
    assert _plan(doc, edited_spec, adopted)["summary"] == {
        "create": 0,
        "update": 1,
        "noop": 2,
        "conflict": 0,
    }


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
