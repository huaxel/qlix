"""Adoption of an app qlix did not create: pinned IDs and library references."""

import pytest

from qlix.dsl.compiler import _blank_reference_mirrors, compile_spec, reference_mirrors
from qlix.dsl.planner import (
    PlanningError,
    _target_index,
    matches_declared,
    matches_declared_preserving_atomic_lists,
    ownership_baseline,
    plan_frontend,
    preserve_unmanaged_cells,
    reference_conflicts,
)
from qlix.dsl.spec import ValidationError, parse_spec

APP = "sample_hr"
LIVE_APP = "00000000-0000-0000-0000-000000000001"
SHEET_ID = "00000000-0000-4000-8000-000000000013"
TABLE_ID = "00000000-0000-4000-8000-000000000011"
DIM_ID = "AwFdxy"
MEAS_ID = "pGYRJM"


def _spec(**object_extra):
    objects = {
        "t": {
            "id": TABLE_ID,
            "type": "filter",
            "dimensions": ["region"],
            "position": [0, 0, 6, 4],
            **object_extra.pop("table", {}),
        }
    }
    objects.update(object_extra.pop("objects", {}))
    return {
        "version": 1,
        "app": APP,
        "dimensions": {
            "region": {"field": "Region", "label": "Region", "library_id": DIM_ID},
        },
        "measures": {
            "total": {
                "expression": "Sum(Amount)",
                "label": "Total",
                "format": "integer",
                "library_id": MEAS_ID,
            }
        },
        "sheets": {"main": {"title": "Main", "grid": [24, 12], "objects": objects}},
    }


def _with_pinned_sheet(spec, sheet_id=SHEET_ID):
    spec["sheets"]["main"]["id"] = sheet_id
    return spec


def _live_library(dim_fields=("Region",)):
    """A hand-written foreign master, not a copy of what qlix would emit.

    It carries the author-written description and no tags, which is how a master built
    in the Qlik client looks: the mirror must not depend on qlix's own defaults.
    """
    return {
        "appId": LIVE_APP,
        "masterLibraryComplete": True,
        "masters": {
            DIM_ID: {
                "id": DIM_ID,
                "type": "dimension",
                "properties": {
                    "qInfo": {"qId": DIM_ID, "qType": "dimension"},
                    "qDim": {
                        "qGrouping": "N",
                        "qFieldDefs": list(dim_fields),
                        "qFieldLabels": ["Region"],
                    },
                    "qMetaDef": {"title": "Region", "description": ""},
                },
            },
            MEAS_ID: {
                "id": MEAS_ID,
                "type": "measure",
                "properties": {
                    "qInfo": {"qId": MEAS_ID, "qType": "measure"},
                    "qMeasure": {
                        "qLabel": "Total",
                        "qDef": "Sum(Amount)",
                        "qGrouping": "N",
                        "qExpressions": [],
                        "qActiveExpression": 0,
                        "qNumFormat": {
                            "qType": "F",
                            "qnDec": 0,
                            "qUseThou": 0,
                            "qFmt": "# ##0",
                            "qDec": ",",
                            "qThou": " ",
                        },
                    },
                    "qMetaDef": {"title": "Total", "description": ""},
                },
            },
        },
    }


def test_pinned_ids_compile_for_sheets_objects_and_cells():
    compiled = compile_spec(parse_spec(_with_pinned_sheet(_spec())))
    sheet = compiled["sheets"][0]
    assert sheet["id"] == SHEET_ID
    assert sheet["children"][0]["id"] == TABLE_ID
    assert sheet["properties"]["cells"][0]["name"] == TABLE_ID


def test_auto_chart_cell_type_is_kpi_only():
    with pytest.raises(ValidationError, match="cell_type.*supported only on kpi"):
        parse_spec(
            _spec(
                objects={
                    "note": {
                        "type": "text",
                        "markdown": "note",
                        "cell_type": "auto-chart",
                        "position": [6, 0, 6, 4],
                    }
                }
            )
        )


def test_unpinned_objects_keep_derived_ids_next_to_pinned_ones():
    spec = _with_pinned_sheet(
        _spec(objects={"k": {"type": "kpi", "measure": "total", "position": [6, 0, 6, 4]}})
    )
    compiled = compile_spec(parse_spec(spec))
    ids = [child["id"] for child in compiled["sheets"][0]["children"]]
    assert TABLE_ID in ids
    assert f"{SHEET_ID}__obj__k" in ids


def test_duplicate_pinned_id_is_refused():
    spec = _spec(objects={"k": {"id": TABLE_ID, "type": "kpi", "measure": "total"}})
    spec["sheets"]["main"]["objects"]["k"]["position"] = [6, 0, 6, 4]
    with pytest.raises(ValidationError, match="declared twice"):
        parse_spec(_with_pinned_sheet(spec))


def test_existing_ids_compile_unchanged():
    obj = "stock-kpi-123"
    sheet_id = "other_app__sheet__stock"
    master = "other_app__dim__region"
    spec = _with_pinned_sheet(_spec(table={"id": obj}), sheet_id)
    spec["dimensions"]["region"]["library_id"] = master
    compiled = compile_spec(parse_spec(spec))
    sheet = compiled["sheets"][0]
    assert sheet["id"] == sheet_id
    assert sheet["properties"]["cells"][0]["name"] == obj
    assert compiled["masterDimensions"] == []
    assert (
        sheet["children"][0]["children"][0]["properties"]["qListObjectDef"]["qLibraryId"] == master
    )


def test_pinned_id_cannot_claim_implicit_object_id():
    spec = _spec(
        table={"id": f"{APP}__sheet__main__obj__k"},
        objects={"k": {"type": "kpi", "measure": "total", "position": [6, 0, 6, 4]}},
    )
    with pytest.raises(ValidationError, match="declared twice"):
        parse_spec(spec)


def test_library_reference_cannot_alias_a_generated_master():
    spec = _spec()
    spec["dimensions"]["new_region"] = {"field": "Region", "label": "New region"}
    spec["dimensions"]["region"]["library_id"] = f"{APP}__dim__new_region"
    with pytest.raises(ValidationError, match="declared twice"):
        parse_spec(spec)


def test_malformed_pinned_ids_are_refused():
    for bad in ("__reserved", "not an id", "ab", "abc/def", "aaa\n", "a" * 513):
        spec = _with_pinned_sheet(_spec(), sheet_id=bad)
        with pytest.raises(ValidationError, match="Qlik object and library IDs"):
            parse_spec(spec)


def test_referenced_masters_are_never_emitted():
    spec = _with_pinned_sheet(
        _spec(
            table={
                "listbox_options": {
                    "region": {
                        "field_labels": ["Child label"],
                        "label_expression": "=$(vRegionLabel)",
                    }
                }
            }
        )
    )
    compiled = compile_spec(parse_spec(spec))
    assert compiled["masterDimensions"] == []
    assert compiled["masterMeasures"] == []
    filter_object = compiled["sheets"][0]["children"][0]
    assert filter_object["properties"]["qInfo"]["qType"] == "filterpane"
    listbox = filter_object["children"][0]["properties"]
    assert listbox["qInfo"]["qType"] == "listbox"
    assert listbox["qListObjectDef"]["qLibraryId"] == DIM_ID
    assert listbox["qListObjectDef"]["qDef"]["qFieldDefs"] == []
    assert listbox["qListObjectDef"]["qDef"]["qFieldLabels"] == ["Child label"]
    assert listbox["qListObjectDef"]["qDef"]["qLabelExpression"] == "=$(vRegionLabel)"


def test_empty_filter_child_field_labels_are_a_valid_explicit_override():
    spec = _with_pinned_sheet(_spec(table={"listbox_options": {"region": {"field_labels": []}}}))
    child = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["children"][0]
    assert child["properties"]["qListObjectDef"]["qDef"]["qFieldLabels"] == []


def test_nested_filter_children_keep_overrides_but_standalone_listboxes_do_not():
    filter_child = {
        "id": "filter-child",
        "properties": {
            "qInfo": {"qId": "filter-child", "qType": "listbox"},
            "qListObjectDef": {
                "qLibraryId": DIM_ID,
                "qDef": {
                    "qFieldDefs": [],
                    "qFieldLabels": ["Child label"],
                    "qLabelExpression": "=$(vChildLabel)",
                },
            },
        },
    }
    filter_pane = {
        "properties": {"qInfo": {"qId": "filter", "qType": "filterpane"}},
        "children": [filter_child],
    }
    container = {
        "properties": {"qInfo": {"qId": "tabs", "qType": "container"}},
        "children": [filter_pane],
    }
    standalone = {
        "qInfo": {"qId": "standalone", "qType": "listbox"},
        "qListObjectDef": {
            "qLibraryId": DIM_ID,
            "qDef": {
                "qFieldDefs": ["Region"],
                "qFieldLabels": ["Master label"],
                "qLabelExpression": "=$(vMasterLabel)",
            },
        },
    }
    _blank_reference_mirrors(
        [{"children": [container, {"properties": standalone}]}], {DIM_ID}, set()
    )

    child_qdef = filter_child["properties"]["qListObjectDef"]["qDef"]
    assert child_qdef["qFieldLabels"] == ["Child label"]
    assert child_qdef["qLabelExpression"] == "=$(vChildLabel)"
    standalone_qdef = standalone["qListObjectDef"]["qDef"]
    assert standalone_qdef["qFieldDefs"] == []
    assert standalone_qdef["qFieldLabels"] == []
    assert "qLabelExpression" not in standalone_qdef


def test_library_filter_child_without_options_does_not_inherit_master_labels():
    for options in (None, {"region": {"title": "Region title"}}):
        table = {} if options is None else {"listbox_options": options}
        compiled = compile_spec(parse_spec(_with_pinned_sheet(_spec(table=table))))
        child = compiled["sheets"][0]["children"][0]["children"][0]["properties"]
        qdef = child["qListObjectDef"]["qDef"]
        assert qdef["qFieldLabels"] == []
        assert "qLabelExpression" not in qdef


def test_referenced_measure_carries_no_inline_expression():
    spec = _with_pinned_sheet(
        _spec(objects={"k": {"type": "kpi", "measure": "total", "position": [6, 0, 6, 4]}})
    )
    compiled = compile_spec(parse_spec(spec))
    kpi = next(
        child
        for child in compiled["sheets"][0]["children"]
        if child["properties"]["qInfo"]["qType"] == "kpi"
    )
    measure = kpi["properties"]["qHyperCubeDef"]["qMeasures"][0]
    assert measure["qLibraryId"] == MEAS_ID
    assert "qDef" not in measure["qDef"]
    assert "qLabel" not in measure["qDef"]
    assert "qLabelExpression" not in measure["qDef"]
    assert "qNumFormat" not in measure["qDef"]


def test_mirrors_describe_what_the_spec_claims():
    mirrors = reference_mirrors(parse_spec(_with_pinned_sheet(_spec())))
    assert mirrors["dimension"][DIM_ID]["qDim"]["qFieldDefs"] == ["Region"]
    assert mirrors["measure"][MEAS_ID]["qMeasure"]["qDef"] == "Sum(Amount)"


def test_matching_mirror_reports_no_conflict():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    assert reference_conflicts(spec, _live_library()) == []


def test_adoption_baseline_rejects_undeclared_array_member_properties():
    spec = parse_spec(_with_pinned_sheet(_spec(table={"type": "table"})))
    observed = {
        object_id: entity["properties"]
        for object_id, entity in _target_index(compile_spec(spec)).items()
    }
    observed[TABLE_ID]["qHyperCubeDef"]["qDimensions"][0]["unownedFlag"] = True
    with pytest.raises(PlanningError, match="Observed properties do not match"):
        ownership_baseline(spec, LIVE_APP, observed, strict_arrays=True)


def test_referenced_measure_mirror_preserves_verbatim_format_and_label_expression():
    raw_format = {"qType": "U", "qUseThou": 0, "qnDec": 10}
    source = _spec()
    source["measures"]["total"]["number_format"] = raw_format
    source["measures"]["total"]["label_expression"] = "=$(vTotalLabel)"
    spec = parse_spec(_with_pinned_sheet(source))
    library = _live_library()
    live_measure = library["masters"][MEAS_ID]["properties"]["qMeasure"]
    live_measure["qNumFormat"] = raw_format
    live_measure["qLabelExpression"] = "=$(vTotalLabel)"

    mirror = reference_mirrors(spec)["measure"][MEAS_ID]["qMeasure"]
    assert mirror["qNumFormat"] == raw_format
    assert mirror["qLabelExpression"] == "=$(vTotalLabel)"
    assert reference_conflicts(spec, library) == []
    object_source = _spec(
        objects={"total_kpi": {"type": "kpi", "measure": "total", "position": [6, 0, 6, 4]}}
    )
    object_source["measures"]["total"]["number_format"] = raw_format
    spec_with_object = parse_spec(_with_pinned_sheet(object_source))
    kpi_properties = next(
        item["properties"]
        for item in compile_spec(spec_with_object)["sheets"][0]["children"]
        if item["properties"]["qInfo"]["qType"] == "kpi"
    )
    object_measure = kpi_properties["qHyperCubeDef"]["qMeasures"][0]["qDef"]
    assert object_measure["qNumFormat"] == raw_format


def test_drifted_mirror_is_a_conflict():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    conflicts = reference_conflicts(spec, _live_library(dim_fields=["Other"]))
    assert [(item["id"], item["kind"]) for item in conflicts] == [(DIM_ID, "dimension")]
    assert "differs" in conflicts[0]["reason"]


def test_missing_reference_and_kind_mismatch_are_conflicts():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    library = _live_library()
    del library["masters"][MEAS_ID]
    library["masters"][DIM_ID]["type"] = "measure"
    reasons = {item["id"]: item["reason"] for item in reference_conflicts(spec, library)}
    assert "missing from the live library" in reasons[MEAS_ID]
    assert "declared as" in reasons[DIM_ID]


def test_incomplete_library_cannot_establish_a_missing_reference():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    library = _live_library()
    library["masterLibraryComplete"] = False
    with pytest.raises(Exception, match="complete enumeration"):
        reference_conflicts(spec, library)


def test_baseline_records_references_without_owning_them():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    baseline = ownership_baseline(spec, LIVE_APP)
    assert baseline["references"] == [
        {"id": DIM_ID, "kind": "dimension"},
        {"id": MEAS_ID, "kind": "measure"},
    ]
    compiled = compile_spec(spec)
    owned = {
        item["qInfo"]["qId"]
        for item in [*compiled["masterDimensions"], *compiled["masterMeasures"]]
    }
    assert DIM_ID not in owned and MEAS_ID not in owned


def test_plan_reports_reference_conflicts_and_blocks_review():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    snapshot = {
        "appId": LIVE_APP,
        "sheets": [
            {
                "id": SHEET_ID,
                "properties": {
                    "qInfo": {"qId": SHEET_ID, "qType": "sheet"},
                    "qMetaDef": {"title": "Main"},
                    "cells": [{"name": TABLE_ID, "type": "filterpane"}],
                },
                "visualizations": [
                    {
                        "id": TABLE_ID,
                        "properties": {
                            "qInfo": {"qId": TABLE_ID, "qType": "filterpane"},
                            "qMetaDef": {},
                            "visualization": "filterpane",
                        },
                        "children": [],
                    }
                ],
            }
        ],
        "objects": [],
        "libraryObjects": [],
    }
    plan = plan_frontend(
        spec,
        snapshot,
        app_id=LIVE_APP,
        library_snapshot=_live_library(dim_fields=["Other"]),
    )
    assert plan["status"] == "conflicts"
    assert [item["id"] for item in plan["referenceConflicts"]] == [DIM_ID]


SHEET = "shtAaa"
NOTE = "txtAaa"
FILTER = "fltAa"
NESTED = "00000000-0000-4000-8000-000000000015"
PIVOT = "pvtAaa"


def _sheet_spec(unmanaged=(("fltAa", "filterpane"), ("pvtAaa", "pivot-table")), note="sum(Amount)"):
    return {
        "version": 1,
        "app": APP,
        "dimensions": {},
        "measures": {},
        "sheets": {
            "budget": {
                "id": SHEET,
                "title": "Budget",
                "grid": [24, 23],
                "objects": {
                    "note": {
                        "id": NOTE,
                        "type": "text",
                        "markdown": note,
                        "position": [14, 10, 10, 6],
                    }
                },
                "unmanaged": [{"id": i, "type": t} for i, t in unmanaged],
            }
        },
    }


def _live_sheet_state(note_markdown="sum(Amount)"):
    def cell(name, kind, col, row, colspan, rowspan):
        return {
            "name": name,
            "type": kind,
            "col": col,
            "row": row,
            "colspan": colspan,
            "rowspan": rowspan,
            "bounds": {"x": 0, "y": 0, "width": 100, "height": 100},
        }

    def object_properties(object_id, kind):
        return {"qInfo": {"qId": object_id, "qType": kind}, "qMetaDef": {}}

    return {
        "objects": {
            SHEET: {
                "qInfo": {"qId": SHEET, "qType": "sheet"},
                "qMetaDef": {"title": "Budget", "description": ""},
                "columns": 24,
                "rows": 23,
                "cells": [
                    cell(FILTER, "filterpane", 0, 0, 12, 1),
                    cell(PIVOT, "pivot-table", 0, 16, 24, 7),
                    {
                        "name": NOTE,
                        "type": "text-image",
                        "col": 14,
                        "row": 10,
                        "colspan": 10,
                        "rowspan": 6,
                        "bounds": {
                            "x": 14 / 24 * 100,
                            "y": 10 / 23 * 100,
                            "width": 10 / 24 * 100,
                            "height": 6 / 23 * 100,
                        },
                    },
                ],
                "qChildListDef": {"qData": {"title": "/title"}},
            },
            NOTE: {
                **object_properties(NOTE, "text-image"),
                "showTitles": False,
                "title": "",
                "subtitle": "",
                "footnote": "",
                "visualization": "text-image",
                "markdown": note_markdown,
            },
            FILTER: {**object_properties(FILTER, "filterpane"), "visualization": "filterpane"},
            NESTED: {**object_properties(NESTED, "listbox"), "visualization": "listbox"},
            PIVOT: {**object_properties(PIVOT, "pivot-table"), "visualization": "pivot-table"},
        },
        "masters": {},
    }


def _snapshot_for(state, app=LIVE_APP):
    sheet_properties = state["objects"][SHEET]
    return {
        "appId": app,
        "sheets": [
            {
                "id": SHEET,
                "properties": sheet_properties,
                "visualizations": [
                    {
                        "id": FILTER,
                        "properties": {
                            **state["objects"][FILTER],
                            "qMetaDef": {},
                        },
                        "children": [
                            {
                                "id": NESTED,
                                "properties": {**state["objects"][NESTED], "qMetaDef": {}},
                                "children": [],
                            }
                        ],
                    },
                    {
                        "id": PIVOT,
                        "properties": {**state["objects"][PIVOT], "qMetaDef": {}},
                        "children": [],
                    },
                    {
                        "id": NOTE,
                        "properties": {**state["objects"][NOTE], "qMetaDef": {}},
                        "children": [],
                    },
                ],
            }
        ],
        "objects": [],
        "libraryObjects": [],
    }


def test_preserved_cells_keep_live_order():
    spec = parse_spec(_sheet_spec())
    compiled = compile_spec(spec)["sheets"][0]["properties"]
    live = _live_sheet_state()["objects"][SHEET]
    preserved = preserve_unmanaged_cells(compiled, live, {FILTER, PIVOT})
    assert [cell["name"] for cell in preserved["cells"]] == [FILTER, PIVOT, NOTE]


def _plan_with_unmanaged(unmanaged):
    from qlix.dsl.planner import _plan_entities, _snapshot_index, _target_index

    spec = parse_spec(_sheet_spec())
    snapshot = _snapshot_for(_live_sheet_state())
    actual, complete = _snapshot_index(snapshot, None, LIVE_APP)
    desired = _target_index(compile_spec(spec))
    observed = ownership_baseline(spec, LIVE_APP, matched_adoption_properties(spec))[
        "observedProperties"
    ]
    previous = {key: {**entity, "properties": observed[key]} for key, entity in desired.items()}
    from qlix.dsl.planner import _apply_unmanaged_cells, unmanaged_sheet_ids

    # Mirror the real entry point: declared-unmanaged cells are preserved in `desired`
    # before entities are planned.
    _apply_unmanaged_cells(desired, actual, unmanaged_sheet_ids(spec))
    entities = _plan_entities(desired, previous, actual, complete, unmanaged)
    return {item["kind"]: item for item in entities}


def test_declared_unmanaged_children_do_not_conflict():
    # Only the two cells are declared; the filter pane's nested listbox is implied.
    spec = parse_spec(_sheet_spec())
    plan = plan_frontend(
        spec,
        _snapshot_for(_live_sheet_state()),
        app_id=LIVE_APP,
        baseline=_adopted_baseline(spec),
    )
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "noop"
    assert sheet.get("unmanagedChildren") is None
    assert plan["status"] == "reviewable"


def test_nested_child_of_an_unmanaged_parent_is_implied():
    from qlix.dsl.planner import _snapshot_index, _unmanaged_closure

    actual, _ = _snapshot_index(_snapshot_for(_live_sheet_state()), None, LIVE_APP)
    # The nested listbox is not declared, only its parent filter pane is.
    assert NESTED not in {FILTER, PIVOT}
    assert NESTED in _unmanaged_closure(actual, {FILTER})


def test_undeclared_live_child_still_conflicts():
    # Adopt with both cells declared, then plan a spec that forgets PIVOT: the live
    # object is no longer accounted for and must conflict.
    adopted = _adopted_baseline(parse_spec(_sheet_spec()))
    spec = parse_spec(_sheet_spec(unmanaged=(("fltAa", "filterpane"),)))
    snapshot = _snapshot_for(_live_sheet_state())
    plan = plan_frontend(spec, snapshot, app_id=LIVE_APP, baseline=adopted)
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "conflict"
    assert sheet["unmanagedChildren"] == [PIVOT]


def _adopted_baseline(spec):
    """A baseline as adoption would write it, for the given spec."""
    return ownership_baseline(spec, LIVE_APP, matched_adoption_properties(spec))


def matched_adoption_properties(spec):
    """Live properties for the declared IDs, as adoption matched them."""
    live = _live_sheet_state()["objects"]
    declared = compile_spec(spec)
    ids = {sheet["id"] for sheet in declared["sheets"]} | {
        child["id"] for sheet in declared["sheets"] for child in sheet["children"]
    }
    return {key: live[key] for key in ids}


def test_adoption_records_preserved_cells_in_the_baseline():
    spec = parse_spec(_sheet_spec())
    baseline = ownership_baseline(spec, LIVE_APP, matched_adoption_properties(spec))
    assert [cell["name"] for cell in baseline["observedProperties"][SHEET]["cells"]] == [
        FILTER,
        PIVOT,
        NOTE,
    ]


def test_unmanaged_report_marks_a_missing_declaration():
    from qlix.app_adopt import _unmanaged_report

    spec = parse_spec(_sheet_spec(unmanaged=(("fltAa", "filterpane"), ("nope", None))))
    state = _adoption_state()
    report = {row["id"]: row["status"] for row in _unmanaged_report(spec, state)}
    assert report["fltAa"] == "present"
    assert report["nope"] == "missing"
    state["parents"][FILTER] = "another-sheet"
    report = {row["id"]: row["status"] for row in _unmanaged_report(spec, state)}
    assert report[FILTER] == "missing"


def test_unmanaged_ids_must_be_unique_and_disjoint():
    spec = _sheet_spec(unmanaged=(("fltAa", None), ("fltAa", None)))
    with pytest.raises(ValidationError, match="declared twice"):
        parse_spec(spec)
    spec = _sheet_spec(unmanaged=((NOTE, None),))
    with pytest.raises(ValidationError, match="both declared and unmanaged"):
        parse_spec(spec)


def test_inline_members_create_no_masters_and_no_library_id():
    spec = parse_spec(
        {
            "version": 1,
            "app": APP,
            "dimensions": {
                "kind": {
                    "expression": "=Wage_Type_$(n.Lang)",
                    "label": "Pay type",
                    "inline": True,
                    "field_dependencies": [],
                },
                "period": {"field": "YearMonth", "label": "Month"},
            },
            "measures": {
                "amount": {
                    "expression": "Sum(Amount)",
                    "label": "Amount",
                    "format": "decimal",
                    "inline": True,
                }
            },
            "sheets": {
                "main": {
                    "title": "Main",
                    "grid": [24, 12],
                    "objects": {
                        "p": {
                            "type": "pivot",
                            "row_dimensions": ["kind"],
                            "column_dimensions": ["period"],
                            "measure": "amount",
                            "position": [0, 0, 12, 6],
                        }
                    },
                }
            },
        }
    )
    compiled = compile_spec(spec)
    # Only the inline members are masterless; `period` is an ordinary owning spec.
    assert [item["qInfo"]["qId"] for item in compiled["masterDimensions"]] == [
        f"{APP}__dim__period"
    ]
    assert compiled["masterMeasures"] == []
    cube = compiled["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    inline_dimension, owning_dimension = cube["qDimensions"]
    assert "qLibraryId" not in inline_dimension
    assert owning_dimension["qLibraryId"] == f"{APP}__dim__period"
    assert "qLibraryId" not in cube["qMeasures"][0]
    assert cube["qMeasures"][0]["qDef"]["qDef"] == "Sum(Amount)"


def test_inline_and_library_id_are_mutually_exclusive():
    spec = _spec()
    spec["dimensions"]["region"]["inline"] = True
    with pytest.raises(ValidationError, match="not both"):
        parse_spec(spec)


def test_dimension_only_table_compiles():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "StaffId", "label": "StaffId"}},
        "measures": {},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "rows": {"type": "table", "dimension": "d", "position": [0, 0, 24, 12]}
                },
            }
        },
    }
    cube = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    assert len(cube["qDimensions"]) == 1
    assert cube["qMeasures"] == []
    assert cube["qInterColumnSortOrder"] == [0]


def test_pivot_matches_qlik_sort_order_and_page_size():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {
            "a": {"field": "A", "label": "A"},
            "b": {"field": "B", "label": "B"},
            "c": {"field": "C", "label": "C"},
        },
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "decimal"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "p": {
                        "type": "pivot",
                        "row_dimensions": ["a"],
                        "column_dimensions": ["b", "c"],
                        "measure": "m",
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    cube = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    assert cube["qInterColumnSortOrder"] == [0, 1, 2]
    assert cube["qInitialDataFetch"] == [{"qTop": 0, "qLeft": 0, "qHeight": 50, "qWidth": 50}]


def test_pivot_measure_sort_writes_an_expression_criterion():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {
            "a": {"field": "A", "label": "A"},
            "b": {"field": "B", "label": "B"},
        },
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "decimal"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "p": {
                        "type": "pivot",
                        "row_dimensions": ["a", "b"],
                        "measure": "m",
                        "pivot": {
                            "sort_by_first_measure": "desc",
                            "total_dimensions": ["a"],
                        },
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    cube = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    criterion = cube["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert criterion == {
        "qExpression": {"qv": "Sum(X)"},
        "qSortByExpression": -1,
        "qSortByLoadOrder": 1,
    }


def _pivot_spec(criterion):
    return {
        "version": 1,
        "app": APP,
        "dimensions": {
            "pay": {"expression": "=Wage_Type", "label": "Pay", "field_dependencies": []},
            "period": {"field": "YearMonth", "label": "Month"},
        },
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "decimal"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "p": {
                        "type": "pivot",
                        "row_dimensions": ["pay"],
                        "column_dimensions": ["period"],
                        "measure": "m",
                        "position": [0, 0, 24, 12],
                        "pivot_sort_criterion": criterion,
                    }
                },
            }
        },
    }


def test_declared_pivot_sort_criterion_is_emitted_verbatim():
    cube = compile_spec(
        parse_spec(_pivot_spec({"pay": {"expression": "Sum(Amount)", "direction": "desc"}}))
    )["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    assert cube["qDimensions"][0]["qDef"]["qSortCriterias"] == [
        {"qExpression": {"qv": "Sum(Amount)"}, "qSortByExpression": -1, "qSortByLoadOrder": 1}
    ]


def test_declared_pivot_sort_criterion_is_validated():
    with pytest.raises(ValidationError, match="not a dimension"):
        parse_spec(_pivot_spec({"absent": {"expression": "Sum(X)"}}))
    with pytest.raises(ValidationError, match="non-blank"):
        parse_spec(_pivot_spec({"pay": {"expression": "  "}}))
    spec = _pivot_spec({"pay": {"expression": "Sum(X)"}})
    spec["sheets"]["main"]["objects"]["p"] = {
        "type": "table",
        "dimension": "period",
        "measure": "m",
        "position": [0, 0, 24, 12],
        "pivot_sort_criterion": {"period": {"expression": "Sum(X)"}},
    }
    with pytest.raises(ValidationError, match="pivot_sort_criterion"):
        parse_spec(spec)


def test_a_reference_mirror_does_not_invent_a_description_or_tags():
    """A foreign master carries its author's description; the mirror must not claim one."""
    mirror = reference_mirrors(parse_spec(_spec()))["dimension"][DIM_ID]
    assert mirror["qMetaDef"] == {"title": "Region"}
    # Declaring them opts into the check.
    spec = _spec()
    spec["dimensions"]["region"]["description"] = "Author text"
    spec["dimensions"]["region"]["tags"] = ["geo"]
    declared = reference_mirrors(parse_spec(spec))["dimension"][DIM_ID]
    assert declared["qMetaDef"] == {
        "title": "Region",
        "description": "Author text",
        "tags": ["geo"],
    }


def test_plan_states_when_references_were_not_compared():
    spec = parse_spec(_with_pinned_sheet(_spec()))
    snapshot = {"appId": LIVE_APP, "sheets": [], "objects": [], "libraryObjects": []}
    plan = plan_frontend(spec, snapshot, app_id=LIVE_APP)
    assert any("Referenced library items were not compared" in item for item in plan["limitations"])


def test_inline_members_may_not_carry_master_only_fields():
    for field in ("description", "tags", "color"):
        spec = _spec()
        spec["dimensions"]["region"]["inline"] = True
        spec["dimensions"]["region"].pop("library_id")
        spec["dimensions"]["region"][field] = {
            "color": "#123456",
            "description": "text",
            "tags": ["geo"],
        }[field]
        with pytest.raises(ValidationError, match="inline dimension has no master"):
            parse_spec(spec)


def test_declared_pivot_criterion_cannot_be_mixed_with_a_measure_sort():
    spec = _pivot_spec({"pay": {"expression": "Sum(X)"}})
    spec["sheets"]["main"]["objects"]["p"]["pivot"] = {"sort_by_first_measure": "desc"}
    with pytest.raises(ValidationError, match="cannot be combined"):
        parse_spec(spec)


def test_show_details_and_auto_sort_are_emitted_only_when_declared():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D"}},
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "plain": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "position": [0, 0, 12, 6],
                    },
                    "tuned": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "position": [12, 0, 12, 6],
                        "show_details": False,
                        "dimension_auto_sort": {"d": False},
                    },
                },
            }
        },
    }
    children = {
        child["properties"]["title"] or child["id"]: child["properties"]
        for child in compile_spec(parse_spec(spec))["sheets"][0]["children"]
    }
    plain, tuned = children.values()
    assert plain["showDetails"] is True
    assert "showDetailsExpression" not in plain
    assert plain["qHyperCubeDef"]["qDimensions"][0]["qDef"]["autoSort"] is True
    assert tuned["showDetails"] is False
    assert tuned["qHyperCubeDef"]["qDimensions"][0]["qDef"]["autoSort"] is False


@pytest.mark.parametrize("object_type", ["container", "layout_container"])
def test_renderer_version_is_rejected_when_container_compiler_does_not_use_it(object_type):
    object_spec = {"type": object_type, "dimensions": [], "renderer_version": "1.2.3"}
    if object_type == "container":
        object_spec["tabs"] = [{"object": "note", "label": "Note"}]
    else:
        object_spec["layout_items"] = [
            {"object": "note", "label": "Note", "bounds": [0, 0, 100, 100]}
        ]
    with pytest.raises(ValidationError, match="supported only"):
        parse_spec(
            _spec(
                table=object_spec,
                objects={"note": {"type": "text", "markdown": "Note", "position": [6, 0, 6, 4]}},
            )
        )


def test_line_separate_stacking_is_independent_of_area_mode():
    spec = _spec(
        table={
            "type": "line",
            "dimensions": ["region"],
            "measure": "total",
            "line_separate_stacking": True,
        }
    )
    child = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert child["separateStacking"] is True

    with pytest.raises(ValidationError, match="requires line_style 'area'"):
        parse_spec(
            _spec(
                table={
                    "type": "line",
                    "dimensions": ["region"],
                    "measure": "total",
                    "line_stacked_area": True,
                }
            )
        )


def test_pie_auto_mode_is_emitted_and_restricted_to_pies():
    spec = _spec(
        table={
            "type": "pie",
            "dimensions": ["region"],
            "measure": "total",
            "pie_auto": True,
        }
    )
    child = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert child["dataPoint"]["auto"] is True

    with pytest.raises(ValidationError, match="supported only on pie"):
        parse_spec(
            _spec(
                table={
                    "type": "line",
                    "dimensions": ["region"],
                    "measure": "total",
                    "pie_auto": True,
                }
            )
        )


@pytest.mark.parametrize("object_type", ["line", "pie"])
def test_renderer_version_is_allowed_for_axis_compilers(object_type):
    object_spec = {
        "type": object_type,
        "dimensions": ["region"],
        "measure": "total",
        "renderer_version": "1.39.8",
    }
    explicit = compile_spec(parse_spec(_spec(table=object_spec)))["sheets"][0]["children"][0][
        "properties"
    ]
    assert explicit["version"] == "1.39.8"
    object_spec.pop("renderer_version")
    implicit = compile_spec(parse_spec(_spec(table=object_spec)))["sheets"][0]["children"][0][
        "properties"
    ]
    assert "version" not in implicit


def test_scaffold_matching_requires_exact_properties_inside_atomic_lists():
    expected = {"safe_dictionary": {"owned": 1}, "qDimensions": [{"qDef": {"field": "Date"}}]}
    actual = {
        "safe_dictionary": {"owned": 1, "engine_default": True},
        "qDimensions": [{"qDef": {"field": "Date", "customLabel": "Date year"}}],
    }
    assert matches_declared_preserving_atomic_lists(expected, actual) is False
    assert (
        matches_declared_preserving_atomic_lists({"safe_dictionary": {"owned": 1}}, actual) is True
    )


def test_counted_dimension_omission_is_not_a_general_dictionary_default():
    wanted = {"qOtherMode": "OTHER_COUNTED", "qSuppressOther": False}
    seen = {"qOtherMode": "OTHER_COUNTED"}
    assert not matches_declared({"unrelated": wanted}, {"unrelated": seen})
    expected = [{"qOtherTotalSpec": wanted}]
    actual = [{"qOtherTotalSpec": seen}]
    assert matches_declared_preserving_atomic_lists(expected, actual)
    actual[0]["qOtherTotalSpec"]["undeclared"] = "keep out of ownership"
    assert not matches_declared_preserving_atomic_lists(expected, actual)


@pytest.mark.parametrize("object_type", ["filter", "bar"])
def test_renderer_version_requires_trimmed_values_for_all_types(object_type):
    object_spec = {"type": object_type, "renderer_version": " 0.19.2 "}
    if object_type == "bar":
        object_spec.update(dimensions=["region"], measure="total")
    spec = _spec(table=object_spec)
    with pytest.raises(ValidationError, match="Renderer versions must be trimmed"):
        parse_spec(spec)


def test_table_sort_keys_support_wide_live_tables():
    dimensions = {f"d{index}": {"field": f"F{index}", "label": f"D{index}"} for index in range(21)}
    sort_keys = [{"column": f"d{index}", "direction": "asc"} for index in range(1, 21)]
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": dimensions,
        "measures": {},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "wide": {
                        "type": "table",
                        "dimensions": list(dimensions),
                        "sort_keys": sort_keys,
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    table = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert table["qHyperCubeDef"]["qInterColumnSortOrder"] == [*range(1, 21), 0]


def test_descending_default_sort_keeps_the_text_tiebreaker():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D", "sort_direction": "desc"}},
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    criterion = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"][
        "qHyperCubeDef"
    ]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert criterion["qSortByNumeric"] == -1
    assert criterion["qSortByAscii"] == -1


def test_table_level_descending_sort_adds_the_default_text_tiebreaker():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D"}},
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "sort_keys": [{"column": "d", "direction": "desc"}],
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    criterion = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"][
        "qHyperCubeDef"
    ]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert criterion["qSortByNumeric"] == -1
    assert criterion["qSortByAscii"] == -1


def test_table_sort_key_replaces_descending_dimension_default_for_all_criteria():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {
            "d": {"field": "F", "label": "D", "sort": "expression", "sort_direction": "desc"}
        },
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "sort_keys": [{"column": "d", "direction": "asc"}],
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    criterion = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"][
        "qHyperCubeDef"
    ]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert criterion["qSortByNumeric"] == 1
    assert criterion["qSortByAscii"] == 1


@pytest.mark.parametrize("direction, expected", [("asc", 1), ("desc", -1)])
def test_table_level_sort_overrides_load_order_direction(direction, expected):
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D", "sort": "load_order"}},
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "sort_keys": [{"column": "d", "direction": direction}],
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    criterion = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"][
        "qHyperCubeDef"
    ]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    assert criterion["qSortByLoadOrder"] == expected


@pytest.mark.parametrize("mode", ["expression", "numeric", "ascii", "frequency", "load_order"])
@pytest.mark.parametrize("direction, expected", [("asc", 1), ("desc", -1)])
def test_table_sort_key_can_override_dimension_sort_mode(mode, direction, expected):
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D", "sort": "expression"}},
        "measures": {},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "sort_keys": [{"column": "d", "direction": direction, "mode": mode}],
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    criterion = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"][
        "qHyperCubeDef"
    ]["qDimensions"][0]["qDef"]["qSortCriterias"][0]
    if mode == "load_order":
        expected_criterion = {"qSortByLoadOrder": expected, "qExpression": {}}
    elif mode == "expression":
        expected_criterion = {
            "qSortByNumeric": expected,
            "qSortByLoadOrder": 1,
            "qExpression": {},
        }
        if direction == "desc":
            expected_criterion["qSortByAscii"] = -1
    else:
        key = {
            "numeric": "qSortByNumeric",
            "ascii": "qSortByAscii",
            "frequency": "qSortByFrequency",
        }[mode]
        expected_criterion = {key: expected, "qSortByLoadOrder": 1, "qExpression": {}}
    assert criterion == expected_criterion


def test_table_sort_mode_is_rejected_for_measure_columns():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "F", "label": "D"}},
        "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "t": {
                        "type": "table",
                        "dimension": "d",
                        "measure": "m",
                        "sort_keys": [{"column": "m", "mode": "load_order"}],
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }
    with pytest.raises(ValidationError, match="only on a dimension"):
        parse_spec(spec)


def test_filter_pane_matches_a_qlik_built_object():
    """A Qlik-built filter carries its own renderer version, child ID and empty data."""
    spec = parse_spec(
        {
            "version": 1,
            "app": APP,
            "dimensions": {"staffid": {"field": "StaffId", "label": "StaffId", "inline": True}},
            "measures": {},
            "sheets": {
                "main": {
                    "id": SHEET,
                    "title": "Main",
                    "grid": [24, 23],
                    "objects": {
                        "stafffilter": {
                            "id": FILTER,
                            "type": "filter",
                            "dimensions": ["staffid"],
                            "renderer_version": "0.19.2",
                            "listbox_ids": {"staffid": NESTED},
                            "position": [0, 0, 12, 1],
                        }
                    },
                }
            },
        }
    )
    compiled = compile_spec(spec)["sheets"][0]["children"][0]
    assert compiled["properties"]["version"] == "0.19.2"
    assert compiled["properties"]["qChildListDef"] == {"qData": {}}
    child = compiled["children"][0]
    assert child["id"] == NESTED
    assert child["properties"]["qListObjectDef"]["qInitialDataFetch"] == []


def test_filter_child_ids_are_validated():
    spec = _spec()
    spec["sheets"]["main"]["objects"] = {
        "f": {
            "type": "filter",
            "dimensions": ["region"],
            "listbox_ids": {"absent": NESTED},
            "position": [0, 0, 12, 4],
        }
    }
    with pytest.raises(ValidationError, match="listbox_ids key"):
        parse_spec(spec)


def test_float_round_trip_noise_is_not_a_difference():
    from qlix.dsl.planner import numbers_equivalent

    assert numbers_equivalent(1 / 23 * 100, 100 / 23)
    assert not numbers_equivalent(1.0, 1.001)
    assert numbers_equivalent(3, 3)
    assert not numbers_equivalent(3, 4)


def test_table_matches_a_qlik_built_table_with_empty_labels():
    """A Qlik table keeps an empty dimension label, no filter key and a locale total."""
    spec = parse_spec(
        {
            "version": 1,
            "app": APP,
            "dimensions": {
                "num": {"field": "Wage_Type_NUM", "label": "", "inline": True},
            },
            "measures": {},
            "sheets": {
                "main": {
                    "title": "Main",
                    "grid": [24, 23],
                    "objects": {
                        "t": {
                            "type": "table",
                            "dimension": "num",
                            "show_titles": True,
                            "position": [0, 0, 14, 6],
                        }
                    },
                }
            },
        }
    )
    compiled = compile_spec(spec)["sheets"][0]["children"][0]["properties"]
    assert "filter" not in compiled
    assert compiled["totals"] == {"show": True, "position": "noTotals"}
    assert compiled["qHyperCubeDef"]["qInitialDataFetch"] == []
    assert compiled["qHyperCubeDef"]["qDimensions"][0]["qDef"]["qFieldLabels"] == [""]
    assert compiled["showTitles"] is True


def test_an_owning_dimension_still_requires_a_label():
    spec = _spec()
    spec["dimensions"]["region"]["label"] = ""
    spec["dimensions"]["region"].pop("library_id")
    with pytest.raises(ValidationError, match="needs a label"):
        parse_spec(spec)


def _budget_pivot_spec(criterion, *, label="", number_format=None):
    measure = {
        "expression": "sum(Amount)",
        "label": label,
        "inline": True,
        "format": "decimal",
    }
    if number_format is not None:
        measure["number_format"] = number_format
    return {
        "version": 1,
        "app": APP,
        "dimensions": {
            "budget_num": {
                "expression": "=Wage_Type_NUM",
                "label": "",
                "inline": True,
                "field_dependencies": [],
            },
            "year": {"library_id": "mstrAaa", "label": "Year", "field": "Year"},
        },
        "measures": {"amount": measure},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 23],
                "objects": {
                    "p": {
                        "type": "pivot",
                        "row_dimensions": ["budget_num"],
                        "column_dimensions": ["year"],
                        "measure": "amount",
                        "pivot_sort_criterion": criterion,
                        "position": [0, 0, 24, 12],
                    }
                },
            }
        },
    }


def test_pivot_sort_criterion_modes_match_qlik_shapes():
    cube = compile_spec(
        parse_spec(
            _budget_pivot_spec(
                {
                    "budget_num": {"mode": "load_order", "direction": "asc"},
                    "year": {"mode": "auto", "direction": "asc"},
                }
            )
        )
    )["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    assert cube["qDimensions"][0]["qDef"]["qSortCriterias"] == [
        {"qExpression": {}, "qSortByLoadOrder": 1}
    ]
    # Qlik's own dimension copies numeric and ascii together, which no DSL sort mode
    # expresses on its own.
    assert cube["qDimensions"][1]["qDef"]["qSortCriterias"] == [
        {"qExpression": {}, "qSortByNumeric": 1, "qSortByAscii": 1, "qSortByLoadOrder": 1}
    ]


@pytest.mark.parametrize("direction, expected", [("asc", 1), ("desc", -1)])
def test_pivot_load_order_criterion_preserves_direction(direction, expected):
    cube = compile_spec(
        parse_spec(
            _budget_pivot_spec({"budget_num": {"mode": "load_order", "direction": direction}})
        )
    )["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    assert cube["qDimensions"][0]["qDef"]["qSortCriterias"] == [
        {"qExpression": {}, "qSortByLoadOrder": expected}
    ]


def test_a_criterion_declares_exactly_one_form():
    with pytest.raises(ValidationError, match="exactly one of"):
        parse_spec(_budget_pivot_spec({"budget_num": {}, "year": {"mode": "auto"}}))
    with pytest.raises(ValidationError, match="exactly one of"):
        parse_spec(
            _budget_pivot_spec(
                {"budget_num": {"mode": "auto", "expression": "Sum(X)"}, "year": {"mode": "auto"}}
            )
        )


def test_inline_measures_may_be_unlabelled_and_carry_a_verbatim_format():
    cube = compile_spec(
        parse_spec(
            _budget_pivot_spec(
                {"budget_num": {"mode": "load_order"}},
                number_format={"qType": "F", "qnDec": 2, "qFmt": "#.##0,00", "qThou": "."},
            )
        )
    )["sheets"][0]["children"][0]["properties"]["qHyperCubeDef"]
    measure = cube["qMeasures"][0]["qDef"]
    assert "qLabel" not in measure
    assert measure["qNumFormat"] == {"qType": "F", "qnDec": 2, "qFmt": "#.##0,00", "qThou": "."}


def test_an_owning_measure_still_requires_a_label():
    spec = _spec()
    spec["measures"]["total"]["label"] = ""
    spec["measures"]["total"].pop("library_id")
    with pytest.raises(ValidationError, match="needs a label"):
        parse_spec(spec)


def test_filter_version_is_absent_unless_declared():
    spec = {
        "version": 1,
        "app": APP,
        "dimensions": {"d": {"field": "StaffId", "label": "StaffId", "inline": True}},
        "measures": {},
        "sheets": {
            "main": {
                "title": "Main",
                "grid": [24, 12],
                "objects": {
                    "f": {"type": "filter", "dimensions": ["d"], "position": [0, 0, 12, 4]}
                },
            }
        },
    }
    plain = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert "version" not in plain
    spec["sheets"]["main"]["objects"]["f"]["renderer_version"] = "0.19.2"
    declared = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert declared["version"] == "0.19.2"


def test_table_omits_the_empty_script_and_default_others_label():
    cube = compile_spec(
        parse_spec(
            {
                "version": 1,
                "app": APP,
                "dimensions": {"d": {"field": "F", "label": "F"}},
                "measures": {"m": {"expression": "Sum(X)", "label": "M", "format": "integer"}},
                "sheets": {
                    "main": {
                        "title": "Main",
                        "grid": [24, 12],
                        "objects": {
                            "t": {
                                "type": "table",
                                "dimension": "d",
                                "measure": "m",
                                "position": [0, 0, 24, 12],
                            }
                        },
                    }
                },
            }
        )
    )["sheets"][0]["children"][0]["properties"]
    assert "script" not in cube
    assert "othersLabel" not in cube["qHyperCubeDef"]["qDimensions"][0]["qDef"]


def _adoption_state():
    state = _live_sheet_state()
    state["parents"] = {FILTER: SHEET, PIVOT: SHEET, NOTE: SHEET, NESTED: FILTER}
    state["children"] = {SHEET: [FILTER, PIVOT, NOTE], FILTER: [NESTED]}
    state["modelFields"] = []
    return state


def test_adoption_broker_reply_must_account_for_each_unmanaged_id():
    import copy

    from qlix.app_adopt import _adoption_report, validate_broker_adoption

    spec = parse_spec(_sheet_spec())
    endpoint = "https://example.invalid/proxy"
    state = _adoption_state()
    report = _adoption_report(spec, state, LIVE_APP)
    reply = {"endpoint": endpoint, "adoption": report}
    assert validate_broker_adoption(reply, LIVE_APP, endpoint, spec) == report
    for mutation in ("omit", "substitute", "wrong_sheet", "duplicate"):
        bad = copy.deepcopy(reply)
        rows = bad["adoption"]["unmanaged"]
        if mutation == "omit":
            rows.pop()
        elif mutation == "substitute":
            rows[0]["id"] = "other"
        elif mutation == "wrong_sheet":
            rows[0]["sheetId"] = "other"
        else:
            rows[1] = copy.deepcopy(rows[0])
        with pytest.raises(ValueError, match="nothing adopted"):
            validate_broker_adoption(bad, LIVE_APP, endpoint, spec)


def test_adoption_uses_engine_bounds_for_fully_managed_responsive_sheet():
    from qlix.app_adopt import compare

    spec = parse_spec(_sheet_spec(unmanaged=()))
    state = _adoption_state()
    sheet = state["objects"][SHEET]
    sheet["cells"] = [cell for cell in sheet["cells"] if cell["name"] == NOTE]
    sheet["layoutOptions"] = {"sheetMode": "RESPONSIVE"}
    sheet["cells"][0]["bounds"]["height"] = 42.0
    rows, _ = compare(spec, state, LIVE_APP)
    assert {row["id"]: row["status"] for row in rows}[SHEET] == "matches"


def test_sheet_cannot_declare_itself_unmanaged():
    with pytest.raises(ValidationError, match="cannot declare itself"):
        parse_spec(_sheet_spec(unmanaged=((SHEET, None),)))


def test_reference_measure_mirror_uses_declared_verbatim_format():
    source = _spec()
    source["measures"]["total"]["number_format"] = {
        "qType": "F",
        "qnDec": 2,
        "qFmt": "#.##0,00",
        "qThou": ".",
    }
    spec = parse_spec(_with_pinned_sheet(source))
    mirror = reference_mirrors(spec)["measure"][MEAS_ID]
    assert mirror["qMeasure"]["qNumFormat"] == spec.measures["total"].number_format.emit()


@pytest.mark.parametrize("override", [{}, {"qType": None, "qnDec": None}])
def test_empty_number_format_override_is_rejected(override):
    source = _spec()
    source["measures"]["total"]["number_format"] = override
    with pytest.raises(ValidationError, match="Number format must declare at least one setting"):
        parse_spec(_with_pinned_sheet(source))


def test_partial_number_format_preserves_zero_value():
    source = _spec()
    source["measures"]["total"]["number_format"] = {"qnDec": 0}
    spec = parse_spec(_with_pinned_sheet(source))
    assert reference_mirrors(spec)["measure"][MEAS_ID]["qMeasure"]["qNumFormat"] == {"qnDec": 0}


def test_top_n_others_label_is_omitted_unless_declared():
    source = _spec()
    source["sheets"]["main"]["objects"] = {
        "t": {
            "type": "table",
            "dimension": "region",
            "measure": "total",
            "position": [0, 0, 6, 4],
            "top_n": 5,
            "sort_by": "total",
            "show_others": True,
        }
    }

    def dimension():
        return compile_spec(parse_spec(source))["sheets"][0]["children"][0]["properties"][
            "qHyperCubeDef"
        ]["qDimensions"][0]

    assert "qOtherLabel" not in dimension()
    source["sheets"]["main"]["objects"]["t"]["others_label"] = "Other"
    assert dimension()["qOtherLabel"] == {"qv": "Other"}

    table = source["sheets"]["main"]["objects"]["t"]
    del table["others_label"]
    expression = "If('$(v.Lang)'='NL','Overige','Autres')"
    for value in (expression, f"={expression}"):
        table["others_label_expression"] = value
        assert dimension()["qOtherLabel"] == {"qv": f"={expression}"}
        assert dimension()["qDef"]["othersLabel"] == {
            "qStringExpression": {"qExpr": f"={expression}"}
        }

    table["type"] = "straight_table"
    assert dimension()["qOtherLabel"] == {"qv": f"={expression}"}
    assert "othersLabel" not in dimension()["qDef"]


def test_engine_bounds_are_not_copied_after_cell_moves():
    from qlix.dsl.planner import adopt_engine_bounds

    live = [
        {"name": "obj", "col": 0, "row": 0, "colspan": 6, "rowspan": 2, "bounds": {"x": 0, "y": 1}}
    ]
    declared = [
        {
            "name": "obj",
            "col": 0,
            "row": 10,
            "colspan": 6,
            "rowspan": 2,
            "bounds": {"x": 0, "y": 40},
        }
    ]
    adopt_engine_bounds(declared, live, {"height": 600})
    assert declared[0]["bounds"]["y"] == 40


def test_hidden_unmanaged_child_does_not_disable_engine_bounds():
    declared = {
        "cells": [
            {"name": "obj", "col": 0, "row": 0, "colspan": 6, "rowspan": 2, "bounds": {"y": 5}}
        ]
    }
    live = {
        "height": 600,
        "cells": [
            {"name": "obj", "col": 0, "row": 0, "colspan": 6, "rowspan": 2, "bounds": {"y": 7}}
        ],
    }
    result = preserve_unmanaged_cells(declared, live, {"hidden1"})
    assert result["cells"][0]["bounds"] == {"y": 7}
    assert declared["cells"][0]["bounds"] == {"y": 5}


def test_undeclared_layout_marker_changes_do_not_claim_ownership():
    import copy

    spec = parse_spec(_sheet_spec())
    state = _live_sheet_state()
    state["objects"][SHEET]["height"] = 600
    observed = {
        key: copy.deepcopy(state["objects"][key]) for key in matched_adoption_properties(spec)
    }
    baseline = ownership_baseline(spec, LIVE_APP, observed)
    changed = copy.deepcopy(state)
    changed["objects"][SHEET]["height"] = 700
    plan = plan_frontend(spec, _snapshot_for(changed), app_id=LIVE_APP, baseline=baseline)
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "noop"


def test_explicit_grid_resolution_remains_owned():
    import copy

    source = _sheet_spec()
    source["sheets"]["budget"]["grid_resolution"] = "large"
    spec = parse_spec(source)
    state = _live_sheet_state()
    state["objects"][SHEET]["gridResolution"] = "large"
    observed = {
        key: copy.deepcopy(state["objects"][key]) for key in matched_adoption_properties(spec)
    }
    baseline = ownership_baseline(spec, LIVE_APP, observed)
    state["objects"][SHEET]["gridResolution"] = "small"
    plan = plan_frontend(spec, _snapshot_for(state), app_id=LIVE_APP, baseline=baseline)
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "conflict"
    assert any("drift" in reason for reason in sheet["reasons"])


def test_undeclared_layout_options_remain_unowned_when_mobile_layout_is_declared():
    import copy

    source = _sheet_spec()
    source["sheets"]["budget"]["mobile_layout"] = "grid"
    spec = parse_spec(source)
    state = _live_sheet_state()
    state["objects"][SHEET]["layoutOptions"] = {"mobileLayout": "GRID", "sheetMode": "RESPONSIVE"}
    observed = {
        key: copy.deepcopy(state["objects"][key]) for key in matched_adoption_properties(spec)
    }
    baseline = ownership_baseline(spec, LIVE_APP, observed)
    state["objects"][SHEET]["layoutOptions"]["sheetMode"] = "FIXED"
    plan = plan_frontend(spec, _snapshot_for(state), app_id=LIVE_APP, baseline=baseline)
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "noop"


def test_0_5_2_kpi_baseline_remains_valid_after_upgrade():
    """The fixture was emitted by the v0.5.2 compiler (43b13c3), without an Engine or later edits."""
    import json
    from pathlib import Path

    from qlix.dsl.planner import _resolve_baseline, _target_index

    fixture = Path(__file__).parent / "fixtures" / "baseline-0.5.2-kpi.json"
    baseline = json.loads(fixture.read_text())
    spec = parse_spec(baseline["spec"])
    desired = _target_index(compile_spec(spec))
    previous = _resolve_baseline(baseline, baseline["appId"], spec, desired)
    assert set(previous) == set(baseline["observedProperties"])


def test_older_baseline_refusal_explains_possible_compiler_mismatch():
    import json
    from pathlib import Path

    from qlix.dsl.planner import PlanningError, _resolve_baseline, _target_index

    fixture = Path(__file__).parent / "fixtures" / "baseline-0.5.2-kpi.json"
    baseline = json.loads(fixture.read_text())
    baseline["observedProperties"]["bi_as_code_pilot__sheet__pilot__obj__total"]["title"] = "forged"
    spec = parse_spec(baseline["spec"])
    with pytest.raises(PlanningError, match="different compiler version") as error:
        _resolve_baseline(baseline, baseline["appId"], spec, _target_index(compile_spec(spec)))
    assert "Observed properties do not match declared target" in str(error.value)
    assert "verify it with the original qlix version" in str(error.value)


def test_frozen_0_5_2_compiler_files_match_release():
    import hashlib
    from pathlib import Path

    released = Path(__file__).parents[1] / "src/qlix/dsl/released/v0_5_2"
    expected = {
        "compiler.py": "b4c1a4a87411228a92df17163b75cbc58efdaa3b2d7827506cab22511e37ca97",
        "spec.py": "033a0a4cc06a06601c23c0b78d9969101bfd42e3cea51297a998db02df78bebf",
        "native_contract.py": "e376c8bb57818f335537560070b784eba7c6604c8948f8b547d9787a892f5161",
    }
    for name, digest in expected.items():
        assert hashlib.sha256((released / name).read_bytes()).hexdigest() == digest


def test_0_5_2_baseline_replay_refuses_widened_ownership():
    import json
    from pathlib import Path

    from qlix.dsl.planner import PlanningError, _resolve_baseline, _target_index

    baseline = json.loads((Path(__file__).parent / "fixtures/baseline-0.5.2-kpi.json").read_text())
    baseline["observedProperties"]["bi_as_code_pilot__sheet__pilot__obj__total"]["forged"] = True
    spec = parse_spec(baseline["spec"])
    with pytest.raises(PlanningError):
        _resolve_baseline(baseline, baseline["appId"], spec, _target_index(compile_spec(spec)))


def test_hidden_unmanaged_child_is_a_plan_conflict_until_apply_supports_it():
    previous_spec = parse_spec(_sheet_spec())
    baseline = _adopted_baseline(previous_spec)
    spec = parse_spec(
        _sheet_spec(unmanaged=((FILTER, "filterpane"), (PIVOT, "pivot-table"), ("hidden1", "text")))
    )
    snapshot = _snapshot_for(_live_sheet_state())
    snapshot["sheets"][0]["children"] = [
        {
            "id": "hidden1",
            "properties": {"qInfo": {"qId": "hidden1", "qType": "text"}},
            "children": [],
        }
    ]
    plan = plan_frontend(spec, snapshot, app_id=LIVE_APP, baseline=baseline)
    sheet = next(item for item in plan["entities"] if item["kind"] == "sheet")
    assert sheet["action"] == "conflict"
    assert sheet["hiddenChildren"] == ["hidden1"]


def test_0_5_2_reordered_spec_does_not_silently_change_owned_cells():
    import json
    from pathlib import Path

    from qlix.dsl.planner import PlanningError, _resolve_baseline, _target_index

    baseline = json.loads(
        (Path(__file__).parent / "fixtures/baseline-0.5.2-table.json").read_text()
    )
    # The released compiler preserved object declaration order in sheet cells.
    objects = baseline["spec"]["sheets"]["pilot"]["objects"]
    baseline["spec"]["sheets"]["pilot"]["objects"] = dict(reversed(list(objects.items())))
    spec = parse_spec(baseline["spec"])
    with pytest.raises(PlanningError):
        _resolve_baseline(baseline, baseline["appId"], spec, _target_index(compile_spec(spec)))


def test_0_5_2_reordered_desired_objects_refused_before_planning():
    import json
    from pathlib import Path

    from qlix.dsl.planner import PlanningError, _resolve_baseline, _target_index

    baseline = json.loads(
        (Path(__file__).parent / "fixtures/baseline-0.5.2-table.json").read_text()
    )
    data = json.loads(json.dumps(baseline["spec"]))
    objects = data["sheets"]["pilot"]["objects"]
    data["sheets"]["pilot"]["objects"] = dict(reversed(list(objects.items())))
    spec = parse_spec(data)
    with pytest.raises(PlanningError, match="sheet cell order"):
        _resolve_baseline(baseline, baseline["appId"], spec, _target_index(compile_spec(spec)))


def test_engine_layout_properties_are_never_claimed():
    """Pagination and column ordering follow the object's geometry, not the spec."""
    expected = {
        "qHyperCubeDef": {
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 8, "qWidth": 2}],
            "qInterColumnSortOrder": [0, 1],
            "qMeasures": [],
        }
    }
    actual = {
        "qHyperCubeDef": {
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qHeight": 20, "qWidth": 1}],
            "qInterColumnSortOrder": [],
            "qMeasures": [],
        }
    }
    assert matches_declared_preserving_atomic_lists(expected, actual)


def test_engine_added_dimension_defaults_are_not_claimed():
    expected = {
        "qHyperCubeDef": {
            "qDimensions": [
                {
                    "qLibraryId": "dim",
                    "qDef": {"qFieldDefs": ["Annee"], "qSortCriterias": [{"qSortByNumeric": 1}]},
                }
            ]
        }
    }
    actual = {
        "qHyperCubeDef": {
            "qDimensions": [
                {
                    "qLibraryId": "dim",
                    "qOtherLabel": {},
                    "qTotalLabel": "",
                    "qOtherTotalSpec": {},
                    "qDef": {
                        "qFieldDefs": ["Annee"],
                        "othersLabel": "Autres",
                        "qSortCriterias": [{"qSortByNumeric": 1, "qSortByAscii": 1}],
                    },
                }
            ]
        }
    }
    assert matches_declared_preserving_atomic_lists(expected, actual)


def test_engine_added_measure_defaults_are_not_claimed():
    expected = {
        "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "meas", "qDef": {"qDef": "Sum(Montant)"}}]}
    }
    actual = {
        "qHyperCubeDef": {
            "qMeasures": [
                {
                    "qLibraryId": "meas",
                    "qDef": {
                        "qDef": "Sum(Montant)",
                        "autoSort": True,
                        "numFormatFromTemplate": True,
                        "quarantine": {},
                    },
                }
            ]
        }
    }
    assert matches_declared_preserving_atomic_lists(expected, actual)


def test_mini_chart_suppression_defaults_are_not_claimed():
    expected = {
        "qMeasures": [
            {
                "qDef": {"qDef": "1"},
                "qMiniChartDef": {
                    "qMaxNumberPoints": -1,
                    "qOtherTotalSpec": {"qSuppressOther": True},
                    "qNullSuppression": True,
                },
            }
        ]
    }
    actual = {
        "qMeasures": [
            {
                "qDef": {"qDef": "1"},
                "qMiniChartDef": {"qMaxNumberPoints": -1, "qOtherTotalSpec": {}},
            }
        ]
    }
    assert matches_declared_preserving_atomic_lists(expected, actual)
    # The same name on a chart dimension is the author's setting, so it stays a claim.
    chart = {"qHyperCubeDef": {"qDimensions": [{"qNullSuppression": True}]}}
    pruned = {"qHyperCubeDef": {"qDimensions": [{}]}}
    assert not matches_declared_preserving_atomic_lists(chart, pruned)


def test_library_mirror_omissions_are_not_claimed_but_inline_ones_are():
    declared = {
        "qMeasures": [
            {
                "qLibraryId": "meas",
                "qDef": {"qDef": "Sum(Montant)", "qNumFormat": {"qType": "M"}},
            }
        ]
    }
    pruned = {"qMeasures": [{"qLibraryId": "meas", "qDef": {"qDef": "Sum(Montant)"}}]}
    assert matches_declared_preserving_atomic_lists(declared, pruned)
    inline = {"qMeasures": [{"qDef": {"qDef": "Sum(Montant)", "qNumFormat": {"qType": "M"}}}]}
    inline_pruned = {"qMeasures": [{"qDef": {"qDef": "Sum(Montant)"}}]}
    assert not matches_declared_preserving_atomic_lists(inline, inline_pruned)


def test_filter_child_presentation_defaults_are_not_claimed():
    declared = {
        "qListObjectDef": {"qLibraryId": "dim", "qOtherTotalSpec": {}},
        "showTitles": True,
        "showDetails": False,
        "subtitle": "",
        "footnote": "",
        "disableNavMenu": False,
    }
    pruned = {"qListObjectDef": {"qLibraryId": "dim"}}
    assert matches_declared_preserving_atomic_lists(declared, pruned)
    # An object that declares its own properties keeps them as a claim.
    assert not matches_declared_preserving_atomic_lists({"showTitles": True}, {})


def test_a_stored_engine_default_value_must_still_agree():
    declared = {"qDimensions": [{"qLibraryId": "dim", "qDef": {"othersLabel": "Autres"}}]}
    differing = {"qDimensions": [{"qLibraryId": "dim", "qDef": {"othersLabel": "Others"}}]}
    assert not matches_declared_preserving_atomic_lists(declared, differing)


def test_a_cube_member_default_is_not_a_general_dictionary_default():
    """`numFormatFromTemplate` is the Engine's on a cube measure and the author's in colour settings.

    A name-only rule made 77 object properties uncomparable on the evidencing app, because
    `color.formatting.numFormatFromTemplate` shares a name with the measure default the
    Engine adds inside `qHyperCubeDef`. The defaults belong to the cube container.
    """
    cube = {"qHyperCubeDef": {"qMeasures": [{"qDef": {"qDef": "1"}}]}}
    decorated = {
        "qHyperCubeDef": {"qMeasures": [{"qDef": {"qDef": "1", "numFormatFromTemplate": True}}]}
    }
    assert matches_declared_preserving_atomic_lists(cube, decorated)

    declared = {"color": {"formatting": {"numFormatFromTemplate": True}}}
    differing = {"color": {"formatting": {"numFormatFromTemplate": False}}}
    assert not matches_declared_preserving_atomic_lists(declared, differing)
