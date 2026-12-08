import pytest

from qlix.cli import main


def test_bare_qlix_prints_the_same_help_as_explicit_help(capsys):
    assert main([]) == 0
    bare = capsys.readouterr()
    assert bare.err == ""
    assert bare.out.startswith("usage: qlix [-h] [--version] COMMAND")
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
