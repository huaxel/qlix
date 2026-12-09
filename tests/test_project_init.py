import json
from pathlib import Path

import pytest

from qlix.cli import main

STARTER_FILES = {"Qlikfile.toml", "load.qvs", "sheets.yaml"}


def test_init_then_check_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    policy = tmp_path / "must-not-be-read.toml"
    policy.write_text("invalid TOML", encoding="utf-8")
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))

    project = Path("examples/sales demo")
    assert main(["init", str(project)]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    report = json.loads(out.out)
    assert report["directory"] == str(project)
    assert set(report["created"]) == STARTER_FILES
    assert {path.name for path in project.iterdir()} == STARTER_FILES

    monkeypatch.chdir(project)
    assert main(["app", "check"]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    report = json.loads(out.out)
    assert report["status"] == "not_verified"
    assert report["failed"] == []
    assert len(report["passed"]) == 3


def test_init_defaults_to_current_directory_and_preserves_existing_work(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    Path("README.md").write_text("My project", encoding="utf-8")
    assert main(["init"]) == 0
    capsys.readouterr()
    assert {path.name for path in tmp_path.iterdir()} == STARTER_FILES | {"README.md"}

    Path("load.qvs").write_text("My edits", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    assert main(["init"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "Refusing to overwrite" in json.loads(out.err)["error"]
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    assert before["README.md"] == b"My project"


@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink"])
def test_init_checks_all_collisions_before_writing(tmp_path, capsys, kind):
    # The manifest is written last; a collision here must not leave the sources behind.
    conflict = tmp_path / "Qlikfile.toml"
    if kind == "file":
        conflict.write_text("Existing config", encoding="utf-8")
    elif kind == "directory":
        conflict.mkdir()
    else:
        conflict.symlink_to(tmp_path / "missing")

    assert main(["init", str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "Qlikfile.toml" in json.loads(out.err)["error"]
    assert list(tmp_path.iterdir()) == [conflict]
    if kind == "file":
        assert conflict.read_text(encoding="utf-8") == "Existing config"
    elif kind == "dangling_symlink":
        assert conflict.readlink() == tmp_path / "missing"
        assert not conflict.exists()
