import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from qlix import broker, metadata_cache
from qlix.cli import main
from qlix.engine import certificate, inspection

APP = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    cache_home = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.delenv("QLIX_CACHE_TTL", raising=False)
    return cache_home / "qlix" / "metadata"


def test_cache_status_and_clean_do_not_create_dir_when_absent(isolated_cache, capsys):
    assert not isolated_cache.exists()
    assert main(["cache", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status == {
        "path": str(isolated_cache),
        "exists": False,
        "entries": 0,
        "bytes": 0,
        "defaultTtlSeconds": 0.0,
    }
    assert not isolated_cache.exists()

    assert main(["cache", "clean"]) == 0
    cleaned = json.loads(capsys.readouterr().out)
    assert cleaned["removedEntries"] == 0
    assert cleaned["removedBytes"] == 0
    assert not isolated_cache.exists()


def test_cache_permissions_expiry_prune_and_symlink_refusal(isolated_cache, tmp_path):
    key = metadata_cache.cache_key({"op": "apps", "transport": "broker", "connection": "work"})
    entry = metadata_cache.write_entry(key, [{"id": str(APP), "name": "Secret"}], now=1000.0)
    assert isolated_cache.stat().st_mode & 0o777 == 0o700
    assert entry.stat().st_mode & 0o777 == 0o600
    assert "Secret" not in entry.name
    assert str(APP) not in entry.name

    assert metadata_cache.read_entry(key, ttl=60.0, now=1050.0) == (
        True,
        [{"id": str(APP), "name": "Secret"}],
    )
    assert metadata_cache.read_entry(key, ttl=60.0, now=1061.0) == (False, None)
    assert metadata_cache.read_entry(key, ttl=0.0, now=1000.0) == (False, None)

    fresh_key = metadata_cache.cache_key({"op": "fields", "app": str(APP)})
    metadata_cache.write_entry(fresh_key, ["Amount"], now=2000.0)
    corrupt = isolated_cache / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")

    pruned = metadata_cache.prune(max_age=500.0, now=2100.0)
    assert pruned["removedEntries"] == 2
    assert pruned["remainingEntries"] == 1
    assert not entry.exists()
    assert not corrupt.exists()

    cleaned = metadata_cache.clean()
    assert cleaned["removedEntries"] == 1
    assert metadata_cache.status()["entries"] == 0

    # Refuse symlinked cache directory.
    target = tmp_path / "elsewhere"
    target.mkdir()
    isolated_cache.rmdir()
    isolated_cache.symlink_to(target)
    with pytest.raises(ValueError, match="symlinked cache path"):
        metadata_cache.status()


def test_broker_inventory_cache_opt_in_ttl_and_no_cache(isolated_cache, monkeypatch, capsys):
    calls = 0
    rows = [{"id": str(APP), "name": "Sales"}]
    broker_state = {"name": "work", "url": "https://a.invalid", "pid": 1001, "state": "ready"}

    def fake_ask(connection, **kwargs):
        nonlocal calls
        if kwargs.get("op") == "status":
            return dict(broker_state)
        calls += 1
        return rows

    monkeypatch.setattr(broker, "ask", fake_ask)

    # Default (TTL 0): never caches or creates cache directory.
    assert main(["apps", "--connection", "work"]) == 0
    assert main(["apps", "--connection", "work"]) == 0
    capsys.readouterr()
    assert calls == 2
    assert not isolated_cache.exists()

    # With --cache-ttl: populates once, reuses on second call for same broker session.
    assert main(["apps", "--connection", "work", "--cache-ttl", "300"]) == 0
    assert json.loads(capsys.readouterr().out) == rows
    assert main(["apps", "--connection", "work", "--cache-ttl", "300"]) == 0
    assert json.loads(capsys.readouterr().out) == rows
    assert calls == 3

    # Reconnecting the same alias to another URL or PID must NOT reuse stale cache.
    broker_state["pid"] = 2002
    assert main(["apps", "--connection", "work", "--cache-ttl", "300"]) == 0
    capsys.readouterr()
    assert calls == 4

    broker_state["url"] = "https://b.invalid"
    assert main(["apps", "--connection", "work", "--cache-ttl", "300"]) == 0
    capsys.readouterr()
    assert calls == 5

    # Mutable remembered-app context (`sheets` without explicit UUID) must bypass cache.
    assert main(["sheets", "--connection", "work", "--context", "t1", "--cache-ttl", "300"]) == 0
    assert main(["sheets", "--connection", "work", "--context", "t1", "--cache-ttl", "300"]) == 0
    capsys.readouterr()
    assert calls == 7

    # With QLIX_CACHE_TTL and --no-cache: bypasses cache.
    monkeypatch.setenv("QLIX_CACHE_TTL", "300")
    assert main(["apps", "--connection", "work", "--no-cache"]) == 0
    capsys.readouterr()
    assert calls == 8

    # `qlix cache clean` invalidates cached entries.
    assert main(["cache", "clean"]) == 0
    assert json.loads(capsys.readouterr().out)["removedEntries"] == 3
    assert main(["apps", "--connection", "work"]) == 0
    capsys.readouterr()
    assert calls == 9


def test_cache_hardening_nan_relative_xdg_permissions_and_key(isolated_cache, monkeypatch):
    # NaN storedAt must never be treated as a cache hit.
    key = "c" * 64
    entry = metadata_cache.write_entry(key, ["ok"], now=1000.0)
    entry.write_text(
        '{"schemaVersion": 1, "storedAt": NaN, "data": ["poison"]}\n', encoding="utf-8"
    )
    assert metadata_cache.read_entry(key, ttl=3600.0, now=1000.0) == (False, None)

    # Group/world-readable cache file is refused on read.
    entry = metadata_cache.write_entry(key, ["ok"], now=1000.0)
    entry.chmod(0o644)
    assert metadata_cache.read_entry(key, ttl=3600.0, now=1000.0) == (False, None)
    entry.chmod(0o600)

    # Group/world-accessible cache directory is refused on read and status.
    isolated_cache.chmod(0o755)
    with pytest.raises(ValueError, match="group/world-accessible"):
        metadata_cache.read_entry(key, ttl=3600.0, now=1000.0)
    with pytest.raises(ValueError, match="group/world-accessible"):
        metadata_cache.status()
    isolated_cache.chmod(0o700)

    # Non-hex cache keys are rejected.
    with pytest.raises(ValueError, match="64-character lowercase hex"):
        metadata_cache.write_entry("../escape", ["bad"])

    # Relative XDG_CACHE_HOME is rejected.
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    with pytest.raises(ValueError, match="XDG_CACHE_HOME must be an absolute path"):
        metadata_cache.status()


def test_direct_inventory_cache_reuses_apps_and_sheets(
    isolated_cache, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "qlix"
    config.mkdir()
    (config / "config.toml").write_text(
        '[direct.work]\nengine_url = "wss://private.invalid:4747"\ncert_dir = "/private"\n'
        'user_directory = "dir"\nuser_id = "user"\n',
        encoding="utf-8",
    )
    calls: list[str] = []

    class Session:
        async def open_doc(self, app):
            return app

    @asynccontextmanager
    async def direct(url, cert_dir, *, app=None, **_):
        assert Path(cert_dir) == Path("/private")
        yield Session()

    async def list_apps(_session):
        calls.append("apps")
        return [{"id": str(APP), "name": "Finance"}]

    async def list_sheets(_session, _doc):
        calls.append("sheets")
        return [{"id": "s1", "title": "Overview"}]

    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inspection, "list_apps", list_apps)
    monkeypatch.setattr(inspection, "list_sheets", list_sheets)

    monkeypatch.setenv("QLIX_CACHE_TTL", "300")
    assert main(["direct", "--profile", "work", "apps"]) == 0
    capsys.readouterr()
    # Filtering cached apps works locally without another Engine call.
    assert main(["direct", "--profile", "work", "apps", "--match", "fin"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": str(APP), "name": "Finance"}]
    assert calls == ["apps"]

    # Sheets lookup by --app-name reuses cached apps list and caches sheets.
    assert main(["direct", "--profile", "work", "sheets", "--app-name", "Finance"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "s1", "title": "Overview"}]
    assert main(["direct", "--profile", "work", "sheets", str(APP)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "s1", "title": "Overview"}]
    assert calls == ["apps", "sheets"]


def test_direct_cache_key_includes_cert_dir(isolated_cache, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "qlix"
    config.mkdir()
    config_path = config / "config.toml"
    template = (
        '[direct.work]\nengine_url = "wss://private.invalid:4747"\ncert_dir = "{cert}"\n'
        'user_directory = "dir"\nuser_id = "user"\n'
    )
    config_path.write_text(template.format(cert="/first"), encoding="utf-8")
    calls: list[str] = []

    class Session:
        pass

    @asynccontextmanager
    async def direct(_url, cert_dir, *, app=None, **_):
        calls.append(str(cert_dir))
        yield Session()

    async def list_apps(_session):
        return [{"id": str(APP), "name": "Finance"}]

    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inspection, "list_apps", list_apps)
    monkeypatch.setenv("QLIX_CACHE_TTL", "300")
    assert main(["direct", "--profile", "work", "apps"]) == 0
    capsys.readouterr()
    config_path.write_text(template.format(cert="/second"), encoding="utf-8")
    assert main(["direct", "--profile", "work", "apps"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": str(APP), "name": "Finance"}]
    assert calls == ["/first", "/second"]


def test_cache_cli_tty_formatting(isolated_cache, monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    assert main(["cache", "status"]) == 0
    out = capsys.readouterr().out
    assert "cache directory:" in out
    assert "0 entries" in out
    assert "disabled (0s)" in out
    assert "\x1b" not in out

    metadata_cache.write_entry("a" * 64, [1, 2, 3], now=10.0)
    metadata_cache.write_entry("b" * 64, [4, 5, 6], now=10.0)
    assert main(["cache", "status"]) == 0
    assert "2 entries" in capsys.readouterr().out

    assert main(["cache", "prune", "--max-age", "0"]) == 0
    assert "pruned: removed 2 entries" in capsys.readouterr().out

    assert main(["cache", "clean"]) == 0
    assert "cleaned: removed 0 entries" in capsys.readouterr().out
