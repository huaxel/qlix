import os
import shlex
import shutil
import subprocess
import sys

import pytest

from qlix.cli import main


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["co"], ["completion", "connect", "connections"]),
        (["script", "l"], ["lineage", "lint"]),
        (["script", "lint", "input script.qvs", "--fo"], ["--follow-includes"]),
        (["direct", "--profile", "work", "a"], ["apps"]),
        (["direct", "--profile=work", "a"], ["apps"]),
        (["app", "apply", "--phase", "fr"], ["frontend"]),
        (["app", "apply", "--phase=fr"], ["--phase=frontend"]),
        (["app", "apply", "--phase", ""], ["frontend", "reload", "script"]),
        (["completion", "n"], []),  # positional values are not interpreted
        (["script", "lint", "--ref", ""], []),  # let the shell complete files
        (["script", "lint", "--", "--str"], []),
        (["direct", "--profile", "--user-id", "a"], []),
    ],
)
def test_static_candidates(words, expected, capsys):
    assert main(["completion", "--candidates", "--", *words]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == expected


def test_completion_never_dispatches_even_a_complete_live_command(monkeypatch, capsys):
    def fail(*args, **kwargs):
        pytest.fail("completion must not dispatch the command")

    monkeypatch.setattr("qlix.cli._run", fail)
    assert (
        main(["completion", "--candidates", "--", "connect", "--url", "https://example.test"]) == 0
    )
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def shell_setup(tmp_path, monkeypatch, capsys):
    cli = tmp_path / "qlix"
    cli.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m qlix.cli "$@"\n')
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    def generate(shell, binary=None):
        executable = shutil.which(binary or shell)
        if executable is None:
            pytest.skip(f"{binary or shell} not installed")
        assert main(["completion", shell]) == 0
        generated = tmp_path / "completion.nu" if shell == "nushell" else tmp_path / shell
        generated.write_text(capsys.readouterr().out)
        return executable, generated

    return generate


def test_bash_completion(shell_setup):
    bash, script = shell_setup("bash")
    result = subprocess.run(
        [
            bash,
            "-c",
            """source "$1"
COMP_WORDS=(qlix direct --profile = work a)
COMP_CWORD=5
_qlix_complete qlix a work
printf '%s\\n' "${COMPREPLY[@]}"
COMP_WORDS=(qlix app apply --phase = fr)
COMP_CWORD=5
_qlix_complete qlix fr =
printf '%s\\n' "${COMPREPLY[@]}"
""",
            "_",
            str(script),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == ["apps", "frontend"]
    assert result.stderr == ""


def test_zsh_completion(shell_setup):
    zsh, script = shell_setup("zsh")
    result = subprocess.run(
        [
            zsh,
            "-f",
            "-c",
            """compdef() { : }
compadd() { print -l -- "${candidates[@]}" }
_files() { print 'file fallback' }
source "$1"
words=(qlix direct --profile work a)
CURRENT=5
PREFIX=a
_qlix_complete
words=(qlix script lint --ref '')
CURRENT=5
PREFIX=''
_qlix_complete
""",
            "_",
            str(script),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == ["apps", "file fallback"]
    assert result.stderr == ""


def test_nushell_adapter(shell_setup):
    nu, script = shell_setup("nushell", "nu")
    result = subprocess.run(
        [
            nu,
            "--no-config-file",
            "-c",
            """use completion.nu qlix-complete
[ (qlix-complete [qlix app apply --phase fr])
  (qlix-complete [git ch])
  (qlix-complete [qlix script lint --ref '']) ] | to json -r""",
        ],
        cwd=script.parent,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == '[["frontend"],null,null]'
    assert result.stderr == ""
