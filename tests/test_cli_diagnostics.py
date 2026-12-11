import json
import sys

import pytest

from qlix import broker
from qlix.cli import main


@pytest.mark.parametrize(("stdout_tty", "stderr_tty"), [(True, True), (True, False), (False, True)])
def test_missing_script_hints_only_with_both_streams_interactive(
    tmp_path, monkeypatch, capsys, stdout_tty, stderr_tty
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("QLIX_FUNCTIONS", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout_tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: stderr_tty)
    path = "Café\x1b[31m.qvs"
    assert main(["script", "lint", path]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    if stdout_tty and stderr_tty:
        assert "error: file not found:" in captured.err
        assert "Café\\x1b[31m.qvs" in captured.err
        assert "\x1b" not in captured.err
        assert "hint:" in captured.err
    else:
        assert "No such file or directory" in json.loads(captured.err)["error"]


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_inventory_error_respects_explicit_json(monkeypatch, capsys, flags):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    message = "no active connection named 'work'; run qlix connections"

    def no_connection(*args, **kwargs):
        raise ConnectionError(message)

    monkeypatch.setattr(broker, "ask", no_connection)
    assert main(["apps", "--connection", "work", *flags]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (json.dumps({"error": message}) if flags else f"error: {message}") + "\n"
