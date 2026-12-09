import json

import pytest

from qlix.cli import main
from qlix.qvd_header import QvdHeaderError, parse_qvd_header, read_qvd_header, read_qvd_schema


def header(fields: list[tuple[str, str, list[str]]]) -> bytes:
    body = "".join(
        "<QvdFieldHeader>"
        f"<FieldName>{name}</FieldName>"
        f"<NumberFormat><Type>{number_format}</Type></NumberFormat>"
        f"<Tags>{''.join(f'<String>{tag}</String>' for tag in tags)}</Tags>"
        "</QvdFieldHeader>"
        for name, number_format, tags in fields
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<QvdTableHeader><TableName>Orders</TableName><NoOfRecords>42</NoOfRecords>"
        f"<Fields>{body}</Fields></QvdTableHeader>"
    ).encode()


def test_types_come_from_tags_before_number_format():
    parsed = parse_qvd_header(
        header(
            [
                ("Amount", "INTEGER", ["$numeric", "$integer"]),
                ("OrderDate", "DATE", ["$numeric", "$date"]),
                ("EventTime", "TIMESTAMP", ["$numeric", "$timestamp"]),
                ("Customer", "ASCII", ["$text", "$ascii"]),
                ("Untyped", "UNKNOWN", []),
                ("TaglessDate", "DATE", ["$numeric"]),
            ]
        )
        + b"\r\n\x00binary"
    )
    assert parsed.table_name == "Orders"
    assert parsed.records == 42
    assert parsed.field_type("Amount") == "numeric"
    assert parsed.field_type("amount") is None
    assert parsed.field_type("OrderDate") == "date"
    assert parsed.field_type("EventTime") == "timestamp"
    assert parsed.field_type("Customer") == "text"
    assert parsed.field_type("Untyped") == "unknown"
    assert parsed.field_type("TaglessDate") == "date"
    assert parsed.field_type("Missing") is None


def test_reads_only_the_header_and_accepts_lf_terminator(tmp_path):
    path = tmp_path / "data.qvd"
    path.write_bytes(header([("Amount", "REAL", ["$numeric"])]) + b"\n\x00" + b"\x00" * 1024)
    parsed = read_qvd_header(path)
    assert parsed.fields[0].type == "numeric"


def test_missing_terminator_is_an_error():
    with pytest.raises(QvdHeaderError):
        parse_qvd_header(b"<QvdTableHeader><Fields>")


def test_invalid_xml_is_an_error():
    with pytest.raises(QvdHeaderError):
        parse_qvd_header(b"<QvdTableHeader><Fields></QvdTableHeader>\r\n\x00")


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(QvdHeaderError):
        read_qvd_header(tmp_path / "missing.qvd")


def test_xml_entities_are_rejected():
    with pytest.raises(QvdHeaderError, match="DTD"):
        parse_qvd_header(
            b'<!DOCTYPE QvdTableHeader [<!ENTITY x "Amount">]><QvdTableHeader/>\r\n\x00'
        )


def test_qvd_header_distinguishes_case_and_rejects_duplicate_exact_names():
    fields = [("Amount", "INTEGER", []), ("amount", "ASCII", [])]
    qvd = parse_qvd_header(header(fields) + b"\x00")
    assert qvd.field_type("Amount") == "numeric"
    assert qvd.field_type("amount") == "text"
    with pytest.raises(QvdHeaderError, match="duplicate"):
        parse_qvd_header(header([*fields, fields[0]]) + b"\x00")


def test_conflicting_numeric_and_text_tags_do_not_establish_a_type():
    qvd = parse_qvd_header(header([("Amount", "DATE", ["$text", "$numeric"])]) + b"\x00")
    assert qvd.field_type("Amount") == "unknown"


def test_schema_export_and_lint_without_the_source_qvd(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    qvd_file = tmp_path / "private-local.qvd"
    qvd_file.write_bytes(
        header([("Amount", "INTEGER", []), ("Bill Date", "DATE", [])])
        + b"\r\n\x00private binary data"
    )
    assert main(["qvd", "schema", str(qvd_file), "-o", "schema.json"]) == 0
    assert json.loads(capsys.readouterr().out)["fieldCount"] == 2
    schema = tmp_path / "schema.json"
    assert schema.stat().st_mode & 0o777 == 0o600
    original = schema.read_bytes()
    assert b"private" not in original and b"Orders" not in original and b"records" not in original
    assert main(["qvd", "schema", str(qvd_file), "-o", "schema.json"]) == 1
    assert schema.read_bytes() == original
    capsys.readouterr()

    qvd_file.unlink()  # Only the test's own fixture; replay must not require this file.
    script = tmp_path / "load.qvs"
    script.write_text(
        "LOAD Num#(Amount), Date#([Bill Date]) FROM [lib://Fixture/orders.qvd] (qvd);\n",
        encoding="utf-8",
    )
    assert (
        main(
            ["script", "lint", str(script), "--qvd-source", "lib://Fixture/orders.qvd=schema.json"]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert [item["code"] for item in report["findings"]] == ["redundant_type_interpretation"] * 2


@pytest.mark.parametrize(
    "fields",
    [
        [],
        [{"name": "A", "type": "bogus"}],
        [{"name": "A", "type": "numeric"}, {"name": "A", "type": "text"}],
        [{"name": "A", "type": "date", "values": []}],
        [{"name": True, "type": "numeric"}],
    ],
)
def test_qvd_schema_rejects_malformed_or_ambiguous_evidence(tmp_path, fields):
    file = tmp_path / "schema.json"
    file.write_text(json.dumps({"kind": "qlix/qvd-schema", "schemaVersion": 1, "fields": fields}))
    with pytest.raises(QvdHeaderError):
        read_qvd_schema(file)


def test_qvd_schema_rejects_duplicate_json_keys(tmp_path):
    file = tmp_path / "schema.json"
    file.write_text(
        '{"kind":"qlix/qvd-schema","schemaVersion":2,"schemaVersion":1,"fields":[]}',
        encoding="utf-8",
    )
    with pytest.raises(QvdHeaderError, match="strict UTF-8 JSON"):
        read_qvd_schema(file)
