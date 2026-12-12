import importlib.metadata
import os
import re
import subprocess
import sys

import pytest

import qlix
from qlix.cli import _parser, main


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
    ("args", "code", "suggestion"),
    [
        (["app", "chek"], 1, "qlix app check --help"),
        (["script", "chek"], 2, "qlix script check --help"),
        (["cache", "stat"], 2, "qlix cache status --help"),
        (["ref", "sycn"], 2, "qlix ref sync --help"),
        (["dsl", "comile"], 2, "qlix dsl compile --help"),
    ],
)
def test_nested_typo_suggests_the_subcommand(args, code, suggestion, capsys):
    """The second level used to dump every choice instead of naming the close one."""
    try:
        result = main(args)
    except SystemExit as exc:
        # argparse exits 2 itself; `app` errors are translated to a return code.
        result = exc.code
    assert result == code
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "did you mean" in captured.err
    assert suggestion in captured.err
    assert "choose from" not in captured.err


def test_nested_typo_without_a_close_match_keeps_argparse_message(capsys):
    """A bad guess is worse than no guess, so an unrelated name stays honest."""
    assert main(["app", "no-such-thing"]) == 1
    captured = capsys.readouterr()
    assert "invalid choice" in captured.err
    assert "did you mean" not in captured.err
    assert "choose from" in captured.err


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


def test_help_groups_every_command_exactly_once(capsys):
    from qlix.cli import COMMAND_SECTIONS, _help_width, _parser

    with pytest.raises(SystemExit):
        main(["--help"])
    output = capsys.readouterr().out
    commands = list(_parser().command_choices)

    for name in commands:
        occurrences = [line for line in output.splitlines() if line.strip().startswith(f"{name} ")]
        assert len(occurrences) == 1, f"{name} listed {len(occurrences)} times: {occurrences}"

    declared = [name for _, members in COMMAND_SECTIONS for name in members]
    assert sorted(declared) == sorted(commands), "every command needs one declared section"
    headers = [title for title, _ in COMMAND_SECTIONS]
    positions = [output.index(f"\n{title}:\n") for title in headers]
    assert positions == sorted(positions), "help sections must keep their declared order"
    assert "positional arguments:" not in output
    anchored = re.compile(r"^  (" + "|".join(map(re.escape, commands)) + r")  ")
    limit = _help_width()
    for line in output.splitlines():
        if anchored.match(line):
            assert len(line) <= limit, f"overflowing at {limit} columns: {line!r}"


def test_grouped_help_keeps_undeclared_commands_visible():
    from qlix.cli import _grouped_help

    text = "usage: qlix\n\npositional arguments:\n  COMMAND\n    init  x\n\noptions:\n  -h  help\n"
    grouped = _grouped_help(text, {"init": "start a project", "mystery": "added later"})
    assert "Start, author and deliver:\n  init" in grouped
    assert "Other commands:\n  mystery  added later" in grouped
    assert grouped.startswith("usage: qlix\n")
    assert grouped.endswith("options:\n  -h  help\n")


def _help_at(columns: int) -> list[str]:
    script = (
        "import sys\n"
        "from qlix.cli import main\n"
        "try:\n"
        "    main(['--help'])\n"
        "except SystemExit:\n"
        "    pass\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", script],
        env={**os.environ, "COLUMNS": str(columns)},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


@pytest.mark.parametrize("columns", [50, 60])
def test_help_wraps_command_entries_to_the_terminal_width(columns):
    from qlix.cli import _parser

    commands = list(_parser().command_choices)
    anchored = re.compile(r"^  (" + "|".join(map(re.escape, commands)) + r")  ")

    lines = _help_at(columns)
    entries = [line for line in lines if anchored.match(line)]
    assert entries, "no command entries rendered"
    over = [line for line in lines if anchored.match(line) and len(line) > columns]
    assert over == [], f"command entries exceed {columns} columns: {over}"
    # The longest entries must be broken onto continuation lines, not truncated.
    assert any(line.startswith(" " * 15) and line.strip() for line in lines)
    assert "whether each logged out" in "\n".join(lines)


def test_help_uses_a_wide_terminal_when_one_is_available():
    wide = _help_at(120)
    narrow = _help_at(60)
    assert max(len(line) for line in wide) > max(len(line) for line in narrow)


_TOP_LEVEL_COMMANDS = [
    "app",
    "apps",
    "cache",
    "completion",
    "connect",
    "connections",
    "direct",
    "disconnect",
    "dsl",
    "fields",
    "init",
    "inspect",
    "inventory",
    "masters",
    "mcp",
    "model",
    "qvd",
    "reconnect",
    "ref",
    "script",
    "script-hash",
    "setup",
    "sheets",
    "sign-ins",
    "skill",
    "use",
]


@pytest.mark.parametrize("command", _TOP_LEVEL_COMMANDS)
def test_unknown_flag_exits_two_except_for_app(command, capsys):
    """Pin CLI.md's exit contract for every command, so a new one cannot drift.

    argparse owns exit 2 for a usage error; `app` is translated to 1 so a typo can
    never pass for a check failure (2 means failed or drifted there).
    """
    assert set(_TOP_LEVEL_COMMANDS) == set(_parser().command_choices), (
        "a command was added or renamed: cover it here and in CLI.md"
    )
    try:
        code = main([command, "--definitely-not-a-flag"])
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    assert code == (1 if command == "app" else 2)
    assert captured.out == ""
