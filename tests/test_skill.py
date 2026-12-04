import socket
from importlib.resources import files

import yaml

from qlix.cli import main


def test_skill_prints_exact_bundled_guide_without_config_or_network(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "missing-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "missing-config"))

    def no_socket(*args, **kwargs):
        raise AssertionError("qlix skill attempted to open a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    assert main(["skill"]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert result.out == files("qlix").joinpath("SKILL.md").read_text(encoding="utf-8")
    start, frontmatter, body = result.out.split("---\n", 2)
    assert not start
    metadata = yaml.safe_load(frontmatter)
    assert metadata["name"] == "qlix" and metadata["description"].strip()
    assert "qlix app plan" in body and "qlix app apply" in body
    assert not list(tmp_path.iterdir())
