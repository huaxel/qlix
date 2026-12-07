"""Scaffolding one live sheet from an export into an adoptable specification."""

import json

import pytest

from qlix.app_sheet_scaffold import ScaffoldError, dump, scaffold
from qlix.cli import main
from qlix.dsl.spec import parse_spec

APP_ID = "00000000-0000-4000-8000-000000000001"
APP = "crm_app"


def _export(sheets):
    return {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP_ID},
        "snapshot": {"appId": APP_ID, "sheets": sheets},
    }


def _sheet(sheet_id, title, cells, columns=24, rows=12):
    return {
        "id": sheet_id,
        "title": title,
        "properties": {"columns": columns, "rows": rows, "cells": cells},
    }


def _cell(name, kind):
    # Qlik generic IDs are at least a few characters; one character is not an ID.
    return {"name": name, "type": kind, "col": 0, "row": 0, "colspan": 1, "rowspan": 1}


def test_scaffold_pins_ids_and_declares_every_cell_unmanaged():
    bundle = _export(
        [_sheet("nhFXTP", "Budget Dev", [_cell("JpPQm", "filterpane"), _cell("jXNA", "table")])]
    )
    spec, rows = scaffold(bundle, app=APP, selector="Budget Dev")
    sheet = spec["sheets"]["budget_dev"]
    assert sheet["id"] == "nhFXTP"
    assert sheet["objects"] == {}
    assert sheet["unmanaged"] == [
        {"id": "JpPQm", "type": "filterpane"},
        {"id": "jXNA", "type": "table"},
    ]
    assert rows == [{"key": "budget_dev", "id": "nhFXTP", "title": "Budget Dev", "unmanaged": 2}]
    # The emitted YAML must parse and compile as written.
    parse_spec(dump(spec))


def test_selector_accepts_an_id_and_refuses_ambiguity():
    bundle = _export([_sheet("aa1", "Same", []), _sheet("bb2", "Same", [])])
    spec, _ = scaffold(bundle, app=APP, selector="bb2")
    assert list(spec["sheets"]) == ["same"]
    assert spec["sheets"]["same"]["id"] == "bb2"
    with pytest.raises(ScaffoldError, match="more than one sheet"):
        scaffold(bundle, app=APP, selector="Same")


def test_all_sheets_get_unique_keys_and_accented_titles_stay_valid():
    bundle = _export(
        [
            _sheet("sh1", "Télétravail", []),
            _sheet("sh2", "Absences globales (Sans Télétravail / Formation)", []),
            _sheet("sh3", "Télétravail", []),
            _sheet("sh4", "123 numeric", []),
        ]
    )
    spec, rows = scaffold(bundle, app=APP, all_sheets=True)
    keys = [row["key"] for row in rows]
    assert len(set(keys)) == 4
    assert "teletravail" in keys
    assert "teletravail_2" in keys
    assert all(key[0].isalpha() or key[0] == "_" for key in keys)
    assert all(len(key) <= 64 for key in keys)
    parse_spec(dump(spec))


def test_a_duplicate_cell_id_is_refused():
    bundle = _export([_sheet("sh1", "Sheet", [_cell("abc", "kpi"), _cell("abc", "kpi")])])
    with pytest.raises(ScaffoldError, match="twice"):
        scaffold(bundle, app=APP, selector="sh1")


def test_a_non_export_artifact_is_refused():
    with pytest.raises(ScaffoldError, match="not a qlix/frontend-export"):
        scaffold({"kind": "something/else", "schemaVersion": 1}, app=APP, selector="sh1")
    with pytest.raises(ScaffoldError, match="schemaVersion"):
        scaffold({"kind": "qlix/frontend-export", "schemaVersion": 2}, app=APP, selector="sh1")


def test_missing_selector_and_unknown_sheet_are_refused():
    bundle = _export([_sheet("sh1", "Sheet", [])])
    with pytest.raises(ScaffoldError, match="--sheet"):
        scaffold(bundle, app=APP)
    with pytest.raises(ScaffoldError, match="No sheet matches"):
        scaffold(bundle, app=APP, selector="absent")


def test_cli_writes_once_and_reports_the_next_step(tmp_path, capsys):
    export = tmp_path / "export.json"
    export.write_text(json.dumps(_export([_sheet("sh1", "Sheet", [_cell("abc", "kpi")])])), "utf-8")
    output = tmp_path / "sheets.yaml"
    args = [
        "app",
        "scaffold-sheet",
        str(export),
        "--app",
        APP,
        "--sheet",
        "sh1",
        "--output",
        str(output),
    ]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kind"] == "qlix/sheet-scaffold"
    assert report["sheets"][0]["unmanaged"] == 1
    assert "app adopt" in report["next"]
    assert parse_spec(output.read_text("utf-8")).sheets["sheet"].id == "sh1"
    # Private artifact creation never overwrites.
    assert main(args) == 1
    assert "already exists" in capsys.readouterr().err
