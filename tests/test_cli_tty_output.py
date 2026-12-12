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
