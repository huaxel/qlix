"""Property tests for the offline QVS analyzer's scanner invariants."""

import json

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from qlix.script_lineage import _mask, _unclosed_delimiter, analyze_path

SETTINGS = settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)

FRAGMENTS = st.sampled_from(
    [
        "SET vRoot = lib://Data;",
        "LET vCutoff = YearStart(Today());",
        "T:\nLOAD 1 as X FROM [lib://a/one.qvd] (qvd);",
        "T:\nNoConcatenate LOAD 2 as X FROM [lib://a/two.qvd] (qvd);",
        "U:\nLOAD X RESIDENT T;",
        "STORE T INTO [lib://out/t.qvd] (qvd);",
        "INCLUDE [setup.qvs];",
        "$(Include=setup.qvs);",
        "// a comment with 'quotes' and [brackets]",
        "/* block comment ; with 'quote */",
        "Trace l'indice est illisible. Reload abandonné.;",
        "IF $(vFlag) = 1 THEN\n    LET vInner = 1;\nEND IF",
        "MAPPING LOAD * INLINE [\n    Code, Label\n    A, Alpha\n];",
        "Detail:\nSQL SELECT * FROM dbo.Detail;",
        "DROP FIELD X FROM T;",
        "SQLLoad:\nLOAD 'a;b' as Text, '' as Empty FROM [lib://a/three.csv] (txt);",
    ]
)

PROGRAMS = st.lists(FRAGMENTS, max_size=10).map("\n".join)

ARBITRARY_TEXT = st.text(alphabet=st.characters(blacklist_categories=["Cs"]), max_size=400).filter(
    lambda value: "\x00" not in value
)


def analyze(tmp_path, source):
    path = tmp_path / "script.qvs"
    path.write_text(source, encoding="utf-8")
    return analyze_path(path)


@SETTINGS
@given(ARBITRARY_TEXT)
def test_mask_preserves_offsets_newlines_and_never_invents_characters(text):
    masked = _mask(text)
    assert len(masked) == len(text)
    assert masked.count("\n") == text.count("\n")
    assert all(
        original == blank or blank == " " for original, blank in zip(text, masked, strict=True)
    )


@SETTINGS
@given(ARBITRARY_TEXT)
def test_mask_is_idempotent(text):
    once = _mask(text)
    assert _mask(once) == once


@SETTINGS
@given(PROGRAMS)
def test_reports_are_deterministic(tmp_path, program):
    first = analyze(tmp_path, program)
    second = analyze(tmp_path, program)
    assert json.dumps(first) == json.dumps(second)


@SETTINGS
@given(PROGRAMS)
def test_every_reported_line_exists(tmp_path, program):
    report = analyze(tmp_path, program)
    last_line = program.count("\n") + 1
    entries = (
        report["tables"]
        + report["inputs"]
        + report["outputs"]
        + report["includes"]
        + report["issues"]
        + report["unresolved"]
        + report["variables"]["declared"]
        + report["variables"]["undeclared"]
    )
    assert all(1 <= entry["line"] <= last_line for entry in entries)


@SETTINGS
@given(PROGRAMS)
def test_trailing_comment_changes_nothing(tmp_path, program):
    base = analyze(tmp_path, program)
    commented = analyze(tmp_path, program + "\n// trailing note with 'quotes'\n")
    for key in ("tables", "inputs", "outputs", "includes", "unresolved", "issues", "status"):
        assert commented[key] == base[key]


@SETTINGS
@given(PROGRAMS)
def test_status_agrees_with_its_own_evidence(tmp_path, program):
    report = analyze(tmp_path, program)
    if report["status"] == "ok":
        assert report["issues"] == [] and report["unresolved"] == []
    if report["status"] == "issues":
        assert report["issues"]
    if report["status"] == "unresolved":
        assert report["unresolved"] and not report["issues"]


@SETTINGS
@given(PROGRAMS)
def test_tokens_are_never_empty_placeholders(tmp_path, program):
    report = analyze(tmp_path, program)
    for item in report["inputs"] + report["outputs"] + report["includes"]:
        target = item["target"]
        assert target and target.strip() == target
        assert target != "$"
    for entry in report["tables"]:
        assert entry["name"] and entry["name"] == entry["name"].strip()


@SETTINGS
@given(ARBITRARY_TEXT)
def test_arbitrary_text_never_crashes_or_silently_drops_a_delimiter_problem(tmp_path, text):
    report = analyze(tmp_path, text)
    unclosed = _unclosed_delimiter(text)
    codes = {issue["code"] for issue in report["issues"]}
    assert ("unclosed_delimiter" in codes) == (unclosed is not None)


MESSY = st.lists(
    st.one_of(
        FRAGMENTS, st.sampled_from(["'", '"', "[", "]", "//", "/*", "*/", ";", "$(", ")", ",", ":"])
    ),
    max_size=14,
).map("\n".join)


@SETTINGS
@given(MESSY)
def test_fragmented_and_mutated_scripts_stay_coherent(tmp_path, messy):
    report = analyze(tmp_path, messy)
    last_line = messy.count("\n") + 1
    assert report["schemaVersion"] == 1
    assert report["status"] in {"ok", "issues", "unresolved"}
    for item in report["inputs"] + report["outputs"] + report["includes"]:
        assert item["target"] and item["target"].strip() == item["target"]
        assert 1 <= item["line"] <= last_line
    for issue in report["issues"]:
        assert 1 <= issue["line"] <= last_line
    if report["status"] == "ok":
        assert report["issues"] == [] and report["unresolved"] == []


@SETTINGS
@given(MESSY)
def test_delimiter_diagnosis_matches_the_masked_result(tmp_path, messy):
    report = analyze(tmp_path, messy)
    codes = {issue["code"] for issue in report["issues"]}
    assert ("unclosed_delimiter" in codes) == (_unclosed_delimiter(messy) is not None)
    if "unclosed_delimiter" in codes:
        assert report["status"] == "issues"


CHARACTER_SOUP = st.text(
    alphabet=st.sampled_from(
        list("T:LOAD RESIDENT STORE INTO INCLUDE SET LET FROM SELECT SQL ")
        + list("[]'\"/*;$(),.\n\t0123abc")
    ),
    max_size=200,
)


@SETTINGS
@given(CHARACTER_SOUP)
def test_character_soup_never_crashes_and_keeps_lines_in_range(tmp_path, soup):
    report = analyze(tmp_path, soup)
    last_line = soup.count("\n") + 1
    entries = (
        report["tables"]
        + report["inputs"]
        + report["outputs"]
        + report["includes"]
        + report["issues"]
        + report["unresolved"]
    )
    assert all(1 <= entry["line"] <= last_line for entry in entries)
    expected = "issues" if report["issues"] else ("unresolved" if report["unresolved"] else "ok")
    assert report["status"] == expected
