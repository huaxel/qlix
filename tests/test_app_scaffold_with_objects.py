"""The declaring scaffold: what it claims and how it verifies it."""

import pytest

from qlix.app_scaffold_objects import (
    ObjectBuilder,
    ScaffoldError,
    _demote_failures,
    _invalid_declarations,
    _mismatch_paths,
    _number_format,
    _prune,
    _Skip,
    _table_declaration,
    _table_sort_keys,
)
from qlix.app_sheet_scaffold import dump, scaffold
from qlix.dsl.compiler import compile_spec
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


def test_mismatch_paths_explain_array_drift_without_live_values():
    expected = {"qMeasures": [{"qDef": {"qDef": "Sum(Sales)"}}]}
    actual = {"qMeasures": [{"qDef": {"qDef": "PRIVATE_EXPRESSION", "qTags": []}}]}

    paths = _mismatch_paths(expected, actual)
    assert paths == ["/qMeasures/0/qDef/qTags", "/qMeasures/0/qDef/qDef"]
    assert "PRIVATE_EXPRESSION" not in " ".join(paths)
    assert _mismatch_paths({"color": {"base": 1}}, {"color": {"base": 1, "engine": True}}) == []


def test_native_set_variable_button_round_trips_as_a_declared_object():
    action = {
        "actionLabel": "Apply",
        "actionType": "setVariable",
        "automation": "",
        "automationId": "",
        "automationNotificationDuration": 4,
        "automationOpenLinkSameWindow": False,
        "automationPostData": False,
        "automationShowNotification": False,
        "automationTriggered": False,
        "bookmark": "",
        "cId": "client-generated",
        "cyclicDimensionId": "",
        "field": "",
        "indexStepper": 1,
        "partial": False,
        "showSystemVariables": True,
        "softLock": False,
        "variable": "vSelectedYear",
        "value": "2026",
    }
    button = {
        "id": "button1",
        "properties": {
            "qInfo": {"qId": "button1", "qType": "action-button"},
            "qMetaDef": {},
            "showTitles": False,
            "title": "",
            "subtitle": "",
            "footnote": "",
            "visualization": "action-button",
            "version": "1.42.0",
            "useEnabledCondition": False,
            "enabledCondition": 1,
            "actions": [action],
            "runtimeExpressionEvaluation": False,
            "navigation": {"action": "none", "sheet": "", "chartId": ""},
            "style": {
                "label": "Apply",
                "showLabel": True,
                "background": {"color": "#ffffff"},
            },
        },
        "children": [],
    }
    export = _export([_sheet([_cell("button1", "action-button", 0, 0, 12, 4)], [button])])
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    declared = list(spec["sheets"]["sheet"]["objects"].values())
    assert len(declared) == 1, rows[0]["skipped"]
    assert declared[0]["button_label"] == "Apply"
    assert declared[0]["button_actions"] == [
        {
            "variable": "vSelectedYear",
            "value": "2026",
            "action_label": "Apply",
            "show_system_variables": True,
        }
    ]
    assert spec["sheets"]["sheet"]["unmanaged"] == []
    assert rows[0]["declared"] == 1

    button["properties"].pop("version")
    spec_without_version, _ = scaffold(
        _export([_sheet([_cell("button1", "action-button", 0, 0, 12, 4)], [button])]),
        app=APP,
        selector="sh1",
        declare=True,
    )
    declaration = next(iter(spec_without_version["sheets"]["sheet"]["objects"].values()))
    assert "renderer_version" not in declaration
    compiled = compile_spec(parse_spec(spec_without_version))["sheets"][0]["children"][0][
        "properties"
    ]
    assert "version" not in compiled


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


def test_filter_is_demoted_when_a_nested_child_does_not_reproduce():
    from qlix.dsl.compiler import compile_spec

    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"region": {"field": "Region", "label": "Region", "inline": True}},
        "measures": {},
        "sheets": {
            "sheet": {
                "title": "Sheet",
                "grid": [24, 23],
                "objects": {
                    "filter": {
                        "id": "flt1",
                        "type": "filter",
                        "dimensions": ["region"],
                        "listbox_ids": {"region": "lb1"},
                        "listbox_options": {"region": {"field_labels": ["Region"]}},
                        "position": [0, 0, 12, 4],
                    }
                },
                "unmanaged": [],
            }
        },
    }
    pane = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]
    child = pane["children"][0]
    live = {pane["id"]: pane["properties"], child["id"]: child["properties"]}
    live[child["id"]]["qListObjectDef"]["qDef"]["qFieldLabels"] = ["Changed"]
    report = {}

    assert _demote_failures(spec, live, report)
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert spec["sheets"]["sheet"]["unmanaged"] == [{"id": "flt1", "type": "filterpane"}]
    assert "nested child 'lb1'" in report["flt1"]


def test_orphan_invalid_master_does_not_break_empty_scaffold():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"orphan": {"label": ""}},
        "measures": {},
        "sheets": {
            "sheet": {
                "title": "Sheet",
                "grid": [24, 23],
                "objects": {},
                "unmanaged": [],
            }
        },
    }
    assert not _demote_failures(spec, {}, {})
    assert spec["dimensions"] == {}


def test_invalid_declaration_isolated_without_demoting_valid_siblings():
    export = _export(
        [
            _sheet(
                [
                    _cell("bad", "text-image", 0, 0, 6, 4),
                    _cell("good", "text-image", 6, 0, 6, 4),
                ],
                [_text_object("bad"), _text_object("good")],
            )
        ]
    )
    spec, _ = scaffold(export, app=APP, selector="sh1", declare=True)
    objects = spec["sheets"]["sheet"]["objects"]
    bad = next(key for key, value in objects.items() if value["id"] == "bad")
    objects[bad]["type"] = "bar"
    report = {}

    assert _demote_failures(spec, {}, report)
    assert [value["id"] for value in spec["sheets"]["sheet"]["objects"].values()] == ["good"]
    assert spec["sheets"]["sheet"]["unmanaged"] == [{"id": "bad"}]
    assert report["bad"].startswith("invalid:")


def test_two_dimension_bar_is_locally_unmanaged_without_demoting_siblings():
    bar = {
        "id": "bar1",
        "properties": {
            "qInfo": {"qId": "bar1", "qType": "barchart"},
            "qMetaDef": {},
            "visualization": "barchart",
            "barGrouping": {"grouping": "grouped"},
            "qHyperCubeDef": {
                "qDimensions": [
                    {"qDef": {"qFieldDefs": ["Region"]}},
                    {"qDef": {"qFieldDefs": ["Year"]}},
                ],
                "qMeasures": [{"qDef": {"qDef": "Sum(Amount)"}}],
            },
        },
        "children": [],
    }
    export = _export(
        [
            _sheet(
                [
                    _cell("bar1", "barchart", 0, 0, 12, 8),
                    _cell("note1", "text-image", 12, 0, 12, 4),
                ],
                [bar, _text_object("note1")],
            )
        ]
    )
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    assert {obj["type"] for obj in spec["sheets"]["sheet"]["objects"].values()} == {"text"}
    assert spec["sheets"]["sheet"]["unmanaged"] == [{"id": "bar1", "type": "barchart"}]
    assert "exactly one dimension" in rows[0]["skipped"]["bar1"]


def test_table_sort_order_uses_compact_priority_keys():
    cube = {
        "qInterColumnSortOrder": [0, 2, 1],
        "qDimensions": [
            {
                "qDef": {
                    "qSortCriterias": [
                        {"qSortByNumeric": 1, "qSortByAscii": 1},
                    ]
                }
            },
            {"qDef": {"qSortCriterias": [{"qSortByNumeric": -1}]}},
        ],
        "qMeasures": [{"qSortBy": {"qSortByNumeric": -1}}],
    }
    assert _table_sort_keys(cube, ["d0", "d1", "m0"]) == [
        {"column": "d0", "direction": "asc"},
        {"column": "m0", "direction": "desc"},
        {"column": "d1", "direction": "desc", "mode": "numeric"},
    ]
    assert _table_sort_keys(
        {
            "qInterColumnSortOrder": [0],
            "qDimensions": [
                {
                    "qDef": {
                        "qSortCriterias": [
                            {
                                "qSortByNumeric": -1,
                                "qSortByLoadOrder": 1,
                                "qExpression": {},
                            }
                        ]
                    }
                }
            ],
        },
        ["d0"],
    ) == [{"column": "d0", "direction": "desc", "mode": "numeric"}]
    with pytest.raises(_Skip, match="not a column permutation"):
        _table_sort_keys({"qInterColumnSortOrder": [0, 0, 1]}, ["d0", "d1", "m0"])
    for load_order, direction in ((1, "asc"), (-1, "desc")):
        assert _table_sort_keys(
            {
                "qInterColumnSortOrder": [0],
                "qDimensions": [
                    {
                        "qDef": {
                            "qSortCriterias": [{"qSortByLoadOrder": load_order, "qExpression": {}}]
                        }
                    }
                ],
            },
            ["d0"],
        ) == [{"column": "d0", "direction": direction, "mode": "load_order"}]
    for direction in (True, {"invalid": 1}):
        with pytest.raises(_Skip, match="direction"):
            _table_sort_keys(
                {
                    "qInterColumnSortOrder": [0],
                    "qDimensions": [{"qDef": {"qSortCriterias": [{"qSortByNumeric": direction}]}}],
                },
                ["d0"],
            )


def test_multi_measure_table_declaration_compiles_all_columns():
    properties = {
        "qHyperCubeDef": {
            "qDimensions": [{"qDef": {"qFieldDefs": ["Region"], "qFieldLabels": ["Region"]}}],
            "qMeasures": [
                {"qDef": {"qDef": "Sum(Sales)", "qLabel": "Sales"}},
                {"qDef": {"qDef": "Sum(Cost)", "qLabel": "Cost"}},
            ],
            "columnWidths": [100, 120, 140],
        },
        "showTitles": False,
    }
    builder = ObjectBuilder(APP)
    declaration = _table_declaration(builder, properties, {})
    assert len(declaration["measures"]) == 2
    assert [style["width"] for style in declaration["columns"].values()] == [100, 120, 140]
    declaration.update(id="tbl1", position=[0, 0, 12, 8])
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": builder.dimensions,
        "measures": builder.measures,
        "sheets": {
            "sheet": {
                "title": "Sheet",
                "grid": [24, 23],
                "objects": {"tbl1": declaration},
            }
        },
    }
    table = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert [item["qDef"]["qDef"] for item in table["qHyperCubeDef"]["qMeasures"]] == [
        "Sum(Sales)",
        "Sum(Cost)",
    ]
    assert table["qHyperCubeDef"]["columnWidths"] == [100, 120, 140]


def test_derived_scaffold_keys_do_not_end_with_separator_before_collision_suffix():
    builder = ObjectBuilder(APP)
    name = "a" * 39 + "_more"
    first = builder.unique("obj", name, {})
    second = builder.unique("obj", name, {first: {}})
    assert second == "a" * 39 + "_2"


def test_pruning_keeps_plural_measure_references():
    spec = {
        "dimensions": {"region": {}, "unused": {}},
        "measures": {"sales": {}, "cost": {}, "unused": {}},
        "sheets": {
            "main": {
                "objects": {
                    "bar": {
                        "dimensions": ["region"],
                        "measures": ["sales", "cost"],
                    }
                }
            }
        },
    }
    _prune(spec)
    assert set(spec["dimensions"]) == {"region"}
    assert set(spec["measures"]) == {"sales", "cost"}


def test_a_simple_bar_chart_is_proposed_from_its_cube_and_presentation():
    bar = {
        "id": "bar1",
        "properties": {
            "qInfo": {"qId": "bar1", "qType": "barchart"},
            "qMetaDef": {},
            "visualization": "barchart",
            "version": "1.35.2",
            "showTitles": True,
            "title": "Sales",
            "barGrouping": {"grouping": "grouped"},
            "orientation": "vertical",
            "dataPoint": {
                "showLabels": False,
                "showTotalLabels": False,
                "showSegmentLabels": False,
            },
            "qHyperCubeDef": {
                "qDimensions": [{"qDef": {"qFieldDefs": ["Region"], "qFieldLabels": ["Region"]}}],
                "qMeasures": [
                    {"qDef": {"qDef": "Sum(Amount)", "qLabel": "Sales", "qNumFormat": {}}}
                ],
            },
        },
        "children": [],
    }
    from qlix.app_scaffold_objects import ObjectBuilder, _bar_declaration

    builder = ObjectBuilder(APP)
    declaration = _bar_declaration(builder, bar["properties"], {})
    declaration.update(id="bar1", position=[0, 0, 12, 8])
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": builder.dimensions,
        "measures": builder.measures,
        "sheets": {
            "sheet": {
                "title": "Sheet",
                "grid": [24, 23],
                "objects": {"bar1": declaration},
            }
        },
    }
    compiled = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert compiled["qInfo"]["qType"] == "barchart"
    assert compiled["barGrouping"] == {"grouping": "grouped"}
    assert compiled["orientation"] == "vertical"
    assert compiled["dataPoint"] == {
        "showLabels": False,
        "showTotalLabels": False,
        "showSegmentLabels": False,
    }


def test_builder_avoids_cross_namespace_dimension_measure_key_collisions():
    builder = ObjectBuilder(APP)
    dimension = builder.dimension(
        {"qDef": {"qFieldDefs": ["Sales"], "qFieldLabels": ["Sales"]}}, {}
    )
    measure = builder.measure({"qDef": {"qDef": "Sum(Sales)", "qLabel": "Sales"}}, {})
    assert dimension == "sales"
    assert measure != dimension
    assert measure in builder.measures


def test_number_format_scaffold_refuses_unknown_properties():
    with pytest.raises(_Skip, match="unsupported properties"):
        _number_format({"qNumFormat": {"qType": "F", "qFmt": "0.00", "qVendorKey": "preserve me"}})


def test_demote_failures_reports_spec_errors_when_no_declarations_exist():
    with pytest.raises(ScaffoldError, match="invalid for interacting declarations"):
        _demote_failures(
            {
                "version": 1,
                "app": APP,
                "dimensions": {},
                "measures": {},
                "sheets": {
                    "sheet": {
                        "title": "Sheet",
                        "grid": [24, 12],
                        "objects": {},
                        "unexpected": True,
                    }
                },
            },
            {},
            {},
        )


def test_interacting_invalid_declarations_are_isolated_one_at_a_time():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {},
        "measures": {},
        "sheets": {"sheet": {"title": "Sheet", "grid": [24, 23], "objects": {}}},
    }
    left = {"id": "left", "type": "text", "markdown": "left", "position": [0, 0, 6, 6]}
    right = {"id": "right", "type": "text", "markdown": "right", "position": [0, 0, 6, 6]}
    invalid = _invalid_declarations(spec, [("sheet", "left", left), ("sheet", "right", right)])
    assert [object_key for _, object_key, _, _ in invalid] == ["right"]


def test_converter_refuses_a_mismatched_cell_type_locally():
    export = _export(
        [
            _sheet(
                [_cell("note1", "auto-chart", 0, 0, 12, 6)],
                [_text_object("note1")],
            )
        ]
    )
    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert [item["id"] for item in spec["sheets"]["sheet"]["unmanaged"]] == ["note1"]
    assert "cell type 'auto-chart'" in rows[0]["skipped"]["note1"]


def test_scaffold_preserves_auto_chart_cell_type_for_a_kpi():
    original = parse_spec(
        {
            "version": 1,
            "app": APP,
            "dimensions": {},
            "measures": {
                "total": {
                    "expression": "Sum(Sales)",
                    "label": "Total",
                    "inline": True,
                    "format": "integer",
                }
            },
            "sheets": {
                "main": {
                    "id": "sh1",
                    "title": "Sheet",
                    "grid": [24, 23],
                    "objects": {
                        "kpi": {
                            "id": "kpi1",
                            "type": "kpi",
                            "measure": "total",
                            "position": [0, 0, 12, 4],
                        }
                    },
                }
            },
        }
    )
    compiled = compile_spec(original)["sheets"][0]
    compiled["properties"]["cells"][0]["type"] = "auto-chart"
    export = _export(
        [
            {
                "id": "sh1",
                "title": "Sheet",
                "properties": compiled["properties"],
                "visualizations": compiled["children"],
            }
        ]
    )

    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    declaration = next(iter(spec["sheets"]["sheet"]["objects"].values()))
    assert declaration["cell_type"] == "auto-chart"
    assert rows[0]["declared"] == 1
    assert spec["sheets"]["sheet"]["unmanaged"] == []
    result = compile_spec(parse_spec(spec))["sheets"][0]
    assert result["properties"]["cells"][0]["type"] == "auto-chart"
    assert result["children"][0]["properties"]["qInfo"]["qType"] == "kpi"


def _filter_fixture(children):
    pane = {
        "id": "flt1",
        "properties": {
            "qInfo": {"qId": "flt1", "qType": "filterpane"},
            "qMetaDef": {},
            "showTitles": False,
            "title": "",
            "subtitle": "",
            "footnote": "",
            "visualization": "filterpane",
            "qChildListDef": {"qData": {}},
        },
        "children": children,
    }
    return _export([_sheet([_cell("flt1", "filterpane", 0, 0, 12, 2)], [pane])])


def _filter_child(object_id, *, labels=None, label_expression=None):
    definition = {"qFieldDefs": ["Region"]}
    if labels is not None:
        definition["qFieldLabels"] = labels
    if label_expression is not None:
        definition["qLabelExpression"] = label_expression
    return {
        "id": object_id,
        "properties": {
            "qInfo": {"qId": object_id, "qType": "listbox"},
            "qMetaDef": {},
            "disableNavMenu": False,
            "showTitles": True,
            "showDetails": False,
            "subtitle": "",
            "footnote": "",
            "visualization": "listbox",
            "title": "Region",
            "qListObjectDef": {
                "qShowAlternatives": True,
                "qExpressions": [],
                "qFrequencyMode": "N",
                "qOtherTotalSpec": {},
                "qDef": {
                    "qGrouping": "N",
                    **definition,
                    "qSortCriterias": [
                        {
                            "qSortByNumeric": 1,
                            "qSortByAscii": 1,
                            "qSortByLoadOrder": 1,
                            "qExpression": {},
                            "qSortByState": 1,
                        }
                    ],
                    "qNumberPresentations": [],
                    "qActiveField": 0,
                    "autoSort": True,
                    "cId": "dimension-cell-id",
                },
                "qInitialDataFetch": [],
            },
        },
    }


def test_library_filter_child_with_empty_labels_is_declared():
    child = _filter_child("lb1", labels=[])
    child["properties"]["title"] = "Region"
    child["properties"]["qListObjectDef"]["qLibraryId"] = "dim1"
    child["properties"]["qListObjectDef"]["qDef"]["qFieldDefs"] = []
    export = _filter_fixture([child])
    export["library"]["masters"] = {
        "dim1": {
            "properties": {
                "qMetaDef": {"title": "Region"},
                "qDim": {"qFieldDefs": ["Region"], "qFieldLabels": ["Region"], "qGrouping": "N"},
            }
        }
    }

    spec, rows = scaffold(export, app=APP, selector="sh1", declare=True)
    assert len(spec["sheets"]["sheet"]["objects"]) == 1, rows[0]["skipped"]
    declaration = next(iter(spec["sheets"]["sheet"]["objects"].values()))
    options = declaration["listbox_options"]["region"]
    assert options == {
        "title": "Region",
        "field_labels": [],
        "show_details": False,
        "sort_criterion": {"mode": "auto", "direction": "asc"},
    }
    child_spec = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["children"][0]
    assert child_spec["properties"]["qListObjectDef"]["qDef"]["qFieldLabels"] == []


@pytest.mark.parametrize(("labels", "expected_present"), [(None, False), ([], True)])
def test_scaffold_distinguishes_absent_and_empty_child_labels(labels, expected_present):
    spec, _ = scaffold(
        _filter_fixture([_filter_child("lb1", labels=labels, label_expression="=$(vChildLabel)")]),
        app=APP,
        selector="sh1",
        declare=True,
    )
    options = spec["sheets"]["sheet"]["objects"]["flt1"]["listbox_options"]["region"]
    if expected_present:
        assert options["field_labels"] == []
    else:
        assert options["omit_field_labels"] is True
    child = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["children"][0]
    qdef = child["properties"]["qListObjectDef"]["qDef"]
    assert ("qFieldLabels" in qdef) is expected_present
    assert qdef["qLabelExpression"] == "=$(vChildLabel)"


def test_malformed_filter_child_labels_demote_only_that_filter():
    spec, rows = scaffold(
        _filter_fixture([_filter_child("lb1", labels=[7])]),
        app=APP,
        selector="sh1",
        declare=True,
    )
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert "field labels are not a string list" in rows[0]["skipped"]["flt1"]


def test_filter_with_an_extra_live_child_is_demoted():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"region": {"field": "Region", "label": "Region", "inline": True}},
        "measures": {},
        "sheets": {
            "sheet": {
                "title": "Sheet",
                "grid": [24, 23],
                "objects": {
                    "filter": {
                        "id": "flt1",
                        "type": "filter",
                        "dimensions": ["region"],
                        "listbox_ids": {"region": "lb1"},
                        "position": [0, 0, 12, 4],
                    }
                },
                "unmanaged": [],
            }
        },
    }
    compiled = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]
    live = {compiled["id"]: compiled["properties"]}
    live.update({child["id"]: child["properties"] for child in compiled["children"]})
    report = {}

    assert _demote_failures(spec, live, report, {compiled["id"]: {"lb1", "extra"}})
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert "child inventory differs" in report[compiled["id"]]


def test_filter_child_label_arity_is_refused_locally():
    spec, rows = scaffold(
        _filter_fixture([_filter_child("lb1", labels=["one", "two"])]),
        app=APP,
        selector="sh1",
        declare=True,
    )
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert "field-label count differs" in rows[0]["skipped"]["flt1"]


def test_duplicate_filter_children_for_one_dimension_are_refused():
    spec, rows = scaffold(
        _filter_fixture(
            [
                _filter_child("lb1", labels=["Region"]),
                _filter_child("lb2", labels=["Region"]),
            ]
        ),
        app=APP,
        selector="sh1",
        declare=True,
    )
    assert spec["sheets"]["sheet"]["objects"] == {}
    assert "multiple children for the same dimension" in rows[0]["skipped"]["flt1"]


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
                "qExpressions": [],
                "qFrequencyMode": "N",
                "qOtherTotalSpec": {},
                "qDef": {
                    "qGrouping": "N",
                    "qFieldDefs": ["=StaffId & '-' & Name"],
                    "qFieldLabels": ["=StaffId & '-' & Name"],
                    "qLabelExpression": "$(f.Trans(t.regime))",
                    "qSortCriterias": [
                        {
                            "qSortByNumeric": 1,
                            "qSortByLoadOrder": 1,
                            "qExpression": {},
                            "qSortByState": 1,
                        }
                    ],
                    "qNumberPresentations": [],
                    "qActiveField": 0,
                    "autoSort": True,
                    "cId": "dimension-cell-id",
                },
                "qInitialDataFetch": [],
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
    assert declaration["listbox_options"]["staffid_name"]["field_labels"] == [
        "=StaffId & '-' & Name"
    ]
    assert declaration["listbox_options"]["staffid_name"]["label_expression"] == (
        "$(f.Trans(t.regime))"
    )
    # The dimension keeps the field label the app stores, not the child's title.
    assert spec["dimensions"]["staffid_name"]["label"] == "=StaffId & '-' & Name"
    assert rows[0]["declared_entities"] == 2
    compiled = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["children"][0]
    child_def = compiled["properties"]["qListObjectDef"]["qDef"]
    assert child_def["qFieldLabels"] == ["=StaffId & '-' & Name"]
    assert child_def["qLabelExpression"] == "$(f.Trans(t.regime))"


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
