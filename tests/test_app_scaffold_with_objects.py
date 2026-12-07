"""The declaring scaffold: what it claims and how it verifies it."""

from qlix.app_sheet_scaffold import dump, scaffold
from qlix.dsl.spec import parse_spec

APP_ID = "00000000-0000-4000-8000-000000000001"
APP = "crm_app"


def _sheet(cells, visualizations):
    return {
        "id": "sh1",
        "title": "Sheet",
        "properties": {"columns": 24, "rows": 23, "cells": cells},
        "visualizations": visualizations,
    }


def _export(sheets, masters=None):
    return {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP_ID},
        "snapshot": {"appId": APP_ID, "sheets": sheets},
        "library": {"appId": APP_ID, "masterLibraryComplete": True, "masters": masters or {}},
    }


def _text_object(object_id, markdown="hello"):
    return {
        "id": object_id,
        "properties": {
            "qInfo": {"qId": object_id, "qType": "text-image"},
            "qMetaDef": {},
            "showTitles": False,
            "title": "",
            "subtitle": "",
            "footnote": "",
            "visualization": "text-image",
            "markdown": markdown,
        },
        "children": [],
    }


def _cell(name, kind, col, row, colspan, rowspan):
    return {
        "name": name,
        "type": kind,
        "col": col,
        "row": row,
        "colspan": colspan,
        "rowspan": rowspan,
        "bounds": {"x": 0, "y": 0, "width": 50, "height": 26.1},
    }


def test_a_reproducible_object_is_declared_and_an_unsupported_one_is_not():
    export = _export(
        [
            _sheet(
                [_cell("note1", "text-image", 0, 0, 12, 6)],
                [_text_object("note1")],
            )
        ]
    )
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    sheet = spec["sheets"]["sheet"]
    assert [declaration["id"] for declaration in sheet["objects"].values()] == ["note1"]
    assert sheet["unmanaged"] == []
    assert rows[0]["declared"] == 1
    parse_spec(dump(spec))


def test_an_object_the_converter_cannot_build_stays_unmanaged_with_a_reason():
    export = _export(
        [
            _sheet(
                [_cell("note1", "text-image", 0, 0, 12, 6)],
                [
                    {
                        "id": "note1",
                        "properties": {
                            "qInfo": {"qId": "note1", "qType": "text-image"},
                            "qMetaDef": {},
                        },
                        "children": [],
                    }
                ],
            )
        ]
    )
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert [item["id"] for item in spec["sheets"]["sheet"]["unmanaged"]] == ["note1"]
    assert "markdown" in rows[0]["skipped"]["note1"]


def test_a_filter_child_title_and_label_are_declared_separately():
    child = {
        "id": "lb1",
        "properties": {
            "qInfo": {"qId": "lb1", "qType": "listbox"},
            "qMetaDef": {},
            "visualization": "listbox",
            "title": "Active staff",
            "showTitles": True,
            "subtitle": "",
            "footnote": "",
            "disableNavMenu": False,
            "showDetails": False,
            "showDetailsExpression": False,
            "qListObjectDef": {
                "qShowAlternatives": True,
                "qDef": {
                    "qFieldDefs": ["=StaffId & '-' & Name"],
                    "qFieldLabels": ["=StaffId & '-' & Name"],
                },
            },
        },
    }
    filter_object = {
        "id": "flt1",
        "properties": {
            "qInfo": {"qId": "flt1", "qType": "filterpane"},
            "qMetaDef": {},
            "showTitles": False,
            "title": "",
            "subtitle": "",
            "footnote": "",
            "visualization": "filterpane",
            "version": "0.19.2",
            "qChildListDef": {"qData": {}},
        },
        "children": [child],
    }
    export = _export([_sheet([_cell("flt1", "filterpane", 0, 0, 12, 2)], [filter_object])])
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    declaration = spec["sheets"]["sheet"]["objects"]["flt1"]
    assert declaration["listbox_ids"] == {"staffid_name": "lb1"}
    assert declaration["listbox_options"]["staffid_name"]["title"] == "Active staff"
    # The dimension keeps the field label the app stores, not the child's title.
    assert spec["dimensions"]["staffid_name"]["label"] == "=StaffId & '-' & Name"
    assert rows[0]["declared_entities"] == 2


def test_kpi_scaffold_round_trip_and_link_refusal():
    from qlix.dsl.compiler import compile_spec

    original = parse_spec(
        {
            "version": 1,
            "app": APP,
            "dimensions": {},
            "measures": {
                "total": {
                    "expression": "Sum(Amount)",
                    "label": "Total",
                    "format": "integer",
                    "inline": True,
                }
            },
            "sheets": {
                "sheet": {
                    "id": "sh1",
                    "title": "Sheet",
                    "grid": [24, 23],
                    "objects": {
                        "total": {
                            "id": "kpi1",
                            "type": "kpi",
                            "measure": "total",
                            "position": [0, 0, 12, 6],
                        }
                    },
                }
            },
        }
    )
    compiled = compile_spec(original)["sheets"][0]
    kpi = compiled["children"][0]
    sheet = _sheet(compiled["properties"]["cells"], [kpi])
    spec, rows = scaffold(_export([sheet]), app=APP, selector="sh1", declare=True)
    assert rows[0]["declared"] == 1
    assert spec["sheets"]["sheet"]["objects"]["kpi1"]["type"] == "kpi"
    assert not spec["sheets"]["sheet"]["unmanaged"]
    parse_spec(dump(spec))

    # The compiler currently owns these defaults. If a live KPI omits one,
    # the scaffold must not claim it reproduces the object.
    for key in ("showMeasureTitle", "showSecondMeasureTitle", "textAlign", "fontSize"):
        value = kpi["properties"].pop(key)
        partial, report = scaffold(_export([sheet]), app=APP, selector="sh1", declare=True)
        assert partial["sheets"]["sheet"]["objects"] == {}
        assert [item["id"] for item in partial["sheets"]["sheet"]["unmanaged"]] == ["kpi1"]
        assert "does not reproduce" in report[0]["skipped"]["kpi1"]
        kpi["properties"][key] = value

    kpi["properties"]["useLink"] = True
    spec, rows = scaffold(_export([sheet]), app=APP, selector="sh1", declare=True)
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert [item["id"] for item in spec["sheets"]["sheet"]["unmanaged"]] == ["kpi1"]
    assert "sheet link" in rows[0]["skipped"]["kpi1"]
