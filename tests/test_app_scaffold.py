"""Offline scaffold from a saved export: best effort, reported, never silent."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from qlix.cli import main
from qlix.dsl.compiler import compile_spec
from qlix.dsl.runtime import inspection_documents
from qlix.dsl.spec import parse_spec

APP = "11111111-2222-4333-8444-555555555555"


def _info(key: str, kind: str) -> dict[str, str]:
    return {"qId": key, "qType": kind}


def _dimension(field: str, label: str | None = None) -> dict[str, Any]:
    return {"qDef": {"qFieldDefs": [field], "qFieldLabels": [label or field], "qGrouping": "N"}}


def _measure(expression: str, label: str) -> dict[str, Any]:
    return {"qDef": {"qDef": expression, "qLabel": label, "qGrouping": "N"}}


def export_bundle() -> dict[str, Any]:
    """A small but realistic export: sheets, a chart, a KPI, masters, gaps."""
    return {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP, "endpoint": "wss://engine.example:4747"},
        "scope": {
            "visibility": "engine-visible-to-connected-identity",
            "publishedAndCommunityCoverage": "not_verified",
            "omitted": ["bookmarks", "dataRows", "loadScript"],
        },
        "snapshot": {
            "appId": APP,
            "sheets": [
                {
                    "id": "sheet-overview",
                    "title": "Sales overview",
                    "description": "Base sheet",
                    "properties": {
                        "qInfo": _info("sheet-overview", "sheet"),
                        "qMetaDef": {"title": "Sales overview", "description": "Base sheet"},
                        "columns": 24,
                        "rows": 16,
                        "cells": [
                            {
                                "name": "kpi-1",
                                "type": "kpi",
                                "col": 0,
                                "row": 0,
                                "colspan": 12,
                                "rowspan": 4,
                            },
                            {
                                "name": "bar-1",
                                "type": "barchart",
                                "col": 12,
                                "row": 0,
                                "colspan": 12,
                                "rowspan": 8,
                            },
                            {
                                "name": "line-1",
                                "type": "linechart",
                                "col": 0,
                                "row": 4,
                                "colspan": 12,
                                "rowspan": 8,
                            },
                            {
                                "name": "table-1",
                                "type": "table",
                                "col": 12,
                                "row": 8,
                                "colspan": 12,
                                "rowspan": 8,
                            },
                            {
                                "name": "container-1",
                                "type": "container",
                                "col": 0,
                                "row": 12,
                                "colspan": 12,
                                "rowspan": 4,
                            },
                            {
                                "name": "bar-2",
                                "type": "barchart",
                                "col": 12,
                                "row": 0,
                                "colspan": 12,
                                "rowspan": 4,
                            },
                        ],
                    },
                    "visualizations": [
                        {
                            "id": "kpi-1",
                            "type": "kpi",
                            "properties": {
                                "qInfo": _info("kpi-1", "kpi"),
                                "qMetaDef": {},
                                "title": "Total revenue",
                                "qHyperCubeDef": {
                                    "qDimensions": [],
                                    "qMeasures": [_measure("Sum(Revenue)", "Total revenue")],
                                },
                            },
                        },
                        {
                            "id": "bar-1",
                            "type": "barchart",
                            "properties": {
                                "qInfo": _info("bar-1", "barchart"),
                                "qMetaDef": {},
                                "title": "Revenue share by region",
                                "barGrouping": {"grouping": "percentStacked"},
                                "qHyperCubeDef": {
                                    "qDimensions": [{"qLibraryId": "dim-region-master"}],
                                    "qMeasures": [
                                        {"qLibraryId": "meas-revenue-master"},
                                        {"qLibraryId": "meas-margin-master"},
                                    ],
                                    "qMode": "S",
                                },
                            },
                        },
                        {
                            "id": "line-1",
                            "type": "linechart",
                            "properties": {
                                "qInfo": _info("line-1", "linechart"),
                                "qMetaDef": {},
                                "title": "Revenue trend",
                                "qHyperCubeDef": {
                                    "qDimensions": [_dimension("Month")],
                                    "qMeasures": [_measure("Sum(Revenue)", "Revenue")],
                                },
                            },
                        },
                        {
                            "id": "table-1",
                            "type": "table",
                            "properties": {
                                "qInfo": _info("table-1", "table"),
                                "qMetaDef": {},
                                "title": "Revenue detail",
                                "qHyperCubeDef": {
                                    "qDimensions": [_dimension("Region"), _dimension("Month")],
                                    "qMeasures": [{"qLibraryId": "meas-revenue-master"}],
                                },
                            },
                        },
                        {
                            "id": "container-1",
                            "type": "container",
                            "properties": {
                                "qInfo": _info("container-1", "container"),
                                "qMetaDef": {"title": "Tabs"},
                            },
                            "children": [
                                {
                                    "id": "child-1",
                                    "type": "kpi",
                                    "properties": {
                                        "qInfo": _info("child-1", "kpi"),
                                        "qMetaDef": {"title": "Nested KPI"},
                                    },
                                }
                            ],
                        },
                        {
                            "id": "bar-2",
                            "type": "barchart",
                            "properties": {
                                "qInfo": _info("bar-2", "barchart"),
                                "qMetaDef": {},
                                "title": "Revenue by short region code",
                                "qHyperCubeDef": {
                                    "qDimensions": [{"qLibraryId": "dim-calc-master"}],
                                    "qMeasures": [{"qLibraryId": "meas-revenue-master"}],
                                },
                            },
                        },
                    ],
                }
            ],
            "libraryObjects": [],
            "modelFields": ["Month", "Region", "Revenue"],
            "objects": [
                {
                    "id": "orphan-1",
                    "properties": {
                        "qInfo": _info("orphan-1", "text-image"),
                        "qMetaDef": {"title": "Orphan note"},
                    },
                }
            ],
        },
        "library": {
            "appId": APP,
            "masterLibraryComplete": True,
            "masters": {
                "dim-region-master": {
                    "type": "dimension",
                    "properties": {
                        "qInfo": _info("dim-region-master", "dimension"),
                        "qDim": {
                            "qFieldDefs": ["Region"],
                            "qFieldLabels": ["Region"],
                            "qGrouping": "N",
                        },
                        "qMetaDef": {"title": "Region", "description": "Sales region"},
                    },
                },
                "dim-calc-master": {
                    "type": "dimension",
                    "properties": {
                        "qInfo": _info("dim-calc-master", "dimension"),
                        "qDim": {
                            "qFieldDefs": ["=Left(Region,2)"],
                            "qFieldLabels": ["Short region"],
                            "qGrouping": "N",
                        },
                        "qMetaDef": {"title": "Short region"},
                    },
                },
                "meas-revenue-master": {
                    "type": "measure",
                    "properties": {
                        "qInfo": _info("meas-revenue-master", "measure"),
                        "qMeasure": {
                            "qDef": "Sum(Revenue)",
                            "qLabel": "Revenue",
                            "qNumFormat": {
                                "qType": "F",
                                "qnDec": 0,
                                "qUseThou": 0,
                                "qFmt": "# ##0",
                                "qDec": ",",
                                "qThou": " ",
                            },
                        },
                        "qMetaDef": {"title": "Revenue"},
                    },
                },
                "meas-margin-master": {
                    "type": "measure",
                    "properties": {
                        "qInfo": _info("meas-margin-master", "measure"),
                        "qMeasure": {
                            "qDef": "Sum(Revenue)/Sum(Cost)",
                            "qLabel": "Margin",
                            "qNumFormat": {"qType": "U", "qnDec": 10},
                        },
                        "qMetaDef": {"title": "Margin"},
                    },
                },
                "masterobject-1": {
                    "type": "masterobject",
                    "properties": {
                        "qInfo": _info("masterobject-1", "masterobject"),
                        "qMetaDef": {"title": "Saved bar template"},
                    },
                },
            },
        },
        "variables": [{"name": "vThreshold", "definition": "314159"}],
        "bookmarks": [{"id": "bm-1", "title": "Q3 only"}],
    }


def write_export(tmp_path: Path, bundle: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "frontend.json"
    path.write_text(json.dumps(bundle if bundle is not None else export_bundle()), encoding="utf-8")
    return path


def scaffold(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    source = write_export(tmp_path)
    output = tmp_path / "scaffold.yaml"
    code = main(["app", "scaffold", str(source), "--output", str(output)])
    captured = capsys.readouterr()
    report = json.loads(captured.out) if captured.out else {}
    text = output.read_text(encoding="utf-8") if output.exists() else ""
    return code, report, text


def test_report_lists_counts_and_every_unsupported_object(tmp_path, capsys):
    source = write_export(tmp_path)
    assert main(["app", "scaffold", str(source)]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["schemaVersion"] == 1
    assert report["appId"] == APP
    assert report["appTitle"] is None
    assert report["outputPath"] is None
    assert report["counts"] == {
        "sheets": 1,
        "objects": 4,
        "dimensions": 2,
        "measures": 3,
        "unsupported": 8,
    }
    unsupported = {entry["objectId"]: entry for entry in report["unsupported"]}
    assert set(unsupported) == {
        "dim-calc-master",
        "masterobject-1",
        "container-1",
        "child-1",
        "bar-2",
        "orphan-1",
        "vThreshold",
        "bm-1",
    }
    for entry in report["unsupported"]:
        assert set(entry) == {"objectId", "objectType", "title", "reason"}
        assert entry["reason"]
    assert unsupported["masterobject-1"]["objectType"] == "masterobject"
    assert unsupported["masterobject-1"]["title"] == "Saved bar template"
    assert unsupported["vThreshold"]["objectType"] == "variable"
    assert unsupported["bm-1"]["objectType"] == "bookmark"
    assert unsupported["child-1"]["objectType"] == "kpi"
    # A chart that references an unconverted master item is listed as the referrer.
    referrer = unsupported["bar-2"]
    assert referrer["objectType"] == "barchart"
    assert referrer["title"] == "Revenue by short region code"
    assert "dim-calc-master" in referrer["reason"]
    # The report never carries the YAML itself.
    assert "version: 1" not in captured.out


def test_unconverted_master_reference_names_the_referrer(tmp_path, capsys):
    code, report, text = scaffold(tmp_path, capsys)
    assert code == 0
    reason = {entry["objectId"]: entry["reason"] for entry in report["unsupported"]}
    assert "master dimension dim-calc-master" in reason["bar-2"]
    assert "Short region" not in "\n".join(
        line for line in text.splitlines() if not line.startswith("#")
    )  # No invented master reference either.


def test_output_is_private_and_compiles_offline(tmp_path, capsys):
    code, report, text = scaffold(tmp_path, capsys)
    assert code == 0
    output = tmp_path / "scaffold.yaml"
    assert report["outputPath"] == str(output)
    assert output.stat().st_mode & 0o777 == 0o600
    # Accepted by the real offline DSL path, so the scaffold is usable as tracked YAML.
    spec = parse_spec(output)
    compiled = compile_spec(spec)
    assert compiled["app"] == "app_" + report["appId"].replace("-", "")[:8]
    sheet = compiled["sheets"][0]
    assert sheet["properties"]["columns"] == 24 and sheet["properties"]["rows"] == 16
    assert sheet["id"] != export_bundle()["snapshot"]["sheets"][0]["id"]
    assert len(sheet["children"]) == 4
    bar = next(
        child for child in sheet["children"] if child["properties"]["qInfo"]["qType"] == "barchart"
    )
    assert bar["properties"]["barGrouping"] == {"grouping": "percentStacked"}
    assert bar["properties"]["qHyperCubeDef"]["qMode"] == "S"
    assert "TODO" in text
    assert 'unsupported barchart "Revenue by short region code" (id bar-2)' in text
    assert "selection state is never scaffolded" in text
    for entry in report["unsupported"]:
        assert f"(id {entry['objectId']})" in text


def test_layout_is_synthesized_and_reported_when_cells_lack_bounds(tmp_path, capsys):
    bundle = export_bundle()
    sheet = bundle["snapshot"]["sheets"][0]
    del sheet["properties"]["columns"], sheet["properties"]["rows"]
    for cell in sheet["properties"]["cells"]:
        for key in ("col", "row", "colspan", "rowspan"):
            cell.pop(key)
    source = write_export(tmp_path, bundle)
    output = tmp_path / "scaffold.yaml"
    assert main(["app", "scaffold", str(source), "--output", str(output)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["objects"] == 4
    text = output.read_text(encoding="utf-8")
    assert "positions were synthesized" in text
    compiled = compile_spec(parse_spec(output))
    cells = compiled["sheets"][0]["properties"]["cells"]
    assert len(cells) == 4
    assert all(cell["rowspan"] >= 1 for cell in cells)
    assert len({(cell["col"], cell["row"]) for cell in cells}) == 4


def test_existing_output_is_refused_without_writing(tmp_path, capsys):
    source = write_export(tmp_path)
    output = tmp_path / "scaffold.yaml"
    output.write_text("keep me\n", encoding="utf-8")
    assert main(["app", "scaffold", str(source), "--output", str(output)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "already exists" in json.loads(captured.err)["error"]
    assert output.read_text(encoding="utf-8") == "keep me\n"


def test_missing_malformed_or_foreign_input_exits_one(tmp_path, capsys):
    missing = tmp_path / "absent.json"
    assert main(["app", "scaffold", str(missing)]) == 1
    assert "missing" in json.loads(capsys.readouterr().err)["error"]

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert main(["app", "scaffold", str(broken)]) == 1
    assert "not valid JSON" in json.loads(capsys.readouterr().err)["error"]

    for mutate, message in (
        (lambda bundle: bundle.pop("kind"), "Unsupported export kind"),
        (lambda bundle: bundle.update(schemaVersion=2), "Unsupported export schemaVersion"),
        (lambda bundle: bundle.update(snapshot=None), "snapshot"),
    ):
        bundle = copy.deepcopy(export_bundle())
        mutate(bundle)
        path = tmp_path / "other.json"
        path.write_text(json.dumps(bundle), encoding="utf-8")
        assert main(["app", "scaffold", str(path)]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert message in json.loads(captured.err)["error"]


def test_usage_error_exits_one_not_two(capsys):
    # The `app` command translates argparse's usage exit into the locked 1.
    assert main(["app", "scaffold"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "EXPORT_JSON" in captured.err
    with pytest.raises(SystemExit) as exc:
        main(["app", "scaffold", "--help"])
    assert exc.value.code == 0


@pytest.mark.parametrize("section", ["snapshot", "library"])
def test_refuses_mismatched_app_identity(tmp_path, capsys, section):
    bundle = export_bundle()
    bundle[section]["appId"] = "00000000-0000-0000-0000-000000000001"
    artifact = write_export(tmp_path, bundle)
    output = tmp_path / "scaffold.yaml"
    assert main(["app", "scaffold", str(artifact), "--output", str(output)]) == 1
    assert "UUIDs disagree" in capsys.readouterr().err
    assert not output.exists()


def test_scaffold_reports_hidden_descendants_from_exporter(tmp_path, capsys):
    snapshot, library = inspection_documents(
        {
            "objects": {
                "sheet": {"qInfo": _info("sheet", "sheet"), "cells": []},
                "hidden": {"qInfo": _info("hidden", "container")},
                "hidden-child": {"qInfo": _info("hidden-child", "kpi")},
            },
            "masters": {},
            "children": {"sheet": ["hidden"], "hidden": ["hidden-child"]},
            "parents": {"hidden": "sheet", "hidden-child": "hidden"},
            "modelFields": [],
        },
        APP,
    )
    bundle = export_bundle()
    del bundle["bookmarks"], bundle["variables"]
    source = write_export(tmp_path, {**bundle, "snapshot": snapshot, "library": library})
    destination = tmp_path / "scaffold.yaml"
    assert main(["app", "scaffold", str(source), "--output", str(destination)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["objects"] == 0
    assert {item["objectId"] for item in report["unsupported"]} == {"hidden", "hidden-child"}
    text = destination.read_text(encoding="utf-8")
    assert "(id hidden): sheet descendant outside the declared cells" in text
    assert "(id hidden-child): sheet descendant outside the declared cells" in text


def test_omitted_chart_does_not_leave_generated_master_items(tmp_path, capsys):
    bundle = export_bundle()
    snapshot, library = inspection_documents(
        {
            "objects": {
                "sheet": {
                    "qInfo": _info("sheet", "sheet"),
                    "cells": [{"name": "unconvertible", "type": "barchart"}],
                },
                "unconvertible": {
                    "qInfo": _info("unconvertible", "barchart"),
                    "qHyperCubeDef": {
                        "qDimensions": [_dimension("City"), _dimension("Category")],
                        "qMeasures": [_measure("Sum(Amount)", "Unique inline total")],
                    },
                },
            },
            "masters": {},
            "children": {"sheet": ["unconvertible"]},
            "parents": {"unconvertible": "sheet"},
            "modelFields": ["City", "Category", "Amount"],
        },
        APP,
    )
    del bundle["bookmarks"], bundle["variables"]
    source = write_export(tmp_path, {**bundle, "snapshot": snapshot, "library": library})
    destination = tmp_path / "scaffold.yaml"
    assert main(["app", "scaffold", str(source), "--output", str(destination)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {
        "sheets": 1,
        "objects": 0,
        "dimensions": 0,
        "measures": 0,
        "unsupported": 1,
    }
    assert report["unsupported"][0]["objectId"] == "unconvertible"
    compiled = compile_spec(parse_spec(destination))
    assert compiled["masterDimensions"] == compiled["masterMeasures"] == []
    assert "became master items" not in destination.read_text()


def test_adopt_and_existing_app_are_mutually_exclusive(tmp_path):
    from qlix.app_scaffold import scaffold

    source = write_export(tmp_path)
    assert main(["app", "scaffold", str(source), "--adopt", "--existing-app", "sales"]) == 1
    with pytest.raises(ValueError, match="mutually exclusive"):
        scaffold(export_bundle(), existing_app="sales", adopt=True)


def test_adopt_mode_pins_ids_mirrors_library_inlines_members_marks_unmanaged_and_adopts(
    tmp_path, capsys
):
    from qlix.app_adopt import _adoption_report
    from qlix.dsl.compiler import FORMAT_MAP
    from qlix.dsl.planner import plan_frontend

    # Start from a compiled spec with a foreign sheet ID, one referenced master
    # dimension, one referenced master measure, one inline KPI measure, one bar
    # chart, and one unsupported foreign extension object on the same sheet.
    seed_spec = parse_spec(
        {
            "version": 1,
            "app": "foreign_seed",
            "dimensions": {
                "region": {
                    "library_id": "dimRegion01",
                    "field": "Region",
                    "label": "Region",
                },
            },
            "measures": {
                "revenue": {
                    "library_id": "measRev01",
                    "expression": "Sum(Revenue)",
                    "label": "Revenue",
                    "format": "currency",
                },
                "inline_kpi": {
                    "expression": "Count(OrderID)",
                    "label": "Orders",
                    "format": "integer",
                    "inline": True,
                },
            },
            "sheets": {
                "overview": {
                    "id": "shForeign01",
                    "description": "Reviewed executive dashboard",
                    "title": "Executive Overview",
                    "grid": [24, 12],
                    "objects": {
                        "orders_kpi": {
                            "id": "kpiForeign01",
                            "type": "kpi",
                            "title": "Orders",
                            "measure": "inline_kpi",
                            "position": [0, 0, 12, 4],
                        },
                        "rev_bar": {
                            "id": "barForeign01",
                            "type": "bar",
                            "title": "Revenue by region",
                            "dimension": "region",
                            "measure": "revenue",
                            "position": [12, 0, 12, 8],
                        },
                    },
                    "unmanaged": [{"id": "extForeign01", "type": "custom-ext"}],
                }
            },
        }
    )
    compiled = compile_spec(seed_spec)
    sheet_props = copy.deepcopy(compiled["sheets"][0]["properties"])
    sheet_props["cells"].append(
        {
            "name": "extForeign01",
            "type": "custom-ext",
            "col": 0,
            "row": 4,
            "colspan": 12,
            "rowspan": 8,
        }
    )
    objects: dict[str, Any] = {
        "shForeign01": sheet_props,
        "extForeign01": {
            "qInfo": _info("extForeign01", "custom-ext"),
            "qMetaDef": {"title": "Third-party widget"},
        },
    }
    for child in compiled["sheets"][0]["children"]:
        objects[child["id"]] = copy.deepcopy(child["properties"])
    masters = {
        "dimRegion01": {
            "qInfo": _info("dimRegion01", "dimension"),
            "qMetaDef": {"title": "Region", "description": "", "tags": []},
            "qDim": {
                "qGrouping": "N",
                "qFieldDefs": ["Region"],
                "qFieldLabels": ["Region"],
            },
        },
        "measRev01": {
            "qInfo": _info("measRev01", "measure"),
            "qMetaDef": {"title": "Revenue", "description": "", "tags": []},
            "qMeasure": {
                "qDef": "Sum(Revenue)",
                "qLabel": "Revenue",
                "qGrouping": "N",
                "qExpressions": [],
                "qActiveExpression": 0,
                "qNumFormat": copy.deepcopy(FORMAT_MAP["currency"]),
            },
        },
    }
    state = {
        "objects": objects,
        "masters": masters,
        "children": {"shForeign01": ["kpiForeign01", "barForeign01", "extForeign01"]},
        "parents": {
            "kpiForeign01": "shForeign01",
            "barForeign01": "shForeign01",
            "extForeign01": "shForeign01",
        },
        "modelFields": ["Region", "Revenue", "OrderID"],
    }
    snapshot, library = inspection_documents(state, APP)
    bundle = {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP, "endpoint": "wss://engine.example:4747"},
        "snapshot": snapshot,
        "library": library,
    }
    source = write_export(tmp_path, bundle)
    destination = tmp_path / "adopted.yaml"
    assert main(["app", "scaffold", str(source), "--adopt", "--output", str(destination)]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["counts"] == {
        "sheets": 1,
        "objects": 2,
        "dimensions": 1,
        "measures": 2,
        "references": 2,
        "unmanaged": 1,
        "unsupported": 1,
    }
    assert report["unsupported"] == [
        {
            "objectId": "extForeign01",
            "objectType": "custom-ext",
            "title": "Third-party widget",
            "reason": "unsupported object type 'custom-ext'",
        }
    ]
    assert report["outputPath"] == str(destination)

    parsed = parse_spec(destination)
    sheet = next(iter(parsed.sheets.values()))
    assert sheet.id == "shForeign01"
    assert {obj.id for obj in sheet.objects.values()} == {"kpiForeign01", "barForeign01"}
    assert [u.id for u in sheet.unmanaged] == ["extForeign01"]
    assert all(d.library_id == "dimRegion01" for d in parsed.dimensions.values())
    referenced_measures = [m for m in parsed.measures.values() if m.library_id]
    inline_measures = [m for m in parsed.measures.values() if m.inline]
    assert len(referenced_measures) == 1 and referenced_measures[0].library_id == "measRev01"
    assert len(inline_measures) == 1 and inline_measures[0].expression == "Count(OrderID)"

    # Adopting the scaffolded YAML against the exact same live state succeeds
    # and produces a no-op plan.
    adoption = _adoption_report(parsed, state, APP)
    assert adoption["status"] == "adoptable"
    plan = plan_frontend(
        parsed,
        snapshot,
        app_id=APP,
        baseline=adoption["baseline"],
        library_snapshot=library,
    )
    assert plan["status"] == "reviewable"
    assert plan["summary"] == {"create": 0, "update": 0, "retire": 0, "noop": 3, "conflict": 0}


def test_adopt_without_library_returns_cli_error(tmp_path, capsys):
    bundle = export_bundle()
    del bundle["library"]
    assert main(["app", "scaffold", str(write_export(tmp_path, bundle)), "--adopt"]) == 1
    assert "library" in json.loads(capsys.readouterr().err)["error"]
