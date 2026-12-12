import importlib.metadata
import subprocess
import sys

import pytest

import qlix
from qlix.cli import main


def test_bare_qlix_prints_the_same_help_as_explicit_help(capsys):
    assert main([]) == 0
    bare = capsys.readouterr()
    assert bare.err == ""
    assert bare.out.startswith("usage: qlix [-h] [--version] COMMAND")
    for command in ("connect", "connections", "reconnect", "disconnect"):
        assert any(line.strip().startswith(f"{command} ") for line in bare.out.splitlines())
    assert "qlix setup" in bare.out
    assert "qlix app check Qlikfile.toml" in bare.out
    assert "qlix dsl compile SHEET --check" in bare.out
    assert "qlix COMMAND --help" in bare.out

    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert capsys.readouterr() == bare


def test_invalid_commands_still_fail(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["no-such-command"])
    assert exc.value.code == 2
    unknown = capsys.readouterr()
    assert unknown.out == ""
    assert "invalid choice" in unknown.err

    assert main(["app"]) == 1
    missing_argument = capsys.readouterr()
    assert missing_argument.out == ""
    assert "required" in missing_argument.err


def test_top_level_typo_suggests_but_does_not_run_command(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["scirpt", "--help"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "did you mean 'script'?" in captured.err
    assert "choose from" not in captured.err


@pytest.mark.parametrize(
    ("args", "phrases"),
    [
        (
            ["app"],
            [
                "export (live read)",
                "offline route",
                "scaffold --adopt",
                "scaffold-sheet --sheet",
                "adopt (live read)",
            ],
        ),
        (
            ["app", "scaffold"],
            [
                "no YAML file is written",
                "qlix app scaffold frontend.json --adopt --output sheets.yaml",
            ],
        ),
    ],
)
def test_adoption_help(args, phrases, capsys):
    with pytest.raises(SystemExit) as exc:
        main([*args, "--help"])
    assert exc.value.code == 0
    output = capsys.readouterr().out
    for phrase in phrases:
        assert phrase in output


def test_version_matches_package_metadata(capsys):
    expected = importlib.metadata.version("qlix")
    assert qlix.__version__ == expected
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"{expected}\n"
    assert captured.err == ""


@pytest.mark.parametrize("args", [["--help"], ["script", "lint", "--help"], ["--version"]])
def test_early_cli_does_not_load_heavy_runtime_modules(args):
    # Use a fresh interpreter so other tests cannot pre-load runtime modules.
    forbidden = (
        "qlix.broker",
        "asyncio",
        "importlib.metadata",
        "pydantic",
        "yaml",
        "playwright",
        "websockets",
    )
    script = f"""
import sys
from qlix.cli import main
try:
    main({args!r})
except SystemExit as exc:
    assert exc.code == 0
else:
    raise AssertionError('expected argparse to exit')
for mod in {forbidden!r}:
    assert mod not in sys.modules, f'unexpected startup import: {{mod}}'
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, capture_output=True)
