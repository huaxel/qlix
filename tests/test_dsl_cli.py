import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from qlix.cli import main

APP = "00000000-0000-0000-0000-000000000001"
SPEC = Path(__file__).resolve().parents[1] / "examples/synthetic-smoke.yaml"


def test_schema_and_deterministic_compile(capsys):
    assert main(["dsl", "schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    def filter_spec(options):
        return {
            "version": 1,
            "app": "lb",
            "dimensions": {"region": {"field": "Region", "label": "Region"}},
            "measures": {},
            "sheets": {
                "main": {
                    "title": "Main",
                    "grid": [24, 12],
                    "objects": {
                        "f": {
                            "type": "filter",
                            "dimensions": ["region"],
                            "listbox_options": {"region": options},
                            "position": [0, 0, 12, 4],
                        }
                    },
                }
            },
        }

    for options in (
        {"title": "Region"},
        {"title_expression": "=$(vTitle)"},
        {"label_expression": "=$(vLabel)"},
    ):
        validator.validate(filter_spec(options))
    assert list(validator.iter_errors(filter_spec({"label_expression": ""})))
    assert list(
        validator.iter_errors(filter_spec({"title": "Region", "title_expression": "=$(vTitle)"}))
    )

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


def test_compile_summary_and_private_payload_match_default_compile(tmp_path, capsys):
    args = ["dsl", "compile", str(SPEC)]
    assert main(args) == 0
    default = json.loads(capsys.readouterr().out)
    assert main([*args, "--summary"]) == 0
    summary = capsys.readouterr().out
    assert "App: " + default["app"] in summary
    assert "Sheet " in summary and "pos=[" in summary
    output = tmp_path / "payload.json"
    assert main([*args, "--summary", "-o", str(output), "--indent", "4"]) == 0
    assert capsys.readouterr().out == summary
    assert (
        output.read_text(encoding="utf-8")
        == json.dumps(default, indent=4, ensure_ascii=False) + "\n"
    )
    assert output.stat().st_mode & 0o777 == 0o600
    original = output.read_bytes()
    assert main([*args, "--output", str(output)]) == 1
    assert json.loads(capsys.readouterr().err)["error"]
    assert output.read_bytes() == original
    other = tmp_path / "default.json"
    assert main([*args, "-o", str(other)]) == 0
    assert capsys.readouterr().out == ""
    assert json.loads(other.read_bytes()) == default


def test_compile_summary_identifies_container_children(tmp_path, capsys):
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    objects = spec["sheets"]["pilot"]["objects"]
    objects["tabs"] = {
        "type": "container",
        "position": objects["constant"].pop("position"),
        "tabs": [{"object": "constant", "label": "Count"}],
    }
    source = tmp_path / "container.yaml"
    source.write_text(yaml.safe_dump(spec), encoding="utf-8")
    assert main(["dsl", "compile", str(source), "--summary"]) == 0
    lines = capsys.readouterr().out.splitlines()
    child = next(line for line in lines if line.split()[:2] == ["constant", "kpi"])
    assert "in=tabs" in child and "pos=" not in child


@pytest.mark.parametrize("alias", ["source", "hardlink", "symlink", "dangling"])
def test_compile_output_never_replaces_existing_paths(tmp_path, capsys, alias):
    source = tmp_path / "source.yaml"
    original = SPEC.read_bytes()
    source.write_bytes(original)
    output = tmp_path / "output.json"
    if alias == "source":
        output = source
    elif alias == "hardlink":
        output.hardlink_to(source)
    elif alias == "symlink":
        output.symlink_to(source)
    else:
        output.symlink_to(tmp_path / "absent.json")
    assert main(["dsl", "compile", str(source), "-o", str(output)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["error"]
    assert source.read_bytes() == original
    if alias in {"symlink", "dangling"}:
        assert output.is_symlink()
    if alias == "dangling":
        assert not (tmp_path / "absent.json").exists()


def test_compile_summary_rejects_invalid_input_without_writing(tmp_path, capsys):
    spec = tmp_path / "bad.yaml"
    spec.write_text("version: 1\nversion: 2\n", encoding="utf-8")
    output = tmp_path / "absent.json"
    assert main(["dsl", "compile", str(spec), "--summary", "-o", str(output)]) == 1
    assert capsys.readouterr().out == ""
    assert not output.exists()
    assert main(["dsl", "compile", str(SPEC), "--check", "-o", str(output)]) == 1
    assert not output.exists()
    with pytest.raises(SystemExit) as exc:
        main(["dsl", "compile", str(SPEC), "--check", "--summary"])
    assert exc.value.code == 2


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


def test_audits_include_container_show_conditions_and_mini_chart_dimension_field():
    from qlix.dsl.expression_audit import collect_expressions, collect_variables
    from qlix.dsl.field_audit import collect_fields
    from qlix.dsl.spec import parse_spec

    spec = parse_spec(
        {
            "version": 1,
            "app": "demo",
            "dimensions": {"d": {"field": "F1", "label": "D"}},
            "measures": {
                "m": {
                    "expression": "Sum(F1)",
                    "label": "M",
                    "format": "integer",
                    "field_dependencies": ["F1"],
                }
            },
            "sheets": {
                "s1": {
                    "title": "S1",
                    "grid": [24, 12],
                    "objects": {
                        "k1": {"type": "kpi", "measure": "m"},
                        "c1": {
                            "type": "container",
                            "position": [0, 0, 12, 6],
                            "tabs": [
                                {
                                    "object": "k1",
                                    "label": "T1",
                                    "show_condition": {
                                        "expression": "=$(vTabFlag) = 1",
                                        "field_dependencies": ["F_TAB"],
                                    },
                                }
                            ],
                        },
                        "k2": {"type": "kpi", "measure": "m"},
                        "lc1": {
                            "type": "layout_container",
                            "position": [12, 0, 12, 6],
                            "layout_items": [
                                {
                                    "object": "k2",
                                    "label": "L1",
                                    "bounds": [0, 0, 100, 100],
                                    "show_condition": {
                                        "expression": "=$(vItemFlag) = 1",
                                        "field_dependencies": ["F_ITEM"],
                                    },
                                }
                            ],
                        },
                        "t1": {
                            "type": "table",
                            "dimension": "d",
                            "measure": "m",
                            "position": [0, 6, 12, 6],
                            "columns": {
                                "m": {"mini_chart": {"type": "bars", "dimension_field": "F_MINI"}}
                            },
                        },
                        "g1": {
                            "type": "gauge",
                            "measure": "m",
                            "position": [12, 6, 12, 6],
                            "gauge_min_expression": "=$(vMin)",
                            "gauge_max_expression": "=$(vMax)",
                        },
                    },
                }
            },
        }
    )
    expressions = {use.location: use.expression for use in collect_expressions(spec)}
    assert expressions["sheets.s1.objects.c1.tabs[0].show_condition"] == "$(vTabFlag) = 1"
    assert expressions["sheets.s1.objects.lc1.layout_items[0].show_condition"] == "$(vItemFlag) = 1"
    assert expressions["sheets.s1.objects.g1.gauge_min_expression"] == "$(vMin)"
    assert expressions["sheets.s1.objects.g1.gauge_max_expression"] == "$(vMax)"
    variables = {use.name for use in collect_variables(spec)}
    assert {"vTabFlag", "vItemFlag", "vMin", "vMax"} <= variables
    fields = {use.location: use.name for use in collect_fields(spec)}
    assert fields["sheets.s1.objects.t1.columns.m.mini_chart.dimension_field"] == "F_MINI"


def test_plan_exits_two_on_conflicts_and_still_prints_the_plan(tmp_path, capsys):
    import asyncio

    from test_frontend_runtime import FakeDocument

    from qlix.dsl.runtime import capture_live, inspection_documents

    doc = FakeDocument()
    # An existing, unowned object that reuses the spec's sheet ID.
    doc.props["frontend_smoke__sheet__pilot"] = {
        "qInfo": {"qId": "frontend_smoke__sheet__pilot", "qType": "sheet"},
        "qMetaDef": {"title": "Created by hand"},
        "cells": [],
    }
    snapshot, _ = inspection_documents(asyncio.run(capture_live(doc)), APP)
    path = tmp_path / "app.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    args = ["dsl", "plan", str(SPEC), "--app", APP, "--snapshot", str(path)]
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "conflicts"
    empty, library = inspection_documents(asyncio.run(capture_live(FakeDocument())), APP)
    path.write_text(json.dumps(empty), encoding="utf-8")
    (tmp_path / "library.json").write_text(json.dumps(library), encoding="utf-8")
    assert main([*args, "--library", str(tmp_path / "library.json")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "reviewable"


def _listbox_spec(**object_overrides):
    obj = {
        "type": "listbox",
        "dimension": "region",
        "title": "Region",
        "position": [0, 0, 6, 6],
        **object_overrides,
    }
    return {
        "version": 1,
        "app": "lb",
        "dimensions": {
            "region": {"field": "Region", "label": "Region"},
            "unit": {"field": "Unit", "label": "Unit"},
        },
        "measures": {"total": {"expression": "Sum(Amount)", "label": "Total", "format": "integer"}},
        "sheets": {
            "main": {"title": "Main", "grid": [24, 12], "objects": {"lb": obj}},
        },
    }


def test_listbox_compiles_as_a_root_sheet_object():
    from qlix.dsl.compiler import compile_spec
    from qlix.dsl.spec import parse_spec

    compiled = compile_spec(parse_spec(_listbox_spec()))
    sheet = compiled["sheets"][0]
    assert sheet["properties"]["cells"][0]["type"] == "listbox"
    child = sheet["children"][0]
    assert child["properties"]["qInfo"]["qType"] == "listbox"
    assert child["properties"]["visualization"] == "listbox"
    definition = child["properties"]["qListObjectDef"]
    assert definition["qLibraryId"] == "lb__dim__region"
    assert definition["qDef"]["qFieldDefs"] == ["Region"]
    assert definition["qDef"]["qSortCriterias"][0]["qSortByState"] == 1
    # A listbox carries its own cell, unlike a filter pane's nested children.
    assert "children" not in child


def test_standalone_library_listbox_does_not_inherit_master_fields():
    from qlix.dsl.compiler import compile_spec
    from qlix.dsl.spec import parse_spec

    spec = _listbox_spec()
    spec["dimensions"]["region"]["library_id"] = "AwFdxy"
    compiled = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    qdef = compiled["qListObjectDef"]["qDef"]
    assert qdef["qFieldDefs"] == []
    assert qdef["qFieldLabels"] == []


def test_listbox_carries_search_and_listbox_options():
    from qlix.dsl.compiler import compile_spec
    from qlix.dsl.spec import parse_spec

    spec = _listbox_spec(
        search_enabled=True,
        listbox_options={"region": {"frequency": "count", "layout": "grid"}},
    )
    child = compile_spec(parse_spec(spec))["sheets"][0]["children"][0]["properties"]
    assert child["searchEnabled"] is True
    assert child["layoutOptions"] == {"dataLayout": "grid"}
    definition = child["qListObjectDef"]
    assert definition["frequencyEnabled"] is True
    assert definition["qFrequencyMode"] == "V"


@pytest.mark.parametrize("object_type", ["listbox", "filter"])
def test_listbox_options_require_at_least_one_setting(object_type):
    from qlix.dsl.spec import ValidationError, parse_spec

    spec = _listbox_spec(listbox_options={"region": {}})
    spec["sheets"]["main"]["objects"]["lb"]["type"] = object_type
    with pytest.raises(ValidationError, match="at least one setting"):
        parse_spec(spec)


@pytest.mark.parametrize(
    "options",
    [
        {"field_labels": ["Visible region"]},
        {"sort_criterion": {"mode": "numeric"}},
        {"show_details": True},
        {"show_details_expression": False},
    ],
)
def test_standalone_listbox_refuses_filter_child_only_overrides(options):
    from qlix.dsl.spec import ValidationError, parse_spec

    with pytest.raises(ValidationError, match="only on filter children"):
        parse_spec(_listbox_spec(listbox_options={"region": options}))


def test_filter_child_omit_field_labels_is_true_only():
    from qlix.dsl.spec import ValidationError, parse_spec

    spec = _listbox_spec(
        listbox_options={"region": {"omit_field_labels": False, "title": "Region"}}
    )
    spec["sheets"]["main"]["objects"]["lb"]["type"] = "filter"
    with pytest.raises(ValidationError):
        parse_spec(spec)


def test_listbox_field_labels_must_match_dimension_field_count():
    from qlix.dsl.spec import ValidationError, parse_spec

    spec = _listbox_spec(listbox_options={"region": {"field_labels": ["one", "two"]}})
    spec["sheets"]["main"]["objects"]["lb"]["type"] = "filter"
    with pytest.raises(ValidationError, match="must match its field count"):
        parse_spec(spec)


def test_listbox_rejects_extra_dimensions_and_measures():
    from qlix.dsl.spec import ArityError, parse_spec

    with pytest.raises(ArityError, match="exactly 1 dimension"):
        parse_spec(_listbox_spec(dimension=None, dimensions=["region", "unit"]))
    with pytest.raises(ArityError, match="does not accept measures"):
        parse_spec(_listbox_spec(measures=["total"]))


def test_search_settings_stay_off_non_listbox_objects():
    from qlix.dsl.spec import ValidationError, parse_spec

    spec = _listbox_spec()
    spec["sheets"]["main"]["objects"]["lb"] = {
        "type": "table",
        "dimension": "region",
        "measure": "total",
        "position": [0, 0, 6, 6],
        "search_enabled": True,
    }
    with pytest.raises(ValidationError, match="search_enabled"):
        parse_spec(spec)
