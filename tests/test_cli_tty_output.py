import json
import sys

import pytest

from qlix import broker
from qlix.cli import main
from qlix.reference import build_payload, write_reference


def _write_ref(tmp_path):
    payload = build_payload(
        [
            {
                "name": "Date#",
                "group": "DATE",
                "signature": "dual Date# (text[, format])",
            },
            {
                "name": "Date",
                "group": "DATE",
                "signature": "dual Date (number[, format])",
            },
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


def test_ref_fn_tty_vs_piped_and_json_flag(tmp_path, monkeypatch, capsys):
    ref = _write_ref(tmp_path)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    # Piped stdout keeps JSON.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["ref", "fn", "Date#", "--ref", str(ref)]) == 0
    piped = json.loads(capsys.readouterr().out)
    assert piped["found"] is True
    assert piped["name"] == "Date#"

    # Interactive TTY prints readable output with ANSI styling when color is enabled.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["ref", "fn", "Date#", "--ref", str(ref)]) == 0
    tty_colored = capsys.readouterr().out
    assert "Date#" in tty_colored
    assert "[DATE]" in tty_colored
    assert "dual Date# (text[, format])" in tty_colored
    assert "\x1b[" in tty_colored

    # Explicit --json forces JSON even on a TTY.
    assert main(["ref", "fn", "Date#", "--ref", str(ref), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == piped

    # Not-found lookup suggests nearest functions on TTY and keeps exit code 0.
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["ref", "fn", "Dat#", "--ref", str(ref)]) == 0
    not_found = capsys.readouterr().out
    assert "not found: Dat#" in not_found
    assert "did you mean:" in not_found
    assert "Date#" in not_found
    assert "\x1b" not in not_found


@pytest.mark.parametrize(
    ("env", "expect_ansi"),
    [
        ({"NO_COLOR": "1", "TERM": "xterm-256color"}, False),
        ({"NO_COLOR": "", "TERM": "xterm-256color"}, True),
        ({"TERM": "dumb"}, False),
    ],
)
def test_no_color_and_term_dumb(tmp_path, monkeypatch, capsys, env, expect_ansi):
    ref = _write_ref(tmp_path)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    assert main(["ref", "fn", "Date#", "--ref", str(ref)]) == 0
    out = capsys.readouterr().out
    assert ("\x1b[" in out) is expect_ansi


def test_script_lint_tty_summary_findings_and_exit_codes(tmp_path, monkeypatch, capsys):
    ref = _write_ref(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    clean = tmp_path / "clean.qvs"
    clean.write_text(
        "Orders:\nLOAD Date#(OrderDate, 'YYYY-MM-DD') AS OrderDate INLINE [OrderDate\n2026-01-01\n];\n",
        encoding="utf-8",
    )

    # With reference -> ok
    assert main(["script", "lint", str(clean), "--ref", str(ref)]) == 0
    ok_out = capsys.readouterr().out
    assert "ok: 0 errors, 0 warnings (1 file; reference: 3 functions (argument))" in ok_out
    assert "\x1b" not in ok_out

    # Without reference -> not_verified (and --strict still exits 2)
    ref.unlink()
    assert main(["script", "lint", str(clean)]) == 0
    unverified_out = capsys.readouterr().out
    assert "not_verified: 0 errors, 0 warnings" in unverified_out
    assert "no function reference" in unverified_out
    assert main(["script", "lint", str(clean), "--strict"]) == 2
    capsys.readouterr()

    # With error finding (too many arguments) -> exits 2 on TTY and with --json
    ref = _write_ref(tmp_path)
    broken = tmp_path / "broken\x1b[31m.qvs"
    broken.write_text(
        "Orders:\nLOAD Date#(A, B, C) AS X INLINE [A, B, C\n1, 2, 3\n];\n", encoding="utf-8"
    )
    assert main(["script", "lint", str(broken), "--ref", str(ref)]) == 2
    err_out = capsys.readouterr().out
    assert "broken\\x1b[31m.qvs:2:" in err_out
    assert "error [arity_mismatch]" in err_out
    assert "errors: 1 error, 0 warnings" in err_out
    assert "\x1b" not in err_out

    # Explicit --json returns JSON report and same exit code 2.
    assert main(["script", "lint", str(broken), "--ref", str(ref), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "errors"
    assert report["referenceSource"] == "argument"


def test_script_lint_tty_includes_and_qvd_evidence_note(tmp_path, monkeypatch, capsys):
    ref = _write_ref(tmp_path)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    inc = tmp_path / "child.qvs"
    inc.write_text(
        "Sales:\nLOAD Date#(OrderDate, 'YYYY-MM-DD') AS OrderDate FROM [lib://Data/sales.qvd] (qvd);\n",
        encoding="utf-8",
    )
    entry = tmp_path / "main.qvs"
    entry.write_text("$(Must_Include=child.qvs);\n", encoding="utf-8")

    assert main(["script", "lint", str(entry), "--follow-includes", "--ref", str(ref)]) == 0
    out = capsys.readouterr().out
    assert "not_verified: 0 errors, 0 warnings (2 files; reference: 3 functions (argument))" in out
    assert "unverified QVD source" in out


def test_script_lint_and_ref_fn_json_flag_keeps_json_errors_on_tty(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    assert main(["script", "lint", "missing.qvs", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "No such file or directory" in json.loads(captured.err)["error"]

    assert main(["ref", "fn", "Date#", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "qlix-functions.json" in json.loads(captured.err)["error"]


def test_setup_show_tty_vs_piped_and_json_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("QLIK_CONNECTION", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    config = tmp_path / "qlix"
    config.mkdir()
    (config / "config.toml").write_text(
        '[direct.work]\nengine_url = "wss://private.invalid:4747"\ncert_dir = "/private"\n'
        'user_directory = "dir"\nuser_id = "user"\n',
        encoding="utf-8",
    )
    app_id = "00000000-0000-4000-8000-000000000001"
    assert main(["setup", "--profile", "work"]) == 0
    assert main(["use", app_id]) == 0
    capsys.readouterr()

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["setup", "--show"]) == 0
    tty_out = capsys.readouterr().out
    assert "default connection: work (PEM profile; source: setup)" in tty_out
    assert f"remembered app:     {app_id}" in tty_out
    assert "\x1b" not in tty_out

    assert main(["setup", "--show", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["transport"] == "direct"
    assert payload["name"] == "work"
    assert payload["app"] == app_id


def test_connections_tty_marks_active_default_and_handles_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("QLIK_CONNECTION", "work")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    rows = [
        {
            "name": "qa",
            "state": "signing-in",
            "backend": "playwright",
            "url": "https://qa.invalid",
        },
        {
            "name": "work",
            "state": "ready",
            "backend": "terminal-browser",
            "url": "https://work.invalid",
        },
    ]
    monkeypatch.setattr(broker, "connections", lambda: rows)

    assert main(["connections"]) == 0
    out = capsys.readouterr().out
    assert "NAME" in out and "STATE" in out and "BACKEND" in out and "URL" in out
    assert "* work" in out
    assert "  qa" in out
    assert "\x1b" not in out

    # Explicit --json preserves raw JSON list.
    assert main(["connections", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == rows

    # Empty connections still shows the active default context.
    monkeypatch.setattr(broker, "connections", lambda: [])
    assert main(["connections"]) == 0
    empty_out = capsys.readouterr().out
    assert "No active browser SSO connections." in empty_out
    assert "Default context: browser SSO work (source: environment)." in empty_out

    # Malformed inventory.json does not break `qlix connections` on a TTY.
    config = tmp_path / "qlix"
    config.mkdir(exist_ok=True)
    (config / "inventory.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(broker, "connections", lambda: rows)
    assert main(["connections"]) == 0
    fallback_out = capsys.readouterr().out
    assert "  work" in fallback_out
    assert "* work" not in fallback_out


def test_sign_ins_tty_table_piped_json_and_json_flag(tmp_path, monkeypatch, capsys):
    from qlix import signin_log

    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    signin_log.record("sign-in", id="a", endpoint="https://hub.invalid", backend="playwright")
    signin_log.record(
        "sign-in", id="b", endpoint="https://live.invalid", backend="terminal-browser"
    )
    signin_log.record(
        "sign-out",
        id="a",
        endpoint="https://hub.invalid",
        signed_in=True,
        logout_acknowledged=True,
    )

    # Piped stdout keeps the JSON contract.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["sign-ins"]) == 0
    piped = json.loads(capsys.readouterr().out)
    assert len(piped["sign_ins"]) == 2

    # Interactive TTY renders a table, colour-coded because TERM supports it.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["sign-ins"]) == 0
    tty_out = capsys.readouterr().out
    assert "TIME" in tty_out and "STATUS" in tty_out and "ENDPOINT" in tty_out
    assert "2 sign-ins in the last 60 minutes; 1 session may still hold a slot." in tty_out
    assert "logged out" in tty_out
    assert "open" in tty_out
    assert "terminal-browser" in tty_out
    assert "\x1b[" in tty_out

    # Explicit --json, and NO_COLOR, both win over the terminal default.
    assert main(["sign-ins", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["sign_ins"]) == 2

    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["sign-ins"]) == 0
    plain = capsys.readouterr().out
    assert "logged out" in plain
    assert "\x1b" not in plain


def test_sign_ins_tty_escapes_untrusted_fields_and_names_notes(monkeypatch, capsys):
    from qlix import signin_log

    payload = {
        "log": "/run/qlix/sign-ins.jsonl",
        "since_seconds": 3600,
        "may_hold_slots": 2,
        "sign_ins": [
            {
                "id": "a",
                "time": 1.0,
                "host": "here",
                "pid": 1,
                "endpoint": "https://hub.invalid/\x1b[31m",
                "backend": "playwright",
                "status": "no logout recorded; may hold a slot",
            },
            {
                "id": "b",
                "time": float("nan"),
                "endpoint": "https://other.invalid",
                "backend": "chrome-cdp",
                "status": "sign-in failed; may hold a slot",
            },
        ],
        "session_limit_events": [{"time": 1.0}],
        "terminal_browser_logouts": [{"time": 1.0}],
    }
    monkeypatch.setattr(signin_log, "summary", lambda _seconds: payload)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")

    assert main(["sign-ins"]) == 0
    out = capsys.readouterr().out
    # Data never emits a raw escape sequence, and an unreadable timestamp is blank.
    assert "\\x1b[31m" in out
    assert "\x1b" not in out
    assert "no logout recorded; may hold a slot" in out
    assert "1 session-limit event in this window." in out
    assert "1 terminal-browser logout recorded" in out
    assert "Log: /run/qlix/sign-ins.jsonl" in out


def test_sign_ins_tty_with_empty_window(monkeypatch, capsys):
    from qlix import signin_log

    monkeypatch.setattr(
        signin_log,
        "summary",
        lambda _seconds: {"since_seconds": 60.0, "sign_ins": [], "may_hold_slots": 0},
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["sign-ins", "--minutes", "1"]) == 0
    assert "No sign-ins in the last 60 seconds." in capsys.readouterr().out


def test_sign_ins_tty_empty_sign_ins_still_shows_events_and_log(monkeypatch, capsys):
    """terminal-browser logouts and session-limit events occur without a sign-in row."""
    from qlix import signin_log

    monkeypatch.setattr(
        signin_log,
        "summary",
        lambda _seconds: {
            "log": "/run/qlix/sign-ins.jsonl",
            "since_seconds": 3600.0,
            "sign_ins": [],
            "may_hold_slots": 0,
            "session_limit_events": [{"time": 1.0}],
            "terminal_browser_logouts": [{"time": 2.0}],
        },
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["sign-ins"]) == 0
    out = capsys.readouterr().out
    assert "No sign-ins in the last 60 minutes." in out
    assert "1 session-limit event in this window." in out
    assert "1 terminal-browser logout recorded" in out
    assert "Log: /run/qlix/sign-ins.jsonl" in out


def test_sign_ins_tty_errors_use_plain_language(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)

    assert main(["sign-ins", "--minutes", "0"]) == 1
    captured = capsys.readouterr()
    assert "error: --minutes must be finite and positive" in captured.err
    assert "{" not in captured.err

    # A script or a piped stream still gets the JSON error.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["sign-ins", "--minutes", "0"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "--minutes must be finite and positive"


def _minimal_qvd(fields: list[tuple[str, str, list[str]]]) -> bytes:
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
        f"<Fields>{body}</Fields></QvdTableHeader>\r\n\x00"
    ).encode()


def test_qvd_schema_tty_table_piped_json_and_output_confirmation(tmp_path, monkeypatch, capsys):
    qvd = tmp_path / "orders.qvd"
    qvd.write_bytes(
        _minimal_qvd(
            [
                ("CustomerID", "INTEGER", ["$numeric", "$integer"]),
                ("OrderDate", "DATE", ["$numeric", "$date"]),
                ("CustomerName", "ASCII", ["$text"]),
            ]
        )
    )
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    # Piped stdout keeps the strict qlix/qvd-schema JSON contract.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["qvd", "schema", str(qvd)]) == 0
    piped = json.loads(capsys.readouterr().out)
    assert piped["kind"] == "qlix/qvd-schema"
    assert [f["name"] for f in piped["fields"]] == ["CustomerID", "OrderDate", "CustomerName"]

    # Interactive TTY renders a table with colour when TERM supports it.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["qvd", "schema", str(qvd)]) == 0
    tty_out = capsys.readouterr().out
    assert "3 fields" in tty_out
    assert "FIELD" in tty_out and "TYPE" in tty_out
    assert "CustomerID" in tty_out and "OrderDate" in tty_out and "CustomerName" in tty_out
    assert "\x1b[" in tty_out

    # --json and NO_COLOR both win over the terminal default.
    assert main(["qvd", "schema", str(qvd), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "qlix/qvd-schema"

    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["qvd", "schema", str(qvd)]) == 0
    plain = capsys.readouterr().out
    assert "CustomerID" in plain
    assert "\x1b" not in plain

    # --output prints a one-line confirmation in a TTY and JSON with --json.
    out_tty = tmp_path / "orders.schema.json"
    assert main(["qvd", "schema", str(qvd), "--output", str(out_tty)]) == 0
    confirm = capsys.readouterr().out
    assert f"wrote 3 fields to {out_tty}" in confirm
    assert "\x1b" not in confirm

    out_json = tmp_path / "orders2.schema.json"
    assert main(["qvd", "schema", str(qvd), "--output", str(out_json), "--json"]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written == {"output": str(out_json), "fieldCount": 3}


def test_qvd_schema_tty_escapes_untrusted_field_names_and_handles_errors(
    tmp_path, monkeypatch, capsys
):
    from qlix.terminal import format_qvd_schema

    rendered = format_qvd_schema(
        {"fields": [{"name": "Bad\x1b[31mField", "type": "text"}]},
        color=False,
    )
    assert "Bad\\x1b[31mField" in rendered
    assert "\x1b" not in rendered

    missing = tmp_path / "missing.qvd"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")

    assert main(["qvd", "schema", str(missing)]) == 1
    err = capsys.readouterr().err
    assert "error: QVD schema input must be a local regular file." in err
    assert "{" not in err

    # Piped stream or --json still gets the JSON error contract.
    assert main(["qvd", "schema", str(missing), "--json"]) == 1
    assert (
        json.loads(capsys.readouterr().err)["error"]
        == "QVD schema input must be a local regular file."
    )


def test_init_tty_summary_piped_json_and_overwrite_error(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    # Piped stdout keeps the JSON contract.
    piped_dir = tmp_path / "piped"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["init", str(piped_dir)]) == 0
    piped = json.loads(capsys.readouterr().out)
    assert piped["directory"] == str(piped_dir)
    assert set(piped["created"]) == {"load.qvs", "sheets.yaml", "Qlikfile.toml"}

    # Interactive TTY prints a readable checklist with colour and next step.
    tty_dir = tmp_path / "starter"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["init", str(tty_dir)]) == 0
    tty_out = capsys.readouterr().out
    assert "Initialized" in tty_out
    assert str(tty_dir) in tty_out
    assert "load.qvs" in tty_out and "sheets.yaml" in tty_out and "Qlikfile.toml" in tty_out
    assert "Next:" in tty_out
    assert "\x1b[" in tty_out

    # --json and NO_COLOR both win over the terminal default.
    json_dir = tmp_path / "json_starter"
    assert main(["init", str(json_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["directory"] == str(json_dir)

    plain_dir = tmp_path / "plain_starter"
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["init", str(plain_dir)]) == 0
    plain = capsys.readouterr().out
    assert f"Initialized Qlik project in {plain_dir}" in plain
    assert "  + Qlikfile.toml" in plain
    assert "\x1b" not in plain

    # Refusing to overwrite prints plain language in a TTY, JSON when --json is passed.
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert main(["init", str(tty_dir)]) == 1
    err = capsys.readouterr().err
    assert "error: Refusing to overwrite" in err
    assert "{" not in err

    assert main(["init", str(tty_dir), "--json"]) == 1
    assert "Refusing to overwrite" in json.loads(capsys.readouterr().err)["error"]


def test_init_tty_escapes_control_characters_in_directory():
    from qlix.terminal import format_init_project

    rendered = format_init_project(
        {
            "directory": "/tmp/bad\x1b[31mdir",
            "created": ["Qlikfile.toml"],
            "nextStep": "Run `qlix app check`",
        },
        color=False,
    )
    assert "\\x1b[31m" in rendered
    assert "\x1b" not in rendered


def test_app_check_tty_summary_piped_json_and_json_flag(tmp_path, monkeypatch, capsys):
    from qlix.project_init import init_project

    project = tmp_path / "starter"
    init_project(project)
    manifest = project / "Qlikfile.toml"
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    # Piped stdout keeps the strict qlix/app-check JSON contract.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["app", "check", str(manifest)]) == 0
    piped = json.loads(capsys.readouterr().out)
    assert piped["kind"] == "qlix/app-check"
    assert piped["status"] == "not_verified"

    # Interactive TTY prints a readable summary that keeps `not_verified` visible.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["app", "check", str(manifest)]) == 0
    tty_out = capsys.readouterr().out
    assert "NOT VERIFIED" in tty_out
    assert "(offline)" in tty_out
    assert "PASS" in tty_out
    assert "UNVERIFIED" in tty_out
    assert "targets.sandbox.live" in tty_out
    assert "\x1b[" in tty_out

    # --json and NO_COLOR both win over the terminal default.
    assert main(["app", "check", str(manifest), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "qlix/app-check"

    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["app", "check", str(manifest)]) == 0
    plain = capsys.readouterr().out
    assert "NOT VERIFIED (offline):" in plain
    assert "\x1b" not in plain


def test_app_check_tty_failures_locations_escaping_and_runtime_errors(
    tmp_path, monkeypatch, capsys
):
    from qlix.exit_codes import EXIT_CHECK_FAILED
    from qlix.terminal import format_app_check

    rendered = format_app_check(
        {
            "mode": "live",
            "status": "failed",
            "manifest": {"path": "Qlikfile.toml", "target": "prod"},
            "target": {"name": "prod", "transport": "sso", "connection": "work"},
            "summary": {"passed": 1, "failed": 1, "not_verified": 0},
            "failed": [
                {
                    "id": "expressions",
                    "detail": "bad \x1b[31mexpr",
                    "locations": ["measures.total", "sheets.main\x1b[0m"],
                }
            ],
            "passed": [{"id": "script", "detail": "matches live script"}],
            "not_verified": [],
        },
        color=False,
    )
    assert (
        "FAILED (live target 'prod' via sso:work): Qlikfile.toml — 1 passed, 1 failed, 0 not verified"
        in rendered
    )
    assert "FAIL  expressions" in rendered
    assert "bad \\x1b[31mexpr" in rendered
    assert "locations: measures.total, sheets.main\\x1b[0m" in rendered
    assert "\x1b" not in rendered

    # Malformed manifest exits with EXIT_CHECK_FAILED and renders FAILED in a TTY.
    bad_manifest = tmp_path / "Qlikfile.toml"
    bad_manifest.write_text("version = 999\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["app", "check", str(bad_manifest)]) == EXIT_CHECK_FAILED
    out = capsys.readouterr().out
    assert "FAILED (offline):" in out
    assert "FAIL" in out

    # Runtime argument errors use plain language in a TTY and JSON with --json.
    assert main(["app", "check", str(bad_manifest), "--check-script-syntax"]) == 1
    err = capsys.readouterr().err
    assert "error: --check-script-syntax requires a policy-bound --target." in err
    assert "{" not in err

    assert main(["app", "check", str(bad_manifest), "--check-script-syntax", "--json"]) == 1
    assert (
        json.loads(capsys.readouterr().err)["error"]
        == "--check-script-syntax requires a policy-bound --target."
    )


def test_use_tty_confirmation_piped_json_and_errors(monkeypatch, capsys):
    from qlix import broker, inventory_setup

    app_id = "11111111-1111-4111-8111-111111111111"
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(
        broker,
        "run_command",
        lambda _args: {"context": "work", "app": app_id},
    )

    # Piped stdout keeps the JSON contract.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["use", app_id, "--connection", "sso", "--context", "work"]) == 0
    assert json.loads(capsys.readouterr().out) == {"context": "work", "app": app_id}

    # Interactive TTY prints a one-line confirmation with colour.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["use", app_id, "--connection", "sso", "--context", "work"]) == 0
    tty_out = capsys.readouterr().out
    assert "Remembered" in tty_out and app_id in tty_out and "context" in tty_out
    assert "\x1b[" in tty_out

    # --json and NO_COLOR both win over the terminal default.
    assert main(["use", app_id, "--connection", "sso", "--context", "work", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"context": "work", "app": app_id}

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        inventory_setup,
        "remember_app",
        lambda app, profile: {"transport": "direct", "name": profile, "app": str(app)},
    )
    assert main(["use", app_id, "--profile", "prod"]) == 0
    plain = capsys.readouterr().out
    assert f"Remembered app {app_id} for PEM profile prod." in plain
    assert "\x1b" not in plain

    # Runtime errors render plain language in a TTY and JSON with --json.
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert main(["use", app_id, "--profile", "prod", "--context", "work"]) == 1
    err = capsys.readouterr().err
    assert "error: --context names a browser-broker context" in err
    assert "{" not in err

    assert main(["use", app_id, "--profile", "prod", "--context", "work", "--json"]) == 1
    assert (
        "--context names a browser-broker context" in json.loads(capsys.readouterr().err)["error"]
    )


def test_disconnect_tty_confirmation_all_and_errors(monkeypatch, capsys):
    from qlix import broker
    from qlix.terminal import format_disconnect

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(
        broker,
        "run_command",
        lambda _args: {
            "disconnecting": "work",
            "pid": 123,
            "proxy_logout_acknowledged": True,
            "stopped": True,
        },
    )

    # Piped stdout keeps the JSON contract.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["disconnect", "work", "--logout"]) == 0
    assert json.loads(capsys.readouterr().out)["proxy_logout_acknowledged"] is True

    # Interactive TTY prints a confirmation line.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["disconnect", "work", "--logout"]) == 0
    tty_out = capsys.readouterr().out
    assert "Disconnected" in tty_out
    assert "work; proxy logout acknowledged." in tty_out
    assert "\x1b[" in tty_out

    assert main(["disconnect", "work", "--logout", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["disconnecting"] == "work"

    # --all formatting covers empty, mixed, busy, and control-char escaping.
    assert (
        format_disconnect({"disconnected": [], "cleaned": [], "busy": []}, color=False)
        == "No local browser SSO connections to disconnect."
    )
    mixed = format_disconnect(
        {
            "disconnected": [
                {"disconnecting": "a\x1b[31m", "stopped": True},
                {"disconnecting": "b", "stopped": False},
            ],
            "cleaned": ["stale"],
            "busy": ["writer"],
        },
        color=False,
    )
    assert "Disconnected 2 connections: a\\x1b[31m, b (still stopping)" in mixed
    assert "Cleaned 1 stale socket: stale" in mixed
    assert "Skipped 1 busy connection: writer" in mixed
    assert "\x1b" not in mixed

    # Runtime errors render plain language in a TTY and JSON with --json.
    monkeypatch.setattr(broker, "run_command", broker.run_command)
    monkeypatch.undo()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["disconnect", "work", "--all"]) == 1
    err = capsys.readouterr().err
    assert "error: pass either a connection name or --all, not both" in err
    assert "{" not in err

    assert main(["disconnect", "work", "--all", "--json"]) == 1
    assert (
        json.loads(capsys.readouterr().err)["error"]
        == "pass either a connection name or --all, not both"
    )


def test_app_usage_error_exits_one_distinct_from_check_failure():
    # A typo under `qlix app` must exit 1 (usage/runtime error), never 2 (check failed).
    assert main(["app", "check", "--not-a-real-flag"]) == 1
