import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from qlix import broker
from qlix.cli import main
from qlix.engine import certificate, inspection

APP = UUID("00000000-0000-4000-8000-000000000001")
PROFILE = b"""[direct.work]
engine_url = "wss://engine.invalid:4747"
cert_dir = "/unused"
user_directory = "dir"
user_id = "user"
"""


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("QLIK_CONNECTION", "legacy")
    path = tmp_path / "qlix"
    path.mkdir()
    (path / "config.toml").write_bytes(PROFILE)
    return path


def test_interactive_setup_selects_profile_without_connecting(config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: "1")
    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not ask broker"))
    monkeypatch.setattr(certificate, "certificate_session", lambda *a, **k: pytest.fail("no TLS"))
    assert main(["setup"]) == 0
    result = capsys.readouterr()
    assert "PEM profile 'work'" in result.err
    assert json.loads(result.out) == {"transport": "direct", "name": "work"}
    preference = config / "inventory.json"
    assert json.loads(preference.read_bytes()) == json.loads(result.out)
    assert preference.stat().st_mode & 0o777 == 0o600
    assert (config / "config.toml").read_bytes() == PROFILE
    assert main(["setup", "--profile", "missing"]) == 1
    assert json.loads(preference.read_bytes()) == json.loads(result.out)


def test_default_drives_bare_inventory_without_fallback(config, monkeypatch, capsys):
    calls = []
    rows = [{"id": str(APP), "name": "Test app"}]

    class Session:
        async def open_doc(self, app):
            assert app == str(APP)
            return object()

    @asynccontextmanager
    async def direct(url, cert_dir, *, app=None, **_):
        assert (url, cert_dir) == ("wss://engine.invalid:4747", Path("/unused"))
        calls.append(app)
        yield Session()

    async def list_apps(_session):
        return rows

    async def list_sheets(_session, _doc):
        return [{"id": "overview", "title": "Overview"}]

    async def list_fields(_session, _doc):
        return ["Field"]

    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not fall back"))
    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inspection, "list_apps", list_apps)
    monkeypatch.setattr(inspection, "list_sheets", list_sheets)
    monkeypatch.setattr(inspection, "list_fields", list_fields)
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["apps", "--match", "test"]) == 0
    assert json.loads(capsys.readouterr().out) == rows
    assert main(["sheets", "--app-name", "Test app"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "overview"
    assert main(["fields", str(APP), "--table"]) == 0
    assert capsys.readouterr().out == "FIELD\nField\n"
    assert main(["apps", "--source", "qrs"]) == 1
    assert "--connection" in capsys.readouterr().err
    assert main(["fields"]) == 1
    assert "app UUID" in capsys.readouterr().err
    assert calls == [None, None, APP, APP]
    (config / "config.toml").unlink()
    assert main(["apps"]) == 1
    assert "No qlix profile file" in capsys.readouterr().err
    assert calls == [None, None, APP, APP]


def test_explicit_broker_overrides_setup_and_legacy_env_is_only_a_default(
    config, monkeypatch, capsys
):
    calls = []

    def ask(name, **request):
        calls.append((name, request["op"]))
        return []

    monkeypatch.setattr(broker, "ask", ask)
    assert main(["apps"]) == 0
    assert main(["setup", "--profile", "work"]) == 0
    assert main(["apps", "--connection", "explicit", "--source", "qrs"]) == 0
    assert main(["setup", "--connection", "chosen"]) == 0
    assert main(["apps"]) == 0
    (config / "inventory.json").write_text("invalid")
    assert main(["apps"]) == 1
    assert "Invalid inventory preference" in capsys.readouterr().err
    assert main(["apps", "--connection", "explicit"]) == 0
    assert calls == [
        ("legacy", "apps"),
        ("explicit", "qrs_apps"),
        ("chosen", "apps"),
        ("explicit", "apps"),
    ]
