"""Offline tests for the read-only app audit of a local export artifact."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from qlix.app_audit import audit_export, run
from qlix.cli import main

APP = "00000000-0000-4000-8000-000000000001"

REAL_SHEET = {
    "id": "sheet-1",
    "title": "Overview",
    "description": "",
    "properties": {"qInfo": {"qId": "sheet-1", "qType": "sheet"}, "cells": []},
    "visualizations": [
        {
            "id": "chart-1",
            "type": "kpi",
            "properties": {
                "qInfo": {"qId": "chart-1", "qType": "kpi"},
                "qMetaDef": {"title": "Total"},
                "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m-total"}]},
            },
        }
    ],
}


def measure(master_id: str, title: str, expression: str = "Sum(Amount)") -> dict[str, Any]:
    return {
        "type": "measure",
        "properties": {
            "qInfo": {"qId": master_id, "qType": "measure"},
            "qMeasure": {"qDef": expression},
            "qMetaDef": {"title": title},
        },
    }


def dimension(master_id: str, title: str, field: str = "Region") -> dict[str, Any]:
    return {
        "type": "dimension",
        "properties": {
            "qInfo": {"qId": master_id, "qType": "dimension"},
            "qDim": {"qFieldDefs": [field]},
            "qMetaDef": {"title": title},
        },
    }


def export(
    *,
    sheets: list[dict[str, Any]] | None = None,
    masters: dict[str, Any] | None = None,
    model_fields: list[str] | None = None,
    objects: list[dict[str, Any]] | None = None,
    complete: bool = True,
) -> dict[str, Any]:
    """Build a minimal artifact with the shape ``qlix app export`` writes."""
    snapshot: dict[str, Any] = {
        "appId": APP,
        "sheets": sheets if sheets is not None else [REAL_SHEET],
        "libraryObjects": [],
        "modelFields": model_fields if model_fields is not None else ["Amount", "Region"],
    }
    if objects is not None:
        snapshot["objects"] = objects
    return {
        "kind": "qlix/frontend-export",
        "schemaVersion": 1,
        "target": {"appId": APP, "endpoint": "https://qlik.example.com/proxy"},
        "scope": {
            "visibility": "engine-visible-to-connected-identity",
            "publishedAndCommunityCoverage": "not_verified",
            "omitted": ["bookmarks", "dataRows", "loadScript"],
        },
        "snapshot": snapshot,
        "library": {
            "appId": APP,
            "masterLibraryComplete": complete,
            "masters": masters if masters is not None else {"m-total": measure("m-total", "Total")},
        },
    }


def ids(report: dict[str, Any], category: str) -> list[str]:
    return [finding["id"] for finding in report["findings"][category]]


def unknown_codes(report: dict[str, Any]) -> set[str]:
    return {entry["code"] for entry in report["unknown"]}


def write(tmp_path: Path, bundle: dict[str, Any], name: str = "frontend.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(bundle), encoding="utf-8")
    return path


def audit(bundle: dict[str, Any]) -> dict[str, Any]:
    return audit_export(bundle, source="frontend.json")


def test_no_findings_report_still_lists_unknowns():
    report = audit(export())
    assert report["status"] == "no_findings"
    assert report["counts"] == {
        "unusedMaster": 0,
        "duplicateTitle": 0,
        "brokenReference": 0,
        "total": 0,
        "unknown": report["counts"]["unknown"],
    }
    assert report["counts"]["unknown"] > 0
    assert {"visibility-scoped", "expression-fields-not-audited"} <= unknown_codes(report)


def test_unused_measure_is_reported():
    bundle = export(
        masters={"m-total": measure("m-total", "Total"), "m-spare": measure("m-spare", "Spare")}
    )
    report = audit(bundle)
    assert ids(report, "unusedMaster") == ["unused-master:measure:m-spare"]
    finding = report["findings"]["unusedMaster"][0]
    assert finding["objectId"] == "m-spare"
    assert finding["objectType"] == "measure"
    assert finding["title"] == "Spare"
    assert "no exported sheet" in finding["reason"]


def test_unused_dimension_is_reported():
    bundle = export(
        sheets=[
            {
                **REAL_SHEET,
                "visualizations": [
                    *REAL_SHEET["visualizations"],
                    {
                        "id": "list-1",
                        "type": "listbox",
                        "properties": {
                            "qInfo": {"qId": "list-1", "qType": "listbox"},
                            "qListObjectDef": {"qLibraryId": "d-region"},
                        },
                    },
                ],
            }
        ],
        masters={
            "m-total": measure("m-total", "Total"),
            "d-region": dimension("d-region", "Region"),
            "d-unused": dimension("d-unused", "Product", field="Product"),
        },
    )
    report = audit(bundle)
    assert ids(report, "unusedMaster") == ["unused-master:dimension:d-unused"]
    assert report["findings"]["unusedMaster"][0]["objectType"] == "dimension"


def test_duplicate_sheet_and_master_titles_are_reported_separately():
    sheets = [
        {**REAL_SHEET, "id": "sheet-a", "title": "Sales overview"},
        {
            "id": "sheet-b",
            "title": "  sales   OVERVIEW ",
            "properties": {"qInfo": {"qId": "sheet-b", "qType": "sheet"}},
            "visualizations": [],
        },
    ]
    masters = {
        "m-1": measure("m-1", "Revenue"),
        "m-2": measure("m-2", "revenue"),
        "d-1": dimension("d-1", "Region"),
    }
    sheets[0]["visualizations"] = [
        {
            "id": "chart-1",
            "type": "kpi",
            "properties": {
                "qInfo": {"qId": "chart-1", "qType": "kpi"},
                "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m-1"}, {"qLibraryId": "m-2"}]},
            },
        }
    ]
    report = audit(export(sheets=sheets, masters=masters))
    assert len(ids(report, "duplicateTitle")) == 2
    sheet_finding = next(
        finding
        for finding in report["findings"]["duplicateTitle"]
        if finding["objectType"] == "sheet"
    )
    assert sheet_finding["objectIds"] == ["sheet-a", "sheet-b"]
    assert sheet_finding["title"] == "Sales overview"
    master_finding = next(
        finding
        for finding in report["findings"]["duplicateTitle"]
        if finding["objectType"] == "master"
    )
    assert master_finding["objectIds"] == ["m-1", "m-2"]


def test_broken_library_reference_is_reported():
    sheet = {
        **REAL_SHEET,
        "visualizations": [
            {
                "id": "chart-ghost",
                "type": "barchart",
                "properties": {
                    "qInfo": {"qId": "chart-ghost", "qType": "barchart"},
                    "qMetaDef": {"title": "Ghost"},
                    "qHyperCubeDef": {"qDimensions": [{"qLibraryId": "d-ghost"}]},
                },
            }
        ],
    }
    report = audit(export(sheets=[sheet], masters={"m-total": measure("m-total", "Total")}))
    findings = report["findings"]["brokenReference"]
    assert [finding["id"] for finding in findings] == [
        "broken-reference:library:chart-ghost:dimension:d-ghost"
    ]
    assert findings[0]["reference"] == "d-ghost"
    assert findings[0]["referenceKind"] == "dimension"
    assert findings[0]["objectId"] == "chart-ghost"
    assert findings[0]["title"] == "Ghost"
    assert findings[0]["property"] == "qHyperCubeDef.qDimensions[0].qLibraryId"
    assert "does not list this object" in findings[0]["reason"]


def test_misclassified_library_reference_is_reported():
    sheet = {
        **REAL_SHEET,
        "visualizations": [
            {
                "id": "chart-1",
                "type": "kpi",
                "properties": {
                    "qInfo": {"qId": "chart-1", "qType": "kpi"},
                    "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "d-region"}]},
                },
            }
        ],
    }
    report = audit(export(sheets=[sheet], masters={"d-region": dimension("d-region", "Region")}))
    findings = report["findings"]["brokenReference"]
    assert [finding["id"] for finding in findings] == [
        "broken-reference:library:chart-1:measure:d-region"
    ]
    assert "lists this object as a dimension, not a measure" in findings[0]["reason"]


def test_masterobject_template_placeholders_are_exempt():
    """A published app's master visualization keeps d1/m17 placeholders."""
    template = {
        "id": "master-viz",
        "properties": {
            "qInfo": {"qId": "master-viz", "qType": "masterobject"},
            "qHyperCubeDef": {
                "qDimensions": [{"qLibraryId": "d1"}],
                "qMeasures": [{"qLibraryId": "m17"}],
            },
        },
    }
    report = audit(export(sheets=[], objects=[template], masters={}))
    assert report["findings"]["brokenReference"] == []
    assert report["counts"]["total"] == 0
    assert "skipped-masterobject-template" in unknown_codes(report)
    assert any(
        entry["objectId"] == "master-viz"
        for entry in report["unknown"]
        if entry["code"] == "skipped-masterobject-template"
    )


def test_template_placeholders_still_count_as_uses_for_a_reused_master():
    template = {
        "id": "master-viz",
        "properties": {
            "qInfo": {"qId": "master-viz", "qType": "masterobject"},
            "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m-total"}]},
        },
    }
    report = audit(
        export(sheets=[], objects=[template], masters={"m-total": measure("m-total", "Total")})
    )
    assert report["findings"]["unusedMaster"] == []


def test_object_without_properties_is_unauditable_not_clean():
    sheet = {
        **REAL_SHEET,
        "visualizations": [{"id": "opaque", "type": "kpi"}],
    }
    report = audit(export(sheets=[sheet], masters={}))
    assert report["counts"]["total"] == 0
    assert any(
        entry["code"] == "unauditable-object" and entry["objectId"] == "opaque"
        for entry in report["unknown"]
    )


def test_incomplete_master_library_suppresses_library_findings():
    sheet = {
        **REAL_SHEET,
        "visualizations": [
            {
                "id": "chart-1",
                "type": "kpi",
                "properties": {
                    "qInfo": {"qId": "chart-1", "qType": "kpi"},
                    "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m-ghost"}]},
                },
            }
        ],
    }
    report = audit(export(sheets=[sheet], masters={}, complete=False))
    assert report["findings"]["brokenReference"] == []
    assert "library-incomplete" in unknown_codes(report)


def test_missing_model_inventory_skips_field_references():
    sheet = {
        **REAL_SHEET,
        "visualizations": [
            {
                "id": "chart-1",
                "type": "kpi",
                "properties": {
                    "qInfo": {"qId": "chart-1", "qType": "kpi"},
                    "qHyperCubeDef": {
                        "qMeasures": [{"qLibraryId": "m-total", "qDef": {"qDef": "Sum([Amount])"}}]
                    },
                },
            }
        ],
    }
    bundle = export(sheets=[sheet])
    del bundle["snapshot"]["modelFields"]
    report = audit(bundle)
    assert report["findings"]["brokenReference"] == []
    assert "model-fields-absent" in unknown_codes(report)


def test_broken_field_reference_and_present_field():
    sheet = {
        **REAL_SHEET,
        "visualizations": [
            {
                "id": "chart-fields",
                "type": "barchart",
                "properties": {
                    "qInfo": {"qId": "chart-fields", "qType": "barchart"},
                    "qMetaDef": {"title": "Fields"},
                    "qHyperCubeDef": {
                        "qDimensions": [{"qDef": {"qFieldDefs": ["[Region]"]}}],
                        "qMeasures": [
                            {
                                "qLibraryId": "m-total",
                                "qDef": {"qDef": "Sum([Amount]) + Sum([MissingField])"},
                            }
                        ],
                    },
                },
            }
        ],
    }
    report = audit(export(sheets=[sheet]))
    findings = report["findings"]["brokenReference"]
    assert [finding["reference"] for finding in findings] == ["MissingField"]
    assert findings[0]["referenceKind"] == "field"
    assert findings[0]["id"] == "broken-reference:field:chart-fields:missingfield"
    assert findings[0]["property"] == "qHyperCubeDef.qMeasures[0].qDef.qDef"


def test_report_is_advisory_and_declares_deletion_out_of_scope():
    report = audit(export(masters={"m-spare": measure("m-spare", "Spare")}))
    assert report["mode"] == "offline"
    assert report["readOnly"]["mutations"] == "none"
    assert report["readOnly"]["deletion"] == "out-of-scope"
    assert "Destroy*" in report["readOnly"]["note"]
    assert report["kind"] == "qlix/app-audit"
    assert report["schemaVersion"] == 1
    assert report["app"]["appId"] == APP
    assert report["app"]["export"]["path"] == "frontend.json"


def test_report_is_deterministic():
    bundle = export(
        masters={
            "m-spare": measure("m-spare", "Spare"),
            "m-spare-2": measure("m-spare-2", "Spare"),
        }
    )
    assert audit(bundle) == audit(bundle)


def test_sheet_title_is_read_from_the_export_record():
    report = audit(
        export(
            sheets=[
                {**REAL_SHEET, "id": "sheet-a", "title": "Same"},
                {"id": "sheet-b", "title": "Same", "properties": {}, "visualizations": []},
            ]
        )
    )
    assert ids(report, "duplicateTitle")


@pytest.mark.parametrize("payload", ["not json", "[]", '{"kind": "other", "schemaVersion": 1}'])
def test_invalid_export_exits_one(tmp_path, capsys, payload):
    path = tmp_path / "export.json"
    path.write_text(payload, encoding="utf-8")
    assert main(["app", "audit", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error"]


def test_missing_export_exits_one(tmp_path, capsys):
    assert main(["app", "audit", str(tmp_path / "absent.json")]) == 1
    assert json.loads(capsys.readouterr().err)["error"]


def test_mismatched_app_binding_exits_one(tmp_path, capsys):
    bundle = export()
    bundle["library"]["appId"] = "00000000-0000-4000-8000-000000000002"
    path = write(tmp_path, bundle)
    assert main(["app", "audit", str(path)]) == 1
    assert "different app" in json.loads(capsys.readouterr().err)["error"]


def test_export_with_no_findings_exits_zero(tmp_path, capsys):
    assert main(["app", "audit", str(write(tmp_path, export()))]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert captured.err == ""
    assert report["status"] == "no_findings"
    assert report["counts"]["total"] == 0


def test_findings_exit_two(tmp_path, capsys):
    bundle = export(
        masters={"m-total": measure("m-total", "Total"), "m-spare": measure("m-spare", "Spare")}
    )
    assert main(["app", "audit", str(write(tmp_path, bundle))]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "findings"
    assert report["counts"]["unusedMaster"] == 1
    assert report["counts"]["total"] == 1


def test_help_states_read_only_scope(capsys):
    with pytest.raises(SystemExit):
        main(["app", "audit", "--help"])
    output = capsys.readouterr().out
    assert "never deletes" in output
    assert "Destroy*" in output


def test_run_never_writes_beside_the_artifact(tmp_path, capsys):
    path = write(tmp_path, export(masters={"m-spare": measure("m-spare", "Spare")}))
    before = sorted(item.name for item in tmp_path.iterdir())
    assert run(_args(path)) == 2
    capsys.readouterr()
    assert sorted(item.name for item in tmp_path.iterdir()) == before


def _args(path: Path) -> Any:
    from argparse import Namespace

    return Namespace(export=path)


def test_audit_reads_the_shape_the_export_projection_writes():
    """The exporter's own projection is what this audit consumes."""
    from qlix.dsl.runtime import inspection_documents

    state = {
        "objects": {
            "sheet-1": {
                "qInfo": {"qId": "sheet-1", "qType": "sheet"},
                "cells": [{"name": "chart-1", "type": "kpi"}],
                "qMetaDef": {"title": "Overview"},
            },
            "chart-1": {
                "qInfo": {"qId": "chart-1", "qType": "kpi"},
                "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m-1"}]},
            },
            "master-viz": {
                "qInfo": {"qId": "master-viz", "qType": "masterobject"},
                "qHyperCubeDef": {"qMeasures": [{"qLibraryId": "m1"}]},
            },
        },
        "masters": {
            "m-1": {
                "qInfo": {"qId": "m-1", "qType": "measure"},
                "qMeasure": {"qDef": "Sum(Amount)"},
                "qMetaDef": {"title": "Total"},
            },
            "d-spare": {
                "qInfo": {"qId": "d-spare", "qType": "dimension"},
                "qDim": {"qFieldDefs": ["Amount"]},
                "qMetaDef": {"title": "Spare"},
            },
        },
        "children": {"sheet-1": ["chart-1"]},
        "parents": {"chart-1": "sheet-1"},
        "modelFields": ["Amount"],
    }
    snapshot, library = inspection_documents(state, APP)
    report = audit(
        {
            "kind": "qlix/frontend-export",
            "schemaVersion": 1,
            "target": {"appId": APP},
            "scope": {
                "visibility": "engine-visible-to-connected-identity",
                "publishedAndCommunityCoverage": "not_verified",
            },
            "snapshot": snapshot,
            "library": library,
        }
    )
    assert ids(report, "unusedMaster") == ["unused-master:dimension:d-spare"]
    assert report["findings"]["brokenReference"] == []
    assert "skipped-masterobject-template" in unknown_codes(report)


def test_sheet_children_are_not_grouped_as_sheets():
    """Only sheet records take part in the sheet title comparison."""
    sheet = {
        **REAL_SHEET,
        "children": [
            {"id": "chart-child", "properties": {"qInfo": {"qId": "chart-child", "qType": "kpi"}}}
        ],
    }
    report = audit(export(sheets=[sheet], masters={}))
    assert report["findings"]["duplicateTitle"] == []
    assert "untitled-object" not in unknown_codes(report)


@pytest.mark.parametrize("expression_owner", ["chart", "master"])
def test_alternate_state_name_is_not_treated_as_a_field(expression_owner):
    bundle = deepcopy(export())
    expression = "Sum({[Prior State]} [Amount])"
    if expression_owner == "master":
        bundle["library"]["masters"]["m-total"] = measure("m-total", "Total", expression)
    else:
        chart = bundle["snapshot"]["sheets"][0]["visualizations"][0]
        chart["properties"]["qHyperCubeDef"]["qMeasures"] = [{"qDef": {"qDef": expression}}]
    report = audit(bundle)
    assert report["findings"]["brokenReference"] == []
    assert "expression-fields-not-audited" in unknown_codes(report)


def test_audits_master_expressions_and_literal_dimension_fields():
    report = audit(
        export(
            masters={
                "m-total": measure("m-total", "Total", "Sum([Missing])"),
                "d-region": dimension("d-region", "Region", "Missing Region"),
            }
        )
    )
    assert ids(report, "brokenReference") == [
        "broken-reference:field:d-region:missing region",
        "broken-reference:field:m-total:missing",
    ]
