import json
from pathlib import Path

import pytest
import yaml

from qlix.cli import main
from qlix.dsl.compiler import compile_spec
from qlix.dsl.expression_structure import ExpressionStructureError, structure_issue
from qlix.dsl.spec import parse_spec

SPEC = Path(__file__).resolve().parents[1] / "examples/synthetic-smoke.yaml"


@pytest.mark.parametrize(
    "expression",
    [
        "Sum({$<[Client]]ID]={'O''Brien'}, Year={2025,2026}>} Amount)",
        'If(A < B, "[a""()", Null())',
        "Sum( /* ) ] } */ Amount // '}]\n)",
        "'https://example.test/a/*b'",
        "Sum($(vGenerated)",  # expansion may supply the last parenthesis
        "Sum({<Year={'>2020'}>} Amount)",
        "Count(*)",
        "-Sum(Sales) /* + */",
        "'Total +'",
        "Sum(Amount) + $(vOffset)",
    ],
)
def test_does_not_reject_valid_or_dynamic_formula_structure(expression):
    assert structure_issue(expression) is None


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("Sum(Amount", "missing closing ')'"),
        ("Sum({A) }", "unexpected ')'"),
        ("Field]", "unexpected ']'"),
        ("'abc", "unterminated quoted"),
        ("[Order ID", "unterminated quoted"),
        ("Sum(A) /*", "unterminated block comment"),
        (" // no formula\n", "empty expression"),
        (
            "Sum(Amount) // keep parsing\n  + /* comment */",
            "missing operand after '+' (formula line 2, column 3)",
        ),
        ("Sum(Amount +)", "missing operand after '+'"),
        ("Sum(Amount) >=", "missing operand after '='"),
    ],
)
def test_reports_definite_formula_structure_errors(expression, expected):
    assert expected in structure_issue(expression)


def test_cli_compile_blocks_master_and_chart_formulas_before_output(tmp_path, capsys):
    spec = yaml.safe_load(SPEC.read_text())
    spec["measures"]["constant"]["expression"] = "Sum(PrivateAmount"
    spec["sheets"]["pilot"]["objects"]["constant"]["title_expression"] = "='Private literal"
    source = tmp_path / "sheets.yaml"
    source.write_text(yaml.safe_dump(spec), encoding="utf-8")
    output = tmp_path / "compiled.json"
    assert main(["dsl", "compile", str(source), "-o", str(output)]) == 1
    captured = capsys.readouterr()
    error = json.loads(captured.err)["error"]
    assert "measures.constant.expression" in error
    assert "sheets.pilot.objects.constant.title_expression" in error
    assert "Private" not in error
    assert captured.out == ""
    assert not output.exists()


def test_cli_plan_rejects_bad_formula(tmp_path, capsys):
    app = "00000000-0000-0000-0000-000000000001"
    spec = yaml.safe_load(SPEC.read_text())
    spec["measures"]["constant"]["expression"] = "Sum(Amount"
    source = tmp_path / "sheets.yaml"
    source.write_text(yaml.safe_dump(spec), encoding="utf-8")
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"appId": app, "sheets": [], "libraryObjects": []}))
    assert main(["dsl", "plan", str(source), "--app", app, "--snapshot", str(snapshot)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "measures.constant.expression" in json.loads(captured.err)["error"]


def test_compile_checks_listbox_title_formulas_but_preserves_literals_and_macros():
    obj = {
        "type": "listbox",
        "dimension": "region",
        "position": [0, 0, 6, 6],
        "listbox_options": {"region": {"title_expression": "='Region' &"}},
    }
    spec = {
        "version": 1,
        "app": "test",
        "dimensions": {"region": {"field": "Region", "label": "Region"}},
        "measures": {},
        "sheets": {"main": {"title": "Main", "grid": [24, 12], "objects": {"lb": obj}}},
    }
    with pytest.raises(ExpressionStructureError) as err:
        compile_spec(parse_spec(spec))
    assert err.value.locations == (
        "sheets.main.objects.lb.listbox_options.region.title_expression",
    )
    obj["listbox_options"]["region"] = {"title_expression": "$(t.Region)"}
    compile_spec(parse_spec(spec))
    obj["listbox_options"]["region"] = {"title": "Region &"}
    compile_spec(parse_spec(spec))
