import io
import json
import subprocess
import sys

from qlix.mcp import Context, handle_request, serve
from qlix.reference import build_payload, write_reference


def reference_file(tmp_path):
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
    path = tmp_path / "qlix-functions.json"
    write_reference(path, payload)
    return path


def qvd_file(tmp_path):
    path = tmp_path / "orders.qvd"
    path.write_bytes(
        (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b"<QvdTableHeader><TableName>Orders</TableName><NoOfRecords>42</NoOfRecords><Fields>"
            b"<QvdFieldHeader><FieldName>Amount</FieldName>"
            b"<NumberFormat><Type>INTEGER</Type></NumberFormat>"
            b"<Tags><String>$numeric</String></Tags></QvdFieldHeader>"
            b"</Fields></QvdTableHeader>"
        )
        + b"\r\n\x00"
        + b"binary"
    )
    return path


def call(tool, arguments, context):
    return handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        context,
    )


def payload(response):
    assert response is not None
    return json.loads(response["result"]["content"][0]["text"])


def test_initialize_and_tools_list():
    response = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        Context(),
    )
    assert response["result"]["protocolVersion"] == "2025-06-18"
    assert response["result"]["capabilities"]["tools"] == {"listChanged": False}
    response = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, Context())
    assert [tool["name"] for tool in response["result"]["tools"]] == [
        "ref_fn",
        "script_lint",
        "script_check",
        "qvd_schema",
    ]


def test_ref_fn_tool_finds_and_suggests(tmp_path):
    context = Context(ref=reference_file(tmp_path))
    assert payload(call("ref_fn", {"name": "Num#"}, context))["found"] is True
    missing = payload(call("ref_fn", {"name": "abs"}, context))
    assert missing["found"] is False
    assert missing["suggestions"][0]["name"] == "fAbs"


def test_qvd_schema_tool(tmp_path):
    context = Context()
    result = payload(call("qvd_schema", {"file": str(qvd_file(tmp_path))}, context))
    assert result["tableName"] == "Orders"
    assert result["records"] == 42
    assert result["fields"] == [{"name": "Amount", "type": "numeric"}]


def test_script_lint_tool(tmp_path):
    context = Context(ref=reference_file(tmp_path))
    qvd_file(tmp_path)
    script = tmp_path / "load.qvs"
    script.write_text("T:\nLOAD Num#(Amount) AS A FROM [orders.qvd] (qvd);\n", encoding="utf-8")
    result = payload(call("script_lint", {"file": str(script)}, context))
    assert result["status"] == "errors"
    assert result["findings"][0]["code"] == "redundant_type_interpretation"


def test_script_check_tool_uses_the_broker(tmp_path, monkeypatch):
    script = tmp_path / "load.qvs"
    script.write_text("T:\nLOAD 1 AS A;\n", encoding="utf-8")
    seen = {}

    def fake_ask(connection, **request):
        seen.update(request)
        seen["connection"] = connection
        return {"valid": True, "errorCount": 0, "scriptSha256": "x"}

    monkeypatch.setattr("qlix.mcp.broker.ask", fake_ask)
    result = payload(
        call(
            "script_check",
            {
                "file": str(script),
                "anchor_app": "00000000-0000-0000-0000-000000000001",
                "seed_zero": ["vMissing"],
            },
            Context(connection="test"),
        )
    )
    assert result["valid"] is True
    assert seen["connection"] == "test"
    assert seen["op"] == "check_script"
    assert seen["seed_zero"] == ["vMissing"]
    assert seen["anchor"] == "00000000-0000-0000-0000-000000000001"


def test_missing_file_is_a_tool_error(tmp_path):
    response = call("script_lint", {"file": str(tmp_path / "missing.qvs")}, Context())
    assert response["result"]["isError"] is True
    assert "Cannot read script" in payload(response)["error"]


def test_unknown_tool_and_method_are_protocol_errors():
    unknown_tool = call("nope", {}, Context())
    assert unknown_tool["error"]["code"] == -32602
    unknown_method = handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, Context()
    )
    assert unknown_method["error"]["code"] == -32601


def test_notifications_get_no_response():
    assert (
        handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}, Context()) is None
    )


def test_serve_handles_notifications_and_parse_errors():
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                "{not json",
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()
    serve(stdin, stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["result"] == {}
    assert lines[1]["error"]["code"] == -32700
    assert len(lines) == 2


def test_cli_mcp_subprocess_speaks_the_protocol(tmp_path):
    reference_file(tmp_path)
    requests = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
    )
    completed = subprocess.run(
        [sys.executable, "-m", "qlix.cli", "mcp", "--ref", "qlix-functions.json"],
        input=requests + "\n",
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert completed.returncode == 0
    lines = [json.loads(line) for line in completed.stdout.splitlines()]
    assert lines[0]["result"]["serverInfo"]["name"] == "qlix"
    assert [tool["name"] for tool in lines[1]["result"]["tools"]] == [
        "ref_fn",
        "script_lint",
        "script_check",
        "qvd_schema",
    ]


def test_live_check_requires_operator_configured_broker():
    blocked = call("script_check", {"file": "load.qvs"}, Context())
    assert blocked["result"]["isError"] is True
    assert "disabled" in payload(blocked)["error"]
    override = call("script_check", {"file": "load.qvs", "connection": "other"}, Context())
    assert override["error"]["code"] == -32602
