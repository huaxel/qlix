"""Corrupt compiler output after valid YAML parsing to test the egress guard."""

import json
from pathlib import Path

import pytest

from qlix.cli import main
from qlix.dsl import compiler

SPEC = Path(__file__).resolve().parents[1] / "examples/native-contract.yaml"


def test_native_contract_pilot_compiles(capsys):
    assert main(["dsl", "compile", str(SPEC), "--check"]) == 0
    assert capsys.readouterr() == ("", "")
    assert main(["dsl", "compile", str(SPEC)]) == 0
    output = json.loads(capsys.readouterr().out)
    (sheet,) = output["sheets"]
    assert [child["properties"]["qInfo"]["qType"] for child in sheet["children"]] == [
        "kpi",
        "sn-table",
    ]
    kpi, table = (child["properties"] for child in sheet["children"])
    measure = kpi["qHyperCubeDef"]["qMeasures"][0]
    table_measure = table["qHyperCubeDef"]["qMeasures"][0]
    dimension = table["qHyperCubeDef"]["qDimensions"][0]
    for member in (measure, dimension):
        assert member["qAttributeDimensions"] == []
        assert member["qAttributeExpressions"] == []
        assert member["qCalcCond"] == {}
        assert member["qCalcCondition"] == {"qCond": {}, "qMsg": {}}
    assert measure["qTrendLines"] == []
    assert measure["qMiniChartDef"]["qMaxNumberPoints"] == -1
    assert measure["qMiniChartDef"]["qOtherTotalSpec"]["qOtherMode"] == "OTHER_OFF"
    assert "qNullSuppression" not in measure["qMiniChartDef"]
    assert "qSuppressOther" not in measure["qMiniChartDef"]["qOtherTotalSpec"]
    assert table_measure["qMiniChartDef"]["qNullSuppression"] is True
    assert table_measure["qMiniChartDef"]["qOtherTotalSpec"]["qSuppressOther"] is True
    assert table_measure["qMiniChartDef"]["qSortBy"] == {"qExpression": {}}
    measure_definition = measure["qDef"]
    assert measure_definition["qAccumulate"] == 0
    assert measure_definition["qActiveExpression"] == 0
    assert measure_definition["qExpressions"] == []
    assert measure_definition["qTags"] == []
    assert measure_definition["measureAxis"] == {"min": 0, "max": 100}
    assert measure_definition["conditionalColoring"]["useConditionalColoring"] is False


def _corrupt(monkeypatch, renderer, path, value):
    build = getattr(compiler, renderer)

    def malformed(*args):
        props = build(*args)
        location = path.split("/")[1:]
        parent = props
        for key in location[:-1]:
            parent = parent[int(key)] if isinstance(parent, list) else parent[key]
        if isinstance(parent, list):
            parent[int(location[-1])] = value
        else:
            parent[location[-1]] = value
        return props

    monkeypatch.setattr(compiler, renderer, malformed)


@pytest.mark.parametrize(
    ("renderer", "obj", "path", "value"),
    [
        ("_compile_kpi_object", "total", "/qInfo/qId", "different"),
        ("_compile_kpi_object", "total", "/qHyperCubeDef/qInitialDataFetch/0/qWidth", True),
        ("_compile_table_object", "rows", "/qHyperCubeDef/qDimensions/0/qLibraryId", 42),
        ("_compile_table_object", "rows", "/qHyperCubeDef/qInterColumnSortOrder/0", "0"),
        ("_compile_table_object", "rows", "/visualization", "table"),
    ],
)
def test_compile_check_rejects_malformed_native_output(
    monkeypatch, capsys, renderer, obj, path, value
):
    _corrupt(monkeypatch, renderer, path, value)
    assert main(["dsl", "compile", str(SPEC), "--check"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    error = json.loads(captured.err)["error"]
    assert f"sheets.pilot.objects.{obj} at {path}:" in error


def test_app_check_reports_native_output_failure(monkeypatch, capsys, tmp_path):
    (tmp_path / "sheet.yaml").write_bytes(SPEC.read_bytes())
    (tmp_path / "script.qvs").write_text("LET revision = 1;\n")
    path = tmp_path / "Qlikfile.toml"
    path.write_text(
        'version = 1\n[targets.pilot]\nconnection = "offline"\n'
        'script = "script.qvs"\nsheets = "sheet.yaml"\n'
    )
    _corrupt(monkeypatch, "_compile_kpi_object", "/qHyperCubeDef/qMeasures", [])
    assert main(["app", "check", str(path)]) == 2
    captured = capsys.readouterr()
    assert not captured.err
    (failed,) = json.loads(captured.out)["failed"]
    assert failed["id"] == "targets.pilot.structure"
    assert "sheets.pilot.objects.total at /qHyperCubeDef:" in failed["detail"]


def test_paired_qvs_and_browser_fixture_preserves_evidence_boundaries(capsys, tmp_path):
    examples = SPEC.parent
    project = examples / "native-contract.Qlikfile.toml"
    assert main(["app", "check", str(project)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "not_verified" and report["failed"] == []
    pending = {check["id"] for check in report["not_verified"]}
    assert {"targets.native-contract.script.syntax", "targets.native-contract.render"} <= pending

    output = tmp_path / "ui.json"
    assert (
        main(
            [
                "dsl",
                "ui-manifest",
                str(SPEC),
                str(examples / "native-contract-ui.yaml"),
                "--base-url",
                "https://example.invalid/proxy",
                "--app",
                "00000000-0000-0000-0000-000000000001",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    manifest = json.loads(output.read_text())
    (step,) = manifest["steps"]
    assert [value["text"] for value in step["values"]] == ["3"]
    assert [header["text"] for header in step["tableHeaders"]] == ["Step", "Synthetic total"]
    assert [row["cells"] for row in step["tableRows"]] == [["1", "1"], ["2", "1"], ["3", "1"]]
    for checkpoint in [step, *manifest["cleanup"]]:
        assert not checkpoint.get("reload") and not checkpoint.get("click")
