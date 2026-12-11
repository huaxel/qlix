import io
import json
import subprocess
import sys

import pytest

import qlix.mcp
from qlix.mcp import Context, handle_request, serve
from qlix.reference import build_payload, write_reference

SCOPE_REFUSAL = "script_check requires an existing script inside --script-root."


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


def scripts_dir(tmp_path):
    root = tmp_path / "scripts"
    root.mkdir()
    return root


def forbidden(*args, **kwargs):
    raise AssertionError("a refused script_check reached file data or the broker")


def stub_forbidden_sources(monkeypatch):
    monkeypatch.setattr("qlix.mcp._read_script", forbidden)
    monkeypatch.setattr("qlix.mcp.broker.ask", forbidden)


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
    assert result["referenceSource"] == "argument"


def test_script_lint_tool_without_reference_is_not_verified(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    script = tmp_path / "load.qvs"
    script.write_text("T:\nLOAD Left(a) AS x INLINE [\na\n1\n];\n", encoding="utf-8")
    result = payload(call("script_lint", {"file": str(script)}, Context()))
    assert result["status"] == "not_verified"
    assert result["referenceSource"] == "none"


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
                "file": "load.qvs",
                "anchor_app": "00000000-0000-0000-0000-000000000001",
                "seed_zero": ["vMissing"],
            },
            Context(connection="test", script_root=tmp_path.resolve()),
        )
    )
    assert result["valid"] is True
    assert seen["connection"] == "test"
    assert seen["op"] == "check_script"
    assert seen["text"] == "T:\nLOAD 1 AS A;\n"
    assert seen["seed_zero"] == ["vMissing"]
    assert seen["anchor"] == "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize("spelling", ["relative", "absolute", "in-root symlink"])
def test_script_check_forwards_an_in_root_script(tmp_path, monkeypatch, spelling):
    root = scripts_dir(tmp_path)
    text = "T:\nLOAD 2 AS B;\n"
    script = root / "load.qvs"
    script.write_text(text, encoding="utf-8")
    (root / "alias.qvs").symlink_to(script)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    requested = {
        "relative": "load.qvs",
        "absolute": str(script),
        "in-root symlink": "alias.qvs",
    }[spelling]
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
                "file": requested,
                "anchor_app": "00000000-0000-0000-0000-000000000001",
                "seed_zero": ["vMissing"],
            },
            Context(connection="test", script_root=root.resolve()),
        )
    )
    assert result["valid"] is True
    assert seen == {
        "connection": "test",
        "op": "check_script",
        "text": text,
        "anchor": "00000000-0000-0000-0000-000000000001",
        "seed_zero": ["vMissing"],
    }


@pytest.mark.parametrize(
    "kind",
    ["no root", "sibling prefix", "absolute outside", "outside symlink", "missing"],
)
def test_script_check_refuses_a_script_outside_the_root(tmp_path, monkeypatch, kind):
    root = scripts_dir(tmp_path)
    (root / "load.qvs").write_text("T:\nLOAD 1 AS A;\n", encoding="utf-8")
    marker = "SYNTHETIC-BODY-MARKER"
    sibling = tmp_path / "scripts-other"
    sibling.mkdir()
    outside = sibling / "other.qvs"
    outside.write_text(marker, encoding="utf-8")
    if kind == "outside symlink":
        (root / "link.qvs").symlink_to(outside)
    stub_forbidden_sources(monkeypatch)
    context = Context(connection="test", script_root=root.resolve())
    if kind == "no root":
        context = Context(connection="test")
        argument = str(root / "load.qvs")
    elif kind == "sibling prefix":
        argument = "../scripts-other/other.qvs"
    elif kind == "absolute outside":
        argument = str(outside)
    elif kind == "outside symlink":
        argument = "link.qvs"
    else:
        argument = "missing.qvs"
    response = call("script_check", {"file": argument}, context)
    assert response["result"]["isError"] is True
    error = payload(response)["error"]
    if kind == "no root":
        assert "disabled" in error
        assert "--script-root" in error
    else:
        assert error == SCOPE_REFUSAL
    assert marker not in error
    assert str(tmp_path) not in error
    assert "scripts-other" not in error


def test_script_check_refuses_a_non_regular_in_root_candidate(tmp_path, monkeypatch):
    root = scripts_dir(tmp_path)
    (root / "nested").mkdir()
    asked = []
    monkeypatch.setattr("qlix.mcp.broker.ask", lambda *args, **kwargs: asked.append(kwargs))
    response = call(
        "script_check",
        {"file": "nested"},
        Context(connection="test", script_root=root.resolve()),
    )
    assert response["result"]["isError"] is True
    assert "expected a regular file" in payload(response)["error"]
    assert asked == []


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
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert handle_request(notification, Context()) is None
    assert handle_request({**notification, "params": {}}, Context()) is None
    assert handle_request({**notification, "params": []}, Context()) is None


def test_notifications_never_run_a_tool(monkeypatch):
    calls = []

    def dispatches(arguments, context):
        calls.append((arguments, context))
        raise AssertionError("a notification reached the ref_fn tool")

    monkeypatch.setitem(qlix.mcp._TOOLS, "ref_fn", dispatches)
    notification = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": "ref_fn", "arguments": {"name": "fAbs"}},
    }
    assert handle_request(notification, Context()) is None
    assert calls == []


def test_invalid_envelopes_are_protocol_errors_not_notifications():
    missing_method = handle_request({"jsonrpc": "2.0", "id": 1}, Context())
    assert missing_method is not None
    assert missing_method["error"]["code"] == -32600
    assert missing_method["id"] == 1
    anonymous = handle_request({"jsonrpc": "2.0"}, Context())
    assert anonymous is not None
    assert anonymous["error"]["code"] == -32600
    assert anonymous["id"] is None
    bad_version = handle_request({"jsonrpc": "1.0", "method": "ping"}, Context())
    assert bad_version is not None
    assert bad_version["error"]["code"] == -32600


def test_requests_with_positional_params_keep_their_id():
    response = handle_request(
        {"jsonrpc": "2.0", "id": 0, "method": "ping", "params": []}, Context()
    )
    assert response is not None
    assert response["id"] == 0
    assert response["error"]["code"] == -32602


def test_serve_handles_notifications_and_parse_errors():
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": []}),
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


def test_serve_canonicalizes_the_script_root_and_forwards_one_script(tmp_path, monkeypatch):
    operator_root = scripts_dir(tmp_path)
    text = "T:\nLOAD 4 AS D;\n"
    approved = operator_root / "approved.qvs"
    approved.write_text(text, encoding="utf-8")
    alias = tmp_path / "operator-root"
    alias.symlink_to(operator_root, target_is_directory=True)
    assert alias.resolve() == operator_root.resolve()
    assert str(alias) != str(alias.resolve())

    roots = {}

    def spy(request, context):
        roots["script_root"] = context.script_root
        return handle_request(request, context)

    monkeypatch.setattr("qlix.mcp.handle_request", spy)
    forwarded = []

    def fake_ask(connection, **request):
        forwarded.append({"connection": connection, **request})
        return {"valid": True, "errorCount": 0, "scriptSha256": "x"}

    monkeypatch.setattr("qlix.mcp.broker.ask", fake_ask)
    stdin = io.StringIO(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "script_check", "arguments": {"file": str(approved)}},
            }
        )
        + "\n"
    )
    stdout = io.StringIO()
    serve(stdin, stdout, connection="test", script_root=alias)

    assert roots["script_root"] == operator_root.resolve()
    assert forwarded == [
        {
            "connection": "test",
            "op": "check_script",
            "text": text,
            "anchor": None,
            "seed_zero": [],
        }
    ]
    assert payload(json.loads(stdout.getvalue()))["valid"] is True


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
    for field in ("connection", "script_root"):
        override = call("script_check", {"file": "load.qvs", field: "other"}, Context())
        assert override["error"]["code"] == -32602


def run_mcp(arguments, cwd):
    return subprocess.run(
        [sys.executable, "-m", "qlix.cli", "mcp", *arguments],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n",
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
    )


def test_cli_mcp_starts_with_both_live_flags(tmp_path):
    scripts_dir(tmp_path)
    completed = run_mcp(["--connection", "test", "--script-root", "scripts"], tmp_path)
    assert completed.returncode == 0
    assert completed.stderr == ""
    assert [json.loads(line) for line in completed.stdout.splitlines()] == [
        {"jsonrpc": "2.0", "id": 1, "result": {}}
    ]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["--connection", "test"], "needs both --connection NAME and --script-root DIR"),
        (["--script-root", "scripts"], "needs both --connection NAME and --script-root DIR"),
        (["--script-root", ""], "use --script-root . to select the current directory"),
        (["--script-root", "   "], "use --script-root . to select the current directory"),
        (
            ["--connection", "test", "--script-root", ""],
            "use --script-root . to select the current directory",
        ),
        (
            ["--connection", "test", "--script-root", "   "],
            "use --script-root . to select the current directory",
        ),
        (
            ["--connection", "test", "--script-root", "missing"],
            "Cannot use --script-root missing",
        ),
        (
            ["--connection", "test", "--script-root", "scripts/load.qvs"],
            "is not a directory",
        ),
        (["--connection", "bad name", "--script-root", "scripts"], "Invalid --connection name"),
    ],
)
def test_cli_mcp_refuses_an_unusable_live_scope(tmp_path, arguments, expected):
    (scripts_dir(tmp_path) / "load.qvs").write_text("T:\nLOAD 1 AS A;\n", encoding="utf-8")
    completed = run_mcp(arguments, tmp_path)
    assert completed.returncode == 1
    assert completed.stdout == ""
    error = json.loads(completed.stderr)["error"]
    assert expected in error
