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


@pytest.mark.parametrize("stderr_tty", [True, False])
def test_missing_qlikfile_names_the_init_step_only_on_a_terminal(
    tmp_path, monkeypatch, capsys, stderr_tty
):
    """`app check` before `qlix init` is the first dead end a new user hits."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: stderr_tty)
    monkeypatch.delenv("NO_COLOR", raising=False)

    assert main(["app", "check"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    if stderr_tty:
        assert captured.err.startswith("error: No Qlikfile at Qlikfile.toml.\n")
        assert "hint: Run `qlix init` in this directory" in captured.err
    else:
        assert json.loads(captured.err)["error"] == "No Qlikfile at Qlikfile.toml."


def test_missing_qlikfile_hint_survives_an_explicit_path_and_json_flag(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    assert main(["app", "check", "nested/Qlikfile.toml"]) == 1
    assert "error: No Qlikfile at nested/Qlikfile.toml.\n" in capsys.readouterr().err

    assert main(["app", "check", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"] == "No Qlikfile at Qlikfile.toml."


@pytest.mark.parametrize("stderr_tty", [True, False])
def test_missing_policy_names_the_policy_step(tmp_path, monkeypatch, capsys, stderr_tty):
    """`app plan` used to print a JSON object on the same terminal `app check` explained."""
    from qlix.project_init import init_project

    project = tmp_path / "project"
    init_project(project)
    config_home = tmp_path / "config"
    config_home.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("QLIX_POLICY_FILE", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: stderr_tty)

    args = ["app", "plan", str(project / "Qlikfile.toml"), "--target", "sandbox"]
    assert main([*args, "--output", str(tmp_path / "plan.json")]) == 1
    captured = capsys.readouterr()
    if stderr_tty:
        # The progress line shares stderr, so the error is not the first line.
        assert "error: No qlix policy file at " in captured.err
        assert "hint: Write a policy" in captured.err
        assert "QLIX_POLICY_FILE" in captured.err
    else:
        assert "No qlix policy file at " in json.loads(captured.err)["error"]
        assert "hint:" not in captured.err


def test_credential_and_policy_steps_get_different_hints(tmp_path):
    from qlix.policy import CredentialFileMissing, PolicyFileMissing
    from qlix.terminal import diagnostic

    policy_hint = diagnostic(PolicyFileMissing("No qlix policy file at /x/policy.toml."))
    credential_hint = diagnostic(CredentialFileMissing("No PEM credential file at /x/root.pem."))
    assert "Write a policy" in policy_hint
    assert "Export root.pem, client.pem and client_key.pem" in credential_hint
    assert policy_hint != credential_hint
    assert "hint:" in policy_hint and "hint:" in credential_hint
