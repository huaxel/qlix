import json

import pytest

from qlix.cli import main
from qlix.script_lineage import analyze_path

SCRIPT = """\
// Lineage fixture.
SET vRoot = lib://Data;

Orders:
LOAD OrderId, Amount, $(vRoot) as Root
FROM [lib://Data/orders.qvd] (qvd);

Detail:
SQL SELECT * FROM dbo.Detail;

STORE Detail INTO [lib://Data/total.qvd] (qvd);
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def codes(report):
    return [issue["code"] for issue in report["issues"]]


def test_reports_tables_inputs_outputs_and_variables(tmp_path):
    script = write(tmp_path, "load.qvs", SCRIPT)
    report = analyze_path(script)
    assert report["status"] == "ok"
    assert [table["name"] for table in report["tables"]] == ["Orders", "Detail"]
    assert [table["line"] for table in report["tables"]] == [4, 8]
    assert {(item["kind"], item["target"]) for item in report["inputs"]} == {
        ("qvd", "lib://Data/orders.qvd"),
        ("sql", "dbo.Detail"),
    }
    assert report["outputs"] == [
        {
            "table": "Detail",
            "target": "lib://Data/total.qvd",
            "kind": "qvd",
            "dynamic": False,
            "file": str(script.resolve()),
            "line": 11,
        }
    ]
    assert [entry["name"] for entry in report["variables"]["declared"]] == ["vRoot"]
    assert report["variables"]["undeclared"] == []
    assert report["limitations"]


def test_comments_and_strings_do_not_create_sources(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        """\
// FROM [lib://Commented/one.qvd] (qvd);
/* FROM [lib://Commented/two.qvd] (qvd); */
TRACE 'FROM [lib://String/three.qvd] (qvd)';

Real:
LOAD 1 as One
FROM [lib://Real/four.qvd] (qvd);
""",
    )
    report = analyze_path(script)
    assert [item["target"] for item in report["inputs"]] == ["lib://Real/four.qvd"]
    assert codes(report) == []


def test_undeclared_variable_is_unresolved_unless_strict(tmp_path, capsys):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD $(vMissing) as X FROM [lib://a.qvd] (qvd);\n",
    )
    assert main(["script", "lineage", str(script)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unresolved"
    assert codes(report) == []
    assert [(item["kind"], item["name"], item["line"]) for item in report["unresolved"]] == [
        ("variable", "vMissing", 2)
    ]
    assert report["variables"]["undeclared"][0]["name"] == "vMissing"
    assert main(["script", "lineage", str(script), "--strict"]) == 2
    assert json.loads(capsys.readouterr().out)["strict"] is True


def test_include_is_followed_and_shared_variables_resolve(tmp_path):
    write(tmp_path, "setup.qvs", "LET vCutoff = Today();\n")
    script = write(
        tmp_path,
        "load.qvs",
        "INCLUDE [setup.qvs];\n\nT:\nLOAD $(vCutoff) as X FROM lib://a.qvd (qvd);\n",
    )
    report = analyze_path(script)
    assert report["status"] == "ok"
    assert [entry["status"] for entry in report["includes"]] == ["resolved"]
    assert {entry["name"] for entry in report["variables"]["declared"]} == {"vCutoff"}
    assert len(report["files"]) == 2


def test_missing_include_and_cycle_fail_the_check(tmp_path, capsys):
    first = write(tmp_path, "a.qvs", "INCLUDE [b.qvs];\nINCLUDE [absent.qvs];\n")
    write(tmp_path, "b.qvs", "INCLUDE [a.qvs];\n")
    report = analyze_path(first)
    assert report["status"] == "issues"
    assert set(codes(report)) == {"include_cycle", "missing_include"}
    assert len(report["files"]) == 2
    cycle = [entry for entry in report["includes"] if entry["status"] == "resolved"]
    assert [entry["target"] for entry in cycle] == ["b.qvs", "a.qvs"]
    assert main(["script", "lineage", str(first)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "issues"


def test_no_follow_includes_reads_only_the_named_file(tmp_path):
    write(tmp_path, "setup.qvs", "SET vFromInclude = 1;\n")
    script = write(tmp_path, "load.qvs", "INCLUDE [setup.qvs];\n")
    followed = analyze_path(script)
    alone = analyze_path(script, follow_includes=False)
    assert followed["variables"]["declared"][0]["name"] == "vFromInclude"
    assert alone["variables"]["declared"] == []
    assert len(alone["files"]) == 1
    assert [entry["status"] for entry in alone["includes"]] == ["not_followed"]


def test_resident_must_name_a_loaded_table(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD 1 as X FROM lib://a.qvd (qvd);\n\nU:\nLOAD X RESIDENT Missing;\n",
    )
    report = analyze_path(script)
    assert codes(report) == []
    assert report["status"] == "unresolved"
    assert report["unresolved"] == [
        {
            "kind": "table",
            "name": "Missing",
            "detail": "RESIDENT names no LOAD label in the analyzed files",
            "file": str(script.resolve()),
            "line": 5,
        }
    ]


def test_repeated_table_label_is_legal(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD 1 as X FROM lib://a.qvd (qvd);\n\nT:\nLOAD 2 as X FROM lib://b.qvd (qvd);\n",
    )
    report = analyze_path(script)
    assert codes(report) == []
    assert [table["name"] for table in report["tables"]] == ["T"]


def test_qualified_labels_and_nested_assignments_are_recognized(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        """\
Labels:
MAPPING LOAD * INLINE [
    Code, Label
    A, Alpha
];

Facts:
NoConcatenate
LOAD 1 as One FROM lib://a.qvd (qvd);

IF 1 = 1 THEN
    LET vRows = NoOfRows('Facts');
    TRACE rows=$(vRows), label=$(vLabel);
END IF
""",
    )
    report = analyze_path(script)
    assert [table["name"] for table in report["tables"]] == ["Labels", "Facts"]
    assert {entry["name"] for entry in report["variables"]["declared"]} == {"vRows"}
    assert [entry["name"] for entry in report["variables"]["undeclared"]] == ["vLabel"]
    assert [(entry["kind"], entry["name"]) for entry in report["unresolved"]] == [
        ("variable", "vLabel")
    ]


def test_connect_details_are_never_echoed(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "CONNECT TO [lib://QVDs] (username='secret-user', password='secret-pass');\n",
    )
    report = analyze_path(script)
    text = json.dumps(report)
    assert "secret-user" not in text and "secret-pass" not in text
    assert [item["kind"] for item in report["inputs"]] == ["connect"]


def test_report_is_deterministic(tmp_path):
    script = write(tmp_path, "load.qvs", SCRIPT)
    assert json.dumps(analyze_path(script)) == json.dumps(analyze_path(script))


def test_missing_script_is_a_usage_error(tmp_path, capsys):
    assert main(["script", "lineage", str(tmp_path / "absent.qvs")]) == 1
    assert "not a readable file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "source",
    [
        "T:\nLOAD 1 as X FROM [lib://a.qvd (qvd);\n",
        "TRACE 'unbalanced quote;\n",
        "/* unterminated comment;\n",
    ],
)
def test_unterminated_delimiters_are_reported_not_silently_clean(tmp_path, capsys, source):
    script = write(tmp_path, "load.qvs", source)
    report = analyze_path(script)
    assert report["schemaVersion"] == 1
    assert report["status"] == "issues"
    assert codes(report) == ["unclosed_delimiter"]
    assert main(["script", "lineage", str(script)]) == 2
    assert json.loads(capsys.readouterr().out)["issues"][0]["code"] == "unclosed_delimiter"


def test_include_expansions_are_recognized(tmp_path):
    write(tmp_path, "setup.qvs", "SET vFromInclude = 1;\n")
    script = write(
        tmp_path,
        "load.qvs",
        "$(Include=setup.qvs);\n$(Must_Include=$(vFile));\n",
    )
    report = analyze_path(script)
    statuses = [(entry["target"], entry["status"]) for entry in report["includes"]]
    assert ("setup.qvs", "resolved") in statuses
    assert ("$(vFile)", "dynamic") in statuses
    assert {entry["name"] for entry in report["variables"]["declared"]} == {"vFromInclude"}
    assert codes(report) == []
    assert [(entry["kind"], entry["name"]) for entry in report["unresolved"]] == [
        ("variable", "vFile")
    ]


def test_dynamic_include_path_is_not_an_error(tmp_path):
    script = write(tmp_path, "load.qvs", "SET vPath = lib://x/a.qvs;\nINCLUDE $(vPath);\n")
    report = analyze_path(script)
    assert report["status"] == "ok"
    assert [(entry["target"], entry["status"]) for entry in report["includes"]] == [
        ("$(vPath)", "dynamic")
    ]


def test_include_and_variable_mentions_inside_comments_are_ignored(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "// $(Include=absent.qvs)\n/* $(vAlsoMissing) */\nT:\nLOAD 1 as X;\n",
    )
    report = analyze_path(script)
    assert report["includes"] == []
    assert report["unresolved"] == []
    assert report["status"] == "ok"


def test_byte_order_mark_does_not_hide_the_first_statement(tmp_path):
    path = tmp_path / "bom.qvs"
    path.write_bytes("\ufeffT:\nLOAD 1 as X FROM [lib://a.qvd] (qvd);\n".encode())
    report = analyze_path(path)
    assert [table["name"] for table in report["tables"]] == ["T"]
    assert [item["target"] for item in report["inputs"]] == ["lib://a.qvd"]


def test_inline_label_and_replace_prefix_are_recognized(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "SET vKeep = 1; T: REPLACE LOAD 1 as X FROM [lib://a.qvd] (qvd);\n\nU:\nLOAD X RESIDENT T;\n",
    )
    report = analyze_path(script)
    assert [table["name"] for table in report["tables"]] == ["T", "U"]
    assert report["unresolved"] == []


def test_field_named_from_is_not_an_input(tmp_path):
    script = write(tmp_path, "load.qvs", "T:\nLOAD From, To as X FROM [lib://a.qvd] (qvd);\n")
    report = analyze_path(script)
    assert [item["target"] for item in report["inputs"]] == ["lib://a.qvd"]


def test_variable_names_match_case_insensitively(tmp_path):
    script = write(tmp_path, "load.qvs", "SET vRoot = lib://x;\nT:\nLOAD $(VROOT) as X;\n")
    report = analyze_path(script)
    assert report["variables"]["undeclared"] == []
    assert report["status"] == "ok"


def test_unreadable_include_is_an_issue_that_keeps_analyzing(tmp_path, capsys):
    (tmp_path / "broken.qvs").write_bytes(b"\xff\xfe\x00bad")
    script = write(tmp_path, "load.qvs", "INCLUDE [broken.qvs];\nT:\nLOAD 1 as X;\n")
    assert main(["script", "lineage", str(script)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert set(codes(report)) == {"include_unreadable"}
    assert [table["name"] for table in report["tables"]] == ["T"]


def test_a_missing_include_target_is_never_reported_as_resolved(tmp_path):
    script = write(tmp_path, "load.qvs", "INCLUDE [gone.qvs];\n")
    report = analyze_path(script)
    assert [(entry["status"], entry["resolved"]) for entry in report["includes"]] == [
        ("missing", None)
    ]


def test_empty_string_and_backslash_escape_do_not_swallow_the_script(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD Text(Num(X, '0.######', '.', '')) as X, 'it\\'s' as Y;\n"
        "STORE T INTO [lib://out.csv] (txt, delimiter is ',');\n",
    )
    report = analyze_path(script)
    assert codes(report) == []
    assert [item["target"] for item in report["outputs"]] == ["lib://out.csv"]


def test_statements_after_an_inline_if_condition_are_analyzed(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "If $(vStore) = 1 Then\n"
        "    STORE Fc_Params INTO [lib://out/Fc_Params.qvd] (qvd);\n"
        "Else\n"
        "    T2: LOAD 1 as X FROM [lib://in/a.qvd] (qvd);\n"
        "End If\n",
    )
    report = analyze_path(script)
    assert [item["target"] for item in report["outputs"]] == ["lib://out/Fc_Params.qvd"]
    assert [table["name"] for table in report["tables"]] == ["T2"]
    assert [item["target"] for item in report["inputs"]] == ["lib://in/a.qvd"]


def test_apostrophes_in_unquoted_trace_prose_do_not_start_a_string(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD 1 as X FROM [lib://a.qvd] (qvd);\n"
        "Trace [ERROR] l'indice est illisible. Reload abandonné.;\n"
        "STORE T INTO [lib://out.qvd] (qvd);\n",
    )
    report = analyze_path(script)
    assert codes(report) == []
    assert [item["target"] for item in report["outputs"]] == ["lib://out.qvd"]
    assert [table["name"] for table in report["tables"]] == ["T"]


def test_quote_after_from_without_a_space_does_not_swallow_the_statement(tmp_path):
    script = write(tmp_path, "load.qvs", "T:\nLOAD 1 as X FROM' [lib://a.qvd] (qvd);\n")
    report = analyze_path(script)
    assert codes(report) == []
    assert [item["target"] for item in report["inputs"]] == []


def test_unterminated_bracket_target_yields_no_bogus_input(tmp_path):
    script = write(tmp_path, "load.qvs", "T:\nLOAD 1 as X FROM [lib://a.qvd (qvd);\n")
    report = analyze_path(script)
    assert report["inputs"] == []
    assert codes(report) == ["unclosed_delimiter"]


def test_multiline_bracket_target_is_trimmed(tmp_path):
    script = write(tmp_path, "load.qvs", "T:\nLOAD 1 as X FROM [\nlib://a/one.qvd] (qvd);\n")
    report = analyze_path(script)
    assert [item["target"] for item in report["inputs"]] == ["lib://a/one.qvd"]


def test_expansions_inside_strings_are_real_uses(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "T:\nLOAD '$(vRequired)' as X FROM [lib://a.qvd] (qvd);\n// '$(vOnlyInComment)'\n",
    )
    report = analyze_path(script)
    assert [entry["name"] for entry in report["variables"]["undeclared"]] == ["vRequired"]
    assert report["status"] == "unresolved"


def test_bracketed_filename_with_glob_characters_is_not_expanded(tmp_path):
    write(tmp_path, "data1.qvs", "SET vWrong = 1;\n")
    write(tmp_path, "data[1].qvs", "SET vRight = 1;\n")
    script = write(tmp_path, "load.qvs", "INCLUDE 'data[1].qvs';\n")
    report = analyze_path(script)
    assert [entry["status"] for entry in report["includes"]] == ["resolved"]
    assert [entry["name"] for entry in report["variables"]["declared"]] == ["vRight"]


def test_include_depth_is_capped(tmp_path):
    for index in range(30):
        write(tmp_path, f"step{index}.qvs", f"INCLUDE [step{index + 1}.qvs];\n")
    write(tmp_path, "step30.qvs", "SET vEnd = 1;\n")
    report = analyze_path(tmp_path / "step0.qvs")
    assert "include_depth_exceeded" in codes(report)
    assert report["status"] == "issues"


def test_root_confines_includes_outside_it(tmp_path):
    write(tmp_path, "outside.qvs", "SET vOutside = 1;\n")
    inner = tmp_path / "repo"
    inner.mkdir()
    script = write(inner, "load.qvs", "INCLUDE [../outside.qvs];\n")
    confined = analyze_path(script, root=inner)
    assert [(entry["status"], entry["resolved"]) for entry in confined["includes"]] == [
        ("external", None)
    ]
    assert confined["variables"]["declared"] == []
    assert str(tmp_path / "outside.qvs") not in json.dumps(confined)


def test_drop_field_clause_is_not_a_source(tmp_path):
    script = write(tmp_path, "load.qvs", "DROP FIELD X FROM Table;\n")
    report = analyze_path(script)
    assert report["inputs"] == []
    assert report["status"] == "ok"


def test_unterminated_quoted_target_yields_no_bogus_input(tmp_path):
    script = write(tmp_path, "load.qvs", "T:\nLOAD 1 as X FROM 'lib://a.qvd\n")
    report = analyze_path(script)
    assert report["inputs"] == []
    assert codes(report) == ["unclosed_delimiter"]


def test_inline_then_assignment_is_declared(tmp_path):
    script = write(
        tmp_path,
        "load.qvs",
        "IF 1 = 1 THEN LET vInline = 1; TRACE $(vInline);\n",
    )
    report = analyze_path(script)
    assert [entry["name"] for entry in report["variables"]["declared"]] == ["vInline"]
    assert report["unresolved"] == []


def test_label_like_prose_in_a_trace_is_not_a_table(tmp_path):
    script = write(tmp_path, "load.qvs", "TRACE note: LOAD this text is prose;\n")
    report = analyze_path(script)
    assert report["tables"] == []
    assert report["status"] == "ok"
