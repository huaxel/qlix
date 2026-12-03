import json

import pytest

from qlix.cli import main
from qlix.direct_config import load_direct_profile

PROFILE = """[direct.work]
engine_url = "wss://engine.invalid:4747"
cert_dir = "~/private/qlix"
user_directory = "corp"
user_id = "job"
"""


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path = tmp_path / "qlix" / "config.toml"
    path.parent.mkdir()
    return path


def test_select_configured_profile_and_expand_home(config):
    config.write_text(PROFILE, encoding="utf-8")
    target = load_direct_profile("work")
    assert target.engine_url == "wss://engine.invalid:4747"
    assert target.cert_dir == config.parent.parent / "home/private/qlix"
    assert target.user_directory == "corp"
    assert target.user_id == "job"
    assert target.connect_ip is None
    with pytest.raises(ValueError, match="No direct profile"):
        load_direct_profile("other")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[direct.work", "Invalid TOML"),
        (PROFILE.replace('user_id = "job"', "user_id = 123"), "non-empty string for user_id"),
        (PROFILE.replace('"~/private/qlix"', '"relative/qlix"'), "absolute cert_dir"),
        (PROFILE + 'password = "do not store this"\n', "unsupported keys"),
    ],
)
def test_invalid_profile_is_rejected(config, text, message):
    config.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_direct_profile("work")


def test_profile_cannot_be_mixed_with_connection_flags(config, capsys):
    assert main(["direct", "--profile", "work", "--connect-ip", "127.0.0.1", "apps"]) == 1
    assert "--profile cannot be combined" in json.loads(capsys.readouterr().err)["error"]


def test_direct_requires_explicit_target_or_profile(capsys):
    assert main(["direct", "apps"]) == 1
    report = json.loads(capsys.readouterr().err)
    assert "Supply --profile" in report["error"]
