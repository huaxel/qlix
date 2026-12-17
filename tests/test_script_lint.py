import json

import pytest

from qlix.cli import main
from qlix.reference import FunctionEntry, Reference
from qlix.script_lint import bind_qvd_sources, lint_script


def qvd(tmp_path, name="orders.qvd"):
    fields = [
        ("Amount", "INTEGER", ["$numeric", "$integer"]),
        ("OrderDate", "DATE", ["$numeric", "$date"]),
        ("EventTime", "TIMESTAMP", ["$numeric", "$timestamp"]),
        ("Customer", "ASCII", ["$text", "$ascii"]),
    ]
    body = "".join(
        "<QvdFieldHeader>"
        f"<FieldName>{field}</FieldName>"
        f"<NumberFormat><Type>{number_format}</Type></NumberFormat>"
        f"<Tags>{''.join(f'<String>{tag}</String>' for tag in tags)}</Tags>"
        "</QvdFieldHeader>"
        for field, number_format, tags in fields
    )
    path = tmp_path / name
    path.write_bytes(
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<QvdTableHeader><TableName>Orders</TableName><Fields>{body}</Fields></QvdTableHeader>"
        ).encode()
        + b"\r\n\x00"
        + b"binary"
    )
    return path


def reference():
    return Reference(
        engine_version="12.2.0",
        synced_at="2026-12-09T00:00:00+00:00",
        functions=(
            FunctionEntry(
                "Num#", "NUMI", "dual Num# (text[, format_code[, decimal_sep[, thousands_sep]]])"
            ),
            FunctionEntry("Date#", "NUMI", "dual Date# (text[, format_code])"),
            FunctionEntry("Timestamp#", "NUMI", "dual Timestamp# (text[, format_code])"),
            FunctionEntry("fAbs", "NUM", "num fAbs (x)"),
        ),
    )


SCRIPT = """\
Orders:
LOAD
  Num#(Amount) AS AmountNum,
  Date#(OrderDate) AS DateText,
  Num#(Customer) AS CustomerNum,
  Timestamp#(EventTime) AS EventTs,
  Num#(RawText) AS RawNum
FROM [orders.qvd] (qvd);
"""


def codes(report):
    return [finding["code"] for finding in report["findings"]]


def test_flags_interpretation_of_typed_fields(tmp_path):
    qvd(tmp_path)
    report = lint_script(SCRIPT, base_dir=tmp_path, reference=reference())
    assert report["status"] == "errors"
    assert report["counts"] == {"errors": 3, "warnings": 0}
    assert [finding["line"] for finding in report["findings"]] == [3, 4, 6]
    assert codes(report) == ["redundant_type_interpretation"] * 3
    messages = " ".join(finding["message"] for finding in report["findings"])
    assert "Amount is already numeric" in messages
    assert "OrderDate is already date" in messages
    assert "EventTime is already timestamp" in messages


def test_resident_load_inherits_types(tmp_path):
    qvd(tmp_path)
    script = """\
Base:
LOAD * FROM [orders.qvd] (qvd);

Derived:
LOAD Num#(Amount) AS A RESIDENT Base;
"""
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert codes(report) == ["redundant_type_interpretation"]


def test_unknown_function_is_a_warning_with_a_suggestion(tmp_path):
    script = """\
T:
LOAD Abs(Amount) AS A, QvdCreateTime('orders.qvd') AS Created
FROM [orders.qvd] (qvd);
"""
    # `Abs` stays unknown on purpose: Qlik documents `Fabs()` for script, the
    # Engine catalogue lists only `fAbs`, and production scripts using `Abs`
    # have no recorded reload (validation of the ones we saw predates its use).
    qvd(tmp_path)
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert report["status"] == "warnings"
    assert codes(report) == ["unknown_function"]
    assert "fAbs" in report["findings"][0]["message"]


def test_script_only_file_and_table_functions_are_known(tmp_path):
    # The Engine catalogue (GetFunctions, Engine 12.2561.21) omits these script functions.
    script = """\
FOR EACH vFile IN FileList('lib://Data/*.qvd')
  Files:
  LOAD FileBaseName() AS Base, FileName() AS Name, FileDir() AS Dir,
       FileExtension() AS Ext, FilePath() AS Path, FileSize('$(vFile)') AS Size,
       FileTime('$(vFile)') AS Modified, AutoNumber(Key) AS Id,
       AutoNumberHash128(A, B) AS H128, AutoNumberHash256(A, B) AS H256
  FROM [orders.qvd] (qvd);
NEXT vFile
FOR EACH vDir IN DirList('lib://Data/*')
NEXT vDir
LET vTables = TableName(0) & TableNumber('Files') & Evaluate('1+1');
"""
    qvd(tmp_path)
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert "unknown_function" not in codes(report)


def test_parameterized_variable_expansion_is_not_a_function_call(tmp_path):
    # Verbatim shape from a production script: a SET macro called as $(name(args)).
    script = """\
SET fFHAmount=If(Len(Trim($1)&'')=0,0,Num#($1,'#,##0.##','.',','));
T:
LOAD $(fFHAmount(TCA_AMOUNT_TOTAL)) + $(fFHAmount(TCA_AMOUNT_AGGLO)) AS Amount,
     $(fUndefinedHere(X)) AS FromInclude,
     $(fWrap(fAbs(1, 2))) AS StillChecked,
     $(=Bogus(1)) AS EvaluatedExpansion
FROM [orders.qvd] (qvd);
"""
    qvd(tmp_path)
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    unknown = [f["message"] for f in report["findings"] if f["code"] == "unknown_function"]
    assert not any(name in " ".join(unknown) for name in ("fFHAmount", "fUndefined", "fWrap"))
    # The exemption covers only the variable name: calls in its arguments and
    # functions inside a $(=...) expression are still checked.
    assert any("Bogus" in message for message in unknown)
    assert "arity_mismatch" in codes(report)


def test_trace_text_is_prose_but_its_expansions_are_checked(tmp_path):
    # Verbatim shapes from production scripts: TRACE text is unquoted free text.
    script = """\
TRACE [RC] per-year assessed totals (Annee:Recette=Montant): $(vTotals);
Trace >>> END 02_Mappings (elapsed): $(Interval(Now(1) - vTimer, 'hh:mm:ss')) <<<;
Trace   - Tax Calculations (z030c): $(=Bogus(1));
TRACE nested $(fWrap(fAbs(1, 2)));
"""
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    unknown = " ".join(f["message"] for f in report["findings"] if f["code"] == "unknown_function")
    for prose in ("totals", "_Mappings", "Calculations"):
        assert f"'{prose}'" not in unknown
    assert "'Bogus'" in unknown and "'Now'" in unknown
    assert "arity_mismatch" in codes(report)


def test_apostrophe_in_trace_text_does_not_hide_later_calls(tmp_path):
    # Verbatim shape from a production script: an apostrophe in unquoted TRACE text
    # used to open a string, inverting quote state for the rest of the file.
    script = """\
IF vCount > 0 THEN
    Trace [INFO] Détails des clés d'objet dupliquées ($(vCount) lignes).;
END IF
T:
LOAD 'Ghost BP ID has invalid length (expected 10 digits)' AS Issue,
     fAbs(1, 2) AS Broken
FROM [orders.qvd] (qvd);
"""
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert [f["code"] for f in report["findings"]] == ["arity_mismatch"]
    assert report["findings"][0]["line"] == 6


def test_trace_after_newline_terminated_control_statement(tmp_path):
    script = """\
IF 1 = 1 THEN
    LET x = 1;
End If
Trace >>> END 05_Finalize (elapsed) can't stop;
FOR EACH v IN 'a', 'b'
NEXT v
Trace done (all);
T:
LOAD Id,
     Trace,
     fAbs(1, 2) AS Broken
FROM [orders.qvd] (qvd);
"""
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    # Prose is skipped; a field named Trace inside a LOAD list is not TRACE text.
    assert [(f["code"], f["line"]) for f in report["findings"]] == [("arity_mismatch", 11)]


def test_unclosed_trace_expansion_does_not_swallow_later_code(tmp_path):
    # Without the reset, the stray `)` would close the unclosed expansion and
    # resume TRACE prose mode, hiding fAbs from the linter.
    script = (
        "TRACE broken $(vX;\nT:\nLOAD Id) AS A, fAbs(1, 2) AS Broken\nFROM [orders.qvd] (qvd);\n"
    )
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert [(f["code"], f["line"]) for f in report["findings"]] == [("arity_mismatch", 3)]


def test_unbracketed_file_after_expansion_is_not_a_call(tmp_path):
    script = "T:\nLOAD * FROM $(vQvdRaw)DFMCA_FORMS.QVD (qvd);\n"
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert "unknown_function" not in codes(report)


def test_autogenerate_is_a_keyword_not_a_function(tmp_path):
    script = "T:\nLOAD 1 AS One\n    AUTOGENERATE(1);\nU:\nLOAD 2 AS Two AutoGenerate (5);\n"
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert "unknown_function" not in codes(report)


def test_arity_mismatch_is_an_error(tmp_path):
    script = "T:\nLOAD fAbs(1, 2) AS A FROM [orders.qvd] (qvd);\n"
    qvd(tmp_path)
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert codes(report) == ["arity_mismatch"]
    assert report["status"] == "errors"


def test_sql_body_is_not_linted(tmp_path):
    script = "T:\nSQL SELECT SUM(Amount) AS Total, COUNT(*) AS N FROM dbo.Orders;\n"
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert report["findings"] == []


def test_comments_and_strings_are_ignored(tmp_path):
    qvd(tmp_path)
    script = """\
// Num#(Amount) in a comment
/* Num#(Amount) in a block comment */
TRACE 'Num#(Amount) in a string';
"""
    report = lint_script(script, base_dir=tmp_path, reference=reference())
    assert report["findings"] == []


def test_missing_reference_runs_type_checks_only(tmp_path):
    qvd(tmp_path)
    report = lint_script(SCRIPT, base_dir=tmp_path, reference=None)
    assert codes(report) == ["redundant_type_interpretation"] * 3
    assert "reference" not in report


def test_missing_reference_is_never_ok(tmp_path):
    clean = "T:\nLOAD Left(a) AS x, Bogus(a) AS y INLINE [\na\n1\n];\n"
    without = lint_script(clean, base_dir=tmp_path, reference=None)
    assert without["status"] == "not_verified"
    assert without["findings"] == []
    assert lint_script(clean, base_dir=tmp_path, reference=reference())["status"] != "ok"


def test_unreadable_qvd_is_a_note_not_a_finding(tmp_path):
    (tmp_path / "orders.qvd").write_bytes(b"not a qvd")
    report = lint_script(
        "T:\nLOAD Num#(Amount) AS A FROM [orders.qvd] (qvd);\n",
        base_dir=tmp_path,
        reference=reference(),
    )
    assert report["findings"] == []
    assert report["notes"][0]["code"] == "qvd_unreadable"


def test_warn_only_downgrades_every_finding(tmp_path):
    qvd(tmp_path)
    report = lint_script(SCRIPT, base_dir=tmp_path, reference=reference(), warn_only=True)
    assert report["status"] == "warnings"
    assert report["counts"] == {"errors": 0, "warnings": 3}


def write_reference(tmp_path):
    from qlix.reference import build_payload, write_reference

    payload = build_payload(
        [
            {"name": "fAbs", "group": "NUM", "signature": "num fAbs (x)"},
            {
                "name": "Num#",
                "group": "NUMI",
                "signature": "dual Num# (text[, format_code[, decimal_sep[, thousands_sep]]])",
            },
        ],
        engine_version="12.2.0",
        synced_at="2026-12-09T00:00:00+00:00",
    )
    write_reference(tmp_path / "qlix-functions.json", payload)


def test_cli_exit_codes_and_default_reference(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    qvd(tmp_path)
    write_reference(tmp_path)
    script = tmp_path / "load.qvs"
    script.write_text(SCRIPT, encoding="utf-8")
    assert main(["script", "lint", str(script)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reference"]["functionCount"] == 2
    assert main(["script", "lint", str(script), "--warn-only"]) == 0
    capsys.readouterr()

    warning_only = tmp_path / "warn.qvs"
    warning_only.write_text(
        "T:\nLOAD Abs(Amount) AS A FROM [orders.qvd] (qvd);\n", encoding="utf-8"
    )
    assert main(["script", "lint", str(warning_only)]) == 0
    capsys.readouterr()
    assert main(["script", "lint", str(warning_only), "--strict"]) == 2
    capsys.readouterr()


def test_ref_fn_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_reference(tmp_path)
    assert main(["ref", "fn", "abs"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["found"] is False
    assert report["suggestions"][0]["name"] == "fAbs"
    assert main(["ref", "fn", "Num#"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["found"] is True
    assert report["signature"].startswith("dual Num#")


def test_cli_without_reference_reports_not_verified(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    script = tmp_path / "load.qvs"
    script.write_text("T:\nLOAD fAbs(a) AS x INLINE [\na\n1\n];\n", encoding="utf-8")
    assert main(["script", "lint", str(script)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "not_verified"
    assert report["referenceSource"] == "none"
    assert "reference" not in report
    assert main(["script", "lint", str(script), "--strict"]) == 2
    capsys.readouterr()
    assert main(["script", "lint", str(script), "--follow-includes", "--strict"]) == 2
    assert json.loads(capsys.readouterr().out)["scope"]["status"] == "not_verified"

    write_reference(tmp_path)
    assert main(["script", "lint", str(script), "--strict"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert report["referenceSource"] == "working_directory"


def test_ref_fn_without_reference_names_the_lookup(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    assert main(["ref", "fn", "Num#"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--ref" in error and "QLIX_FUNCTIONS" in error and "qlix ref sync" in error


def test_cli_rejects_missing_reference(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "load.qvs").write_text("T:\nLOAD 1 AS A;\n", encoding="utf-8")
    assert main(["script", "lint", "load.qvs", "--ref", "missing.json"]) == 1
    assert "Cannot read function reference" in json.loads(capsys.readouterr().err)["error"]


def test_type_does_not_leak_into_unresolved_source(tmp_path):
    qvd(tmp_path)
    script = """Base:
LOAD * FROM [orders.qvd] (qvd);
Other:
LOAD Num#(Amount) AS A FROM [lib://Raw/other.qvd] (qvd);
"""
    report = lint_script(script, base_dir=tmp_path)
    assert report["findings"] == []


def test_cli_lints_amounts_and_dates_using_an_explicit_library_binding(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    local = qvd(tmp_path, "local copy.qvd")
    uri = "lib://Finance Data/archive/orders.qvd"
    path = tmp_path / "load.qvs"
    path.write_text(SCRIPT.replace("[orders.qvd]", f"[{uri}]"), encoding="utf-8")
    args = ["script", "lint", str(path)]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["findings"] == []
    (note,) = report["notes"]
    assert note["code"] == "qvd_source_unverified" and note["line"] == 8
    assert note["requiredBinding"] == uri
    assert [item["function"] for item in note["interpretationCalls"]] == [
        "Num#",
        "Date#",
        "Num#",
        "Timestamp#",
        "Num#",
    ]
    assert report["qvdEvidence"]["missingBindings"][0]["interpretationCalls"] == 5
    assert report["qvdEvidence"]["missingBindings"][0]["uri"] == uri

    assert main([*args, "--qvd-source", f"{uri}={local}"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert codes(report) == ["redundant_type_interpretation"] * 3
    assert [finding["line"] for finding in report["findings"]] == [3, 4, 6]
    assert report["notes"] == []


def test_binding_is_exact_and_only_used_for_qvd_loads(tmp_path):
    local = qvd(tmp_path)
    bound = bind_qvd_sources([f"lib://Finance/orders.qvd={local}"])
    for from_clause in (
        "[lib://Other/orders.qvd] (qvd)",
        "[lib://Finance/$(vFile).qvd] (qvd)",
        "[lib://Finance/orders.qvd] (txt)",
    ):
        report = lint_script(
            f"LOAD Num#(Amount) FROM {from_clause};",
            base_dir=tmp_path,
            qvd_sources=bound,
        )
        assert report["findings"] == []


@pytest.mark.parametrize(
    "uri",
    [
        "orders.qvd",
        "lib://orders.qvd",
        "lib://X/../orders.qvd",
        "lib://X/*.qvd",
        "lib://X/$(vFile).qvd",
    ],
)
def test_bind_qvd_sources_refuses_nonliteral_uri(uri, tmp_path):
    local = qvd(tmp_path)
    with pytest.raises(ValueError, match="requires a literal"):
        bind_qvd_sources([f"{uri}={local}"])


def test_explicit_bindings_reject_duplicates_and_unavailable_headers(tmp_path):
    uri = "lib://Finance/orders.qvd"
    local = qvd(tmp_path)
    binding = f"{uri}={local}"
    with pytest.raises(ValueError, match="repeats"):
        bind_qvd_sources([binding, binding])
    with pytest.raises(ValueError, match="regular file"):
        bind_qvd_sources([f"{uri}={tmp_path / 'missing.qvd'}"])
    local.write_bytes(b"not a QVD")
    with pytest.raises(ValueError, match="terminator"):
        bind_qvd_sources([binding])


def test_type_lint_uses_exact_qlik_field_names(tmp_path):
    qvd(tmp_path)
    script = "LOAD Num#(amount), Num#([ Amount ]), Num#(Amount) FROM [orders.qvd] (qvd);"
    report = lint_script(script, base_dir=tmp_path)
    assert codes(report) == ["redundant_type_interpretation"]
    assert report["findings"][0]["column"] == script.index("Num#(Amount)") + 1


@pytest.mark.parametrize(
    "body",
    [
        "Base: LOAD Text(Amount) AS Amount FROM [orders.qvd] (qvd);",
        "Base: LOAD Num(Amount) & ' EUR' AS Amount FROM [orders.qvd] (qvd);",
        "Base: LOAD * FROM [orders.qvd] (qvd);\nRENAME FIELD Amount TO NewAmount;",
        "Other: LOAD * FROM [orders.qvd] (qvd);\nBase: LOAD * FROM [orders.qvd] (qvd);",
        "Base: LOAD * FROM [orders.qvd] (qvd);\nBase: LOAD '12' AS Amount AUTOGENERATE 1;",
        "QUALIFY *;\nBase: LOAD * FROM [orders.qvd] (qvd);",
    ],
)
def test_resident_does_not_inherit_ambiguous_types(tmp_path, body):
    qvd(tmp_path)
    report = lint_script(f"{body}\nLOAD Num#(Amount) RESIDENT Base;", base_dir=tmp_path)
    assert not report["findings"]


def test_preceding_load_does_not_use_bare_qvd_field_types(tmp_path):
    qvd(tmp_path)
    report = lint_script(
        "LOAD Num#(Amount)\nLOAD Text(Amount) AS Amount FROM [orders.qvd] (qvd);",
        base_dir=tmp_path,
    )
    assert not report["findings"]


def test_resident_uses_qvd_passthrough_alias_from_noconcatenate(tmp_path):
    qvd(tmp_path)
    report = lint_script(
        "Other: LOAD * FROM [orders.qvd] (qvd);\n"
        "Base: NoConcatenate LOAD Amount AS [Net Amount] FROM [orders.qvd] (qvd);\n"
        "LOAD Num#([Net Amount]) RESIDENT Base;",
        base_dir=tmp_path,
    )
    assert codes(report) == ["redundant_type_interpretation"]


def test_arity_and_type_are_not_inferred_through_macro_arguments(tmp_path):
    qvd(tmp_path)
    catalogue = Reference(
        engine_version="fixture",
        synced_at="now",
        functions=(*reference().functions, FunctionEntry("If", "CND", "dual If (cond, yes, no)")),
    )
    script = """SET vArguments = 1, 2, 3;
SET vOptions = '0.00';
LOAD If($(vArguments)) AS Choice,
     Num#(Amount, $(vOptions)) AS AmountNum,
     Num#(Amount) AS Wrong
FROM [orders.qvd] (qvd);
"""
    report = lint_script(script, base_dir=tmp_path, reference=catalogue)
    assert codes(report) == ["redundant_type_interpretation"]
    assert report["findings"][0]["line"] == 5


def test_subroutines_are_not_checked_against_builtin_arity(tmp_path):
    report = lint_script(
        "SUB fAbs(a, b)\nEND SUB;\nCALL fAbs(1, 2);\nLOAD fAbs(1, 2);",
        base_dir=tmp_path,
        reference=reference(),
    )
    assert codes(report) == ["arity_mismatch"]
    assert report["findings"][0]["line"] == 4


def test_cli_optional_include_scope_blocks_nested_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    modules = tmp_path / "modules"
    modules.mkdir()
    entrypoint = tmp_path / "load.qvs"
    entrypoint.write_text("INCLUDE [modules/one.qvs];\n", encoding="utf-8")
    (modules / "one.qvs").write_text("INCLUDE [two.qvs];\n", encoding="utf-8")
    (modules / "two.qvs").write_text(
        "// fixture\nLOAD Num#(Amount) AS A FROM [orders.qvd] (qvd);\n", encoding="utf-8"
    )
    qvd(modules)
    args = ["script", "lint", str(entrypoint)]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert "scope" not in report
    assert main([*args, "--follow-includes"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "not_verified"
    assert report["scope"] == {"status": "errors", "filesChecked": 3}
    child = report["includes"][1]
    assert child["file"].endswith("/modules/two.qvs")
    assert child["findings"][0]["line"] == 2


def test_cli_include_coverage_reports_unresolved_and_failed_includes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    write_reference(tmp_path)  # isolate include coverage from the missing-reference rule
    entrypoint = tmp_path / "load.qvs"
    args = ["script", "lint", str(entrypoint), "--follow-includes"]
    entrypoint.write_text("$(Must_Include=$(vPath));\n", encoding="utf-8")
    assert main([*args, "--strict"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["scope"] == {"status": "not_verified", "filesChecked": 1}
    assert report["includesNotVerified"] is True
    entrypoint.write_text("INCLUDE [missing.qvs];\n", encoding="utf-8")
    assert main(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["scope"]["status"] == "errors"
    assert report["lineageIssues"][0]["code"] == "missing_include"
    assert main([*args, "--warn-only"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"]["status"] == "warnings"


def test_cli_lints_qvd_prefix_only_with_explicit_header_binding(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    local = qvd(tmp_path)
    script = tmp_path / "load.qvs"
    script.write_text("LOAD Num#(Amount) FROM [$(vRoot)orders.qvd] (qvd);\n", encoding="utf-8")
    args = ["script", "lint", str(script), "--qvd-prefix", "vRoot=lib://Finance/archive/"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["notes"] == [
        {
            "code": "qvd_source_unverified",
            "line": 1,
            "requiredBinding": "lib://Finance/archive/orders.qvd",
            "interpretationCalls": [{"function": "Num#", "line": 1, "column": 6}],
        }
    ]
    assert not report["findings"]
    assert main([*args, "--qvd-source", f"lib://Finance/archive/orders.qvd={local}"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert codes(report) == ["redundant_type_interpretation"]
    assert report["qvdPrefixAssumptions"] == {"vRoot": "lib://Finance/archive/"}
    assert report["notes"] == [{"code": "qvd_prefix_assumed", "line": 1}]


@pytest.mark.parametrize(
    "value", ["$(VROOT)orders.qvd", "$(vRoot)../orders.qvd", "$(vRoot)$(vFile).qvd"]
)
def test_qvd_prefix_does_not_expand_other_or_complex_variables(tmp_path, value):
    header = bind_qvd_sources([f"lib://Finance/orders.qvd={qvd(tmp_path)}"])
    report = lint_script(
        f"LOAD Num#(Amount) FROM [{value}] (qvd);",
        base_dir=tmp_path,
        qvd_sources=header,
        qvd_prefixes={"vRoot": "lib://Finance/"},
    )
    assert report["findings"] == []
    note = {
        "code": "qvd_source_unverified",
        "line": 1,
        "interpretationCalls": [{"function": "Num#", "line": 1, "column": 6}],
    }
    if value.startswith("$(VROOT)"):
        note["requiredPrefix"] = "VROOT"
    assert report["notes"] == [note]


def test_required_qvd_evidence_fails_missing_and_unreadable_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    path = tmp_path / "load.qvs"
    path.write_text("LOAD Num(Amount) FROM orders.qvd (qvd);\n", encoding="utf-8")
    args = ["script", "lint", str(path)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["notes"][0]["code"] == "qvd_source_unverified"
    strict = [*args, "--require-qvd-evidence"]
    for present in (False, True):
        if present:
            (tmp_path / "orders.qvd").write_bytes(b"not a QVD")
        assert main(strict) == 2
        report = json.loads(capsys.readouterr().out)
        assert report["scope"]["status"] == "errors"
        assert codes(report) == ["qvd_evidence_missing"]
        assert report["findings"][0]["line"] == 1
    qvd(tmp_path)
    assert main(strict) == 0
    assert not json.loads(capsys.readouterr().out)["findings"]


def test_required_qvd_evidence_does_not_skip_unchecked_includes(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    script = tmp_path / "load.qvs"
    script.write_text("$(Must_Include=$(vPath));\n", encoding="utf-8")
    assert main(["script", "lint", str(script), "--require-qvd-evidence"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["scope"]["reason"] == "unchecked_includes"
    assert report["includesNotVerified"] is True


def test_preceding_load_requires_evidence_without_assigning_inner_types_to_outer_fields(tmp_path):
    text = "LOAD Num#(Amount)\nLOAD Text(Amount) AS Amount FROM [orders.qvd] (qvd);"
    report = lint_script(text, base_dir=tmp_path, require_qvd_evidence=True)
    assert codes(report) == ["qvd_evidence_missing"]
    qvd(tmp_path)
    report = lint_script(text, base_dir=tmp_path, require_qvd_evidence=True)
    assert not report["findings"]


def test_qvd_evidence_summary_deduplicates_bindings_and_groups_prefixes(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    script = tmp_path / "root.qvs"
    script.write_text(
        "LOAD Amount FROM [lib://Fixture/orders.qvd] (qvd);\nINCLUDE [child.qvs];\n",
        encoding="utf-8",
    )
    (tmp_path / "child.qvs").write_text(
        "LOAD Amount FROM [lib://Fixture/orders.qvd] (qvd);\n"
        "LOAD Amount FROM [$(vRoot)totals.qvd] (qvd);\n"
        "LOAD Amount FROM [$(vRoot)history.qvd] (qvd);\n"
        "LOAD Amount FROM [$(vRoot)$(vFile).qvd] (qvd);\n",
        encoding="utf-8",
    )
    assert main(["script", "lint", str(script), "--require-qvd-evidence"]) == 2
    evidence = json.loads(capsys.readouterr().out)["qvdEvidence"]
    assert evidence == {
        "missingBindings": [
            {
                "uri": "lib://Fixture/orders.qvd",
                "occurrences": 2,
                "firstLocation": {"file": str(script.resolve()), "line": 1},
            }
        ],
        "missingPrefixes": [
            {
                "variable": "vRoot",
                "occurrences": 2,
                "firstLocation": {"file": str((tmp_path / "child.qvs").resolve()), "line": 2},
            }
        ],
        "otherMissingOccurrences": 1,
    }


def test_qvd_evidence_identifies_direct_date_checks_on_complex_missing_sources(tmp_path, capsys):
    source = tmp_path / "load.qvs"
    source.write_text(
        "LOAD Date#([PrivateDate]), Num#(Round(PrivateAmount)), Num#($(vArgument)) \n"
        "FROM [$(vRoot)$(vFile).qvd] (qvd);\n",
        encoding="utf-8",
    )
    assert main(["script", "lint", str(source)]) == 0
    stdout = capsys.readouterr().out
    assert "Private" not in stdout
    report = json.loads(stdout)
    assert not report["findings"]
    assert report["notes"][0]["interpretationCalls"] == [
        {"function": "Date#", "line": 1, "column": 6}
    ]
    assert report["qvdEvidence"]["otherInterpretationCalls"] == 1


def test_preceding_load_keeps_exact_types_across_passthrough_aliases(tmp_path):
    qvd(tmp_path)
    report = lint_script(
        "LOAD Num#([Total]), Date#(Day)\n"
        "LOAD DISTINCT [Net Amount] AS [Total], Day\n"
        "LOAD Amount AS [Net Amount], OrderDate AS Day FROM [orders.qvd] (qvd);",
        base_dir=tmp_path,
    )
    assert codes(report) == ["redundant_type_interpretation"] * 2
    messages = [row["message"] for row in report["findings"]]
    assert "Total is already numeric" in messages[0]
    assert "Day is already date" in messages[1]


@pytest.mark.parametrize(
    "projection",
    [
        "Text(Amount) AS Amount",
        "*, Text(Amount) AS Amount",
        "Amount, $(vFields)",
        "Amount, Customer AS Amount",
    ],
)
def test_preceding_load_discards_ambiguous_types(projection, tmp_path):
    qvd(tmp_path)
    report = lint_script(
        f"LOAD Num#(Amount)\nLOAD {projection} FROM [orders.qvd] (qvd);",
        base_dir=tmp_path,
    )
    assert not report["findings"]


def test_preceding_load_prioritizes_direct_date_checks_in_the_inner_load(tmp_path):
    qvd(tmp_path)
    script = "LOAD Date#(Day)\nLOAD Date#(OrderDate) AS Day FROM [lib://Fixture/orders.qvd] (qvd);"
    missing = lint_script(script, base_dir=tmp_path)
    assert missing["notes"][0]["interpretationCalls"] == [
        {"function": "Date#", "line": 2, "column": 6}
    ]
    bindings = bind_qvd_sources([f"lib://Fixture/orders.qvd={tmp_path / 'orders.qvd'}"])
    report = lint_script(script, base_dir=tmp_path, qvd_sources=bindings)
    assert codes(report) == ["redundant_type_interpretation"]
    assert report["findings"][0]["line"] == 2
