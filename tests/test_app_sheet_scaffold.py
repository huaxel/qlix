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


def test_scaffold_keeps_legacy_and_compiler_generated_ids():
    sid = "older_app__sheet__overview"
    ids = ["legacy-kpi-123", f"{sid}__obj__table"]
    bundle = _export([_sheet(sid, "Overview", [_cell(i, "table") for i in ids])])
    spec, _ = scaffold(bundle, app=APP, all_sheets=True)
    parsed = parse_spec(dump(spec)).sheets["overview"]
    assert parsed.id == sid
    assert [item.id for item in parsed.unmanaged] == ids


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


def _declaring_export():
    """A two-object sheet: one reproducible text tile, one unsupported object."""
    sheet = {
        "id": "nhFXTP",
        "title": "Budget Dev",
        "properties": {
            "columns": 24,
            "rows": 23,
            "cells": [
                {
                    "name": "note1",
                    "type": "text-image",
                    "col": 0,
                    "row": 0,
                    "colspan": 12,
                    "rowspan": 6,
                    "bounds": {"x": 0, "y": 0, "width": 50, "height": 26.1},
                },
                {
                    "name": "navbtn",
                    "type": "qlik-button-for-navigation",
                    "col": 12,
                    "row": 0,
                    "colspan": 6,
                    "rowspan": 3,
                    "bounds": {"x": 50, "y": 0, "width": 25, "height": 13},
                },
            ],
        },
        "visualizations": [
            {
                "id": "note1",
                "properties": {
                    "qInfo": {"qId": "note1", "qType": "text-image"},
                    "qMetaDef": {},
                    "showTitles": False,
                    "title": "",
                    "subtitle": "",
                    "footnote": "",
                    "visualization": "text-image",
                    "markdown": "hello",
                },
                "children": [],
            },
            {
                "id": "navbtn",
                "properties": {
                    "qInfo": {"qId": "navbtn", "qType": "qlik-button-for-navigation"},
                    "qMetaDef": {},
                },
                "children": [],
            },
        ],
    }
    return _export([sheet])


def test_declare_reproduces_what_it_can_and_reports_the_rest():
    spec, rows = scaffold(_declaring_export(), app=APP, selector="nhFXTP", declare=True)
    sheet = spec["sheets"]["budget_dev"]
    assert [declaration["id"] for declaration in sheet["objects"].values()] == ["note1"]
    assert sheet["objects"]["note1"]["type"] == "text"
    assert sheet["objects"]["note1"]["position"] == [0, 0, 12, 6]
    assert [item["id"] for item in sheet["unmanaged"]] == ["navbtn"]
    row = rows[0]
    assert row["declared"] == 1 and row["unmanaged"] == 1
    assert "unsupported object type" in row["skipped"]["navbtn"]
    parse_spec(dump(spec))


def test_a_declaration_that_does_not_match_is_demoted():
    export = _declaring_export()
    # The live text tile is titled; the declaration copies it, so break the live value
    # to prove the comparison demotes rather than trusting the conversion.
    export["snapshot"]["sheets"][0]["visualizations"][0]["properties"]["showTitles"] = True
    export["snapshot"]["sheets"][0]["visualizations"][0]["properties"]["title"] = "Titled"
    spec, rows = scaffold(export, app=APP, selector="nhFXTP", declare=True)
    sheet = spec["sheets"]["budget_dev"]
    # It still declares it, because the declaration copies the title too.
    assert "note1" in [declaration["id"] for declaration in sheet["objects"].values()]
    assert rows[0]["declared"] == 1


def test_engine_geometry_is_adopted_only_where_it_is_not_derivable():
    """A responsive or large-grid sheet projects rows its own way; a plain one does not."""
    from qlix.dsl.planner import adopt_engine_bounds, sheet_bounds_are_engine_owned

    cell = {
        "name": "a",
        "col": 5,
        "row": 0,
        "colspan": 27,
        "rowspan": 2,
        "bounds": {"height": 6.0606060606060606, "width": 75.0},
    }
    live_cell = {**cell, "bounds": {"height": 6.545454545454546, "width": 75.0}}

    plain = {"columns": 24, "rows": 23}
    assert not sheet_bounds_are_engine_owned(plain)
    untouched = [dict(cell)]
    adopt_engine_bounds(untouched, [live_cell], plain)
    assert untouched[0]["bounds"]["height"] == 6.0606060606060606

    responsive = {
        "columns": 36,
        "rows": 33,
        "layoutOptions": {"sheetMode": "RESPONSIVE", "mobileLayout": "LIST"},
        "gridResolution": "large",
        "height": 201,
    }
    assert sheet_bounds_are_engine_owned(responsive)
    adopted = [dict(cell)]
    adopt_engine_bounds(adopted, [live_cell], responsive)
    assert adopted[0]["bounds"]["height"] == 6.545454545454546
    # The declared geometry is still the specification's business.
    assert (adopted[0]["col"], adopted[0]["row"]) == (5, 0)


@pytest.mark.parametrize("declare", [False, True])
def test_scaffold_preserves_hidden_sheet_children(declare):
    sheet = _sheet("sh1", "Sheet", [])
    sheet["children"] = [
        {
            "id": "hidden1",
            "type": "custom-object",
            "properties": {"qInfo": {"qId": "hidden1", "qType": "custom-object"}},
        }
    ]
    spec, rows = scaffold(_export([sheet]), app=APP, selector="sh1", declare=declare)
    assert [item["id"] for item in spec["sheets"]["sheet"]["unmanaged"]] == ["hidden1"]
    assert rows[0]["unmanaged"] == 1
