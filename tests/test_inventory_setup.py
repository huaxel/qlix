import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from qlix import broker, inventory_setup
from qlix.cli import main
from qlix.engine import certificate, chrome_cdp, inspection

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


def test_model_uses_the_saved_default(config, monkeypatch, capsys):
    from qlix import model as model_module

    seen = []

    @asynccontextmanager
    async def direct(url, cert_dir, *, app=None, **_):
        seen.append((url, str(cert_dir), app))

        class Session:
            async def open_doc(self, app_id):
                assert app_id == str(APP)
                return object()

        yield Session()

    async def read_model(_doc, *, transport, connection):
        return {"transport": transport, "connection": connection}

    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(model_module, "read_model", read_model)
    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not use a broker"))

    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["model", "--app", str(APP)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "transport": "direct-certificate",
        "connection": "work",
    }
    assert seen == [("wss://engine.invalid:4747", "/unused", APP)]

    monkeypatch.setattr(broker, "ask", lambda name, **_: {"transport": name})
    assert main(["setup", "--connection", "chosen"]) == 0
    capsys.readouterr()
    assert main(["model", "--app", str(APP)]) == 0
    assert json.loads(capsys.readouterr().out) == {"transport": "chosen"}


def test_inventory_uses_the_saved_default(config, monkeypatch, capsys):
    from qlix import app_inventory as inventory_module

    seen = []

    @asynccontextmanager
    async def direct(url, cert_dir, *, app=None, **_):
        seen.append((url, str(cert_dir), app))

        class Session:
            async def open_doc(self, app_id):
                assert app_id == str(APP)
                return object()

        yield Session()

    async def read_inventory(_session, _doc, *, transport, connection):
        return {"transport": transport, "connection": connection}

    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inventory_module, "read_inventory", read_inventory)
    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not use a broker"))

    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["inventory", "--app", str(APP)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "transport": "direct-certificate",
        "connection": "work",
    }
    assert seen == [("wss://engine.invalid:4747", "/unused", APP)]

    monkeypatch.setattr(
        broker, "ask", lambda name, **request: {"op": request["op"], "connection": name}
    )
    assert main(["setup", "--connection", "chosen"]) == 0
    capsys.readouterr()
    assert main(["inventory", "--app", str(APP)]) == 0
    assert json.loads(capsys.readouterr().out) == {"op": "app_inventory", "connection": "chosen"}
    assert main(["inventory", "--app", str(APP), "--connection", "x", "--profile", "y"]) == 1
    assert "--connection cannot be combined" in capsys.readouterr().err


def test_broker_only_commands_follow_the_saved_default(config, monkeypatch, capsys, tmp_path):
    seen = []
    bundle = {"snapshot": {"inspectionConflicts": []}, "library": {}, "state": {}}

    def ask(name, **request):
        seen.append((name, request["op"]))
        if request["op"] == "inspect":
            return bundle
        if request["op"] == "qrs_masters":
            return {"appId": str(APP), "masters": {}}
        if request["op"] == "check_script":
            return {"valid": True, "errors": 0, "scriptSha256": "0" * 64}
        return {"scriptSha256": "0" * 64}

    monkeypatch.setattr(broker, "ask", ask)
    assert main(["setup", "--connection", "chosen"]) == 0
    capsys.readouterr()
    script = tmp_path / "a.qvs"
    script.write_text("LOAD 1;\n")
    assert main(["script-hash", "--app", str(APP)]) == 0
    assert main(["inspect", "--app", str(APP), "--output-dir", str(tmp_path / "out")]) == 0
    assert main(["masters", "--app", str(APP), "--output", str(tmp_path / "m.json")]) == 0
    assert main(["use", str(APP), "--context", "t1"]) == 0
    assert main(["script", "check", str(script)]) == 0
    assert main(["script-hash", "--app", str(APP), "--connection", "explicit"]) == 0
    capsys.readouterr()
    assert [name for name, _ in seen] == ["chosen"] * 5 + ["explicit"]
    assert [op for _, op in seen] == [
        "script_hash",
        "inspect",
        "qrs_masters",
        "use",
        "check_script",
        "script_hash",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["inspect", "--app", "APP", "--output-dir", "OUT"],
        ["script-hash", "--app", "APP"],
        ["masters", "--app", "APP", "--output", "OUT.json"],
        ["use", "APP", "--context", "t1"],
        ["script", "check", "LOAD.qvs"],
        ["script", "plan", "LOAD.qvs", "--app", "APP", "--output", "OUT.json"],
    ],
)
def test_pem_default_makes_broker_only_commands_refuse(argv, config, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not contact a broker"))
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    script = tmp_path / "LOAD.qvs"
    script.write_text("LOAD 1;\n")
    resolved = [
        str(tmp_path / "out")
        if item == "OUT"
        else str(tmp_path / "out.json")
        if item == "OUT.json"
        else str(APP)
        if item == "APP"
        else str(script)
        if item == "LOAD.qvs"
        else item
        for item in argv
    ]
    assert main(resolved) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "PEM profile 'work'" in error and "--connection NAME" in error
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "out.json").exists()


def test_show_reports_the_source_of_the_effective_default(config, monkeypatch, capsys):
    path = config / "inventory.json"
    assert main(["setup", "--show"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "source": "environment",
        "transport": "broker",
        "name": "legacy",
        "path": str(path),
    }
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["setup", "--show"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "source": "setup",
        "transport": "direct",
        "name": "work",
        "path": str(path),
    }
    monkeypatch.delenv("QLIK_CONNECTION")
    assert main(["setup", "--clear"]) == 0
    assert json.loads(capsys.readouterr().out) == {"removed": True, "path": str(path)}
    assert not path.exists()
    assert main(["setup", "--show"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "source": "builtin",
        "transport": "broker",
        "name": "default",
        "path": str(path),
    }


def test_clear_is_idempotent_and_leaves_profiles_alone(config, monkeypatch, capsys):
    assert main(["setup", "--clear"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "removed": False,
        "path": str(config / "inventory.json"),
    }
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["setup", "--clear"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True
    assert (config / "config.toml").read_bytes() == PROFILE


def test_show_and_clear_do_not_combine_with_a_selection():
    for flags in (["--show", "--profile", "work"], ["--clear", "--connection", "work"]):
        with pytest.raises(SystemExit) as exc:
            main(["setup", *flags])
        assert exc.value.code == 2


def test_show_reports_an_invalid_saved_default_instead_of_hiding_it(config, capsys):
    (config / "inventory.json").write_text("{}")
    assert main(["setup", "--show"]) == 1
    assert "Invalid inventory preference" in json.loads(capsys.readouterr().err)["error"]


def test_use_remembers_an_app_for_a_pem_profile(config, monkeypatch, capsys):
    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not ask a broker"))
    monkeypatch.setattr(certificate, "certificate_session", lambda *a, **k: pytest.fail("no TLS"))
    assert main(["use", str(APP), "--profile", "work"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "transport": "direct",
        "name": "work",
        "app": str(APP),
    }
    preference = config / "inventory.json"
    assert json.loads(preference.read_bytes()) == {
        "transport": "direct",
        "name": "work",
        "app": str(APP),
    }
    assert preference.stat().st_mode & 0o777 == 0o600
    assert (config / "config.toml").read_bytes() == PROFILE


def test_remembered_app_drives_bare_sheets_and_fields(config, monkeypatch, capsys):
    other = UUID("00000000-0000-4000-8000-000000000002")
    calls = []

    class Session:
        async def open_doc(self, app):
            calls.append(app)
            return object()

    @asynccontextmanager
    async def direct(url, cert_dir, *, app=None, **_):
        yield Session()

    async def list_sheets(_session, _doc):
        return [{"id": "overview", "title": "Overview"}]

    async def list_fields(_session, _doc):
        return ["Field"]

    monkeypatch.setattr(broker, "ask", lambda *a, **k: pytest.fail("must not fall back"))
    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inspection, "list_sheets", list_sheets)
    monkeypatch.setattr(inspection, "list_fields", list_fields)
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["use", str(APP)]) == 0
    capsys.readouterr()
    assert main(["sheets"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "overview"
    assert main(["fields"]) == 0
    assert json.loads(capsys.readouterr().out) == ["Field"]
    # An explicit app still wins over the remembered one, so one remembered app
    # never becomes the only app a shell can read.
    assert main(["sheets", str(other)]) == 0
    capsys.readouterr()
    assert calls == [str(APP), str(APP), str(other)]


def test_show_reports_a_remembered_app_until_it_is_cleared(config, capsys):
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["use", str(APP)]) == 0
    capsys.readouterr()
    assert main(["setup", "--show"]) == 0
    assert json.loads(capsys.readouterr().out)["app"] == str(APP)
    assert main(["setup", "--clear"]) == 0
    capsys.readouterr()
    assert main(["setup", "--show"]) == 0
    assert "app" not in json.loads(capsys.readouterr().out)


def test_use_refuses_a_broker_context_for_a_pem_profile(config, capsys):
    assert main(["setup", "--profile", "work"]) == 0
    capsys.readouterr()
    assert main(["use", str(APP), "--context", "t1"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--context" in error and "PEM profile 'work'" in error
    assert json.loads((config / "inventory.json").read_bytes()) == {
        "transport": "direct",
        "name": "work",
    }


def test_use_rejects_two_transports_before_doing_anything():
    with pytest.raises(SystemExit) as exc:
        main(["use", str(APP), "--profile", "work", "--connection", "work"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "saved",
    [
        {"transport": "direct", "name": "work", "app": "not-a-uuid"},
        {"transport": "direct", "name": "work", "app": ""},
        {"transport": "direct", "name": "work", "app": 7},
        {"transport": "direct", "name": "work", "app": str(APP), "extra": 1},
    ],
)
def test_an_invalid_remembered_app_is_reported_not_ignored(saved, config, capsys):
    (config / "inventory.json").write_text(json.dumps(saved))
    assert main(["setup", "--show"]) == 1
    assert "Invalid inventory preference" in json.loads(capsys.readouterr().err)["error"]


@pytest.mark.parametrize("interactive", [False, True])
def test_setup_hub_url_reuses_ready_session_without_launching(
    config, monkeypatch, capsys, interactive
):
    url = "https://example.invalid/azure/hub/"
    (config / "config.toml").unlink()
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [
            {"url": "https://example.invalid/azure", "state": "ready", "name": "office"},
            {"url": "https://example.invalid/other", "state": "ready", "name": "other"},
        ],
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: interactive)
    monkeypatch.setattr("builtins.input", lambda: url if interactive else pytest.fail("prompted"))
    assert main(["setup"] if interactive else ["setup", url]) == 0
    captured = capsys.readouterr()
    assert "Reusing" in captured.err and "Broker name" not in captured.err
    assert (
        json.loads(captured.out)
        == json.loads((config / "inventory.json").read_bytes())
        == {"transport": "broker", "name": "office"}
    )


def test_failed_setup_login_preserves_previous_preference(config, monkeypatch, capsys):
    assert main(["setup", "--profile", "work"]) == 0
    before = (config / "inventory.json").read_bytes()
    capsys.readouterr()

    from qlix import inventory_setup

    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [{"url": "https://example.invalid", "state": "signing-in", "name": "office"}],
    )
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)
    monkeypatch.setattr(inventory_setup, "_discover_chrome_cdp", lambda: None)
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    assert main(["setup", "https://example.invalid/hub/"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "'office' is signing-in" in error
    assert "Finish sign-in" in error
    assert "qlix disconnect" not in error
    assert (config / "inventory.json").read_bytes() == before


def _record_start(monkeypatch) -> list[tuple[str, str]]:
    started: list[tuple[str, str]] = []

    def start(name, url, **_):
        started.append((name, url))
        return {"name": name, "state": "ready"}

    monkeypatch.setattr(broker, "start", start)
    return started


def test_setup_url_keeps_the_name_already_serving_the_endpoint(config, monkeypatch):
    (config / "config.toml").unlink()
    started = _record_start(monkeypatch)
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [{"name": "default", "url": "https://example.invalid/azure", "state": "ready"}],
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _u: ("123-1", "A" * 32)
    )
    assert (
        main(["setup", "https://example.invalid/azure/hub/", "--backend", "terminal-browser"]) == 0
    )
    assert started == [("default", "https://example.invalid/azure")]


def test_setup_url_names_second_endpoint_without_rebinding_default(config, monkeypatch, capsys):
    (config / "config.toml").unlink()
    started = _record_start(monkeypatch)
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [{"name": "default", "url": "https://example.invalid/other", "state": "ready"}],
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _u: ("123-1", "A" * 32)
    )
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 0
    captured = capsys.readouterr()
    assert started == [("example-invalid-azure", "https://example.invalid/azure")]
    assert "example-invalid-azure" in captured.err
    assert (
        json.loads(captured.out)
        == json.loads((config / "inventory.json").read_bytes())
        == {"transport": "broker", "name": "example-invalid-azure"}
    )


def test_setup_url_suffixes_a_taken_derived_name(config, monkeypatch, capsys):
    (config / "config.toml").unlink()
    started = _record_start(monkeypatch)
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [
            {"name": "default", "url": "https://example.invalid/other", "state": "ready"},
            {"name": "example-invalid-azure", "url": "https://elsewhere.invalid", "state": "ready"},
        ],
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _u: ("123-1", "A" * 32)
    )
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "transport": "broker",
        "name": "example-invalid-azure-2",
    }
    assert started == [("example-invalid-azure-2", "https://example.invalid/azure")]


def test_setup_url_derived_name_is_valid_for_long_hosts(config, monkeypatch, capsys):
    (config / "config.toml").unlink()
    started = _record_start(monkeypatch)
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [{"name": "default", "url": "https://example.invalid/other", "state": "ready"}],
    )
    monkeypatch.setattr(
        inventory_setup, "_discover_terminal_browser", lambda _u: ("123-1", "A" * 32)
    )
    host = "a" * 60 + ".invalid"
    assert main(["setup", f"https://{host}/azure/hub/"]) == 0
    assert len(started) == 1
    name = started[0][0]
    assert name != "default"
    assert broker.checked_name(name) == name


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/hub/",
        "https://user:secret@example.invalid/hub/",
        "https://example.invalid/azure/hub/?token=secret",
        "https://example.invalid/sense/app/id",
    ],
)
def test_setup_rejects_bad_urls_before_browser(config, monkeypatch, capsys, url):
    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    assert main(["setup", url]) == 1
    assert "secret" not in capsys.readouterr().err
    assert not (config / "inventory.json").exists()


def test_setup_reports_the_selected_cdp_candidate(config, monkeypatch, capsys):
    from qlix import inventory_setup

    url = "https://example.invalid/azure/hub/my/work"
    started = []
    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)
    monkeypatch.setattr(
        inventory_setup,
        "_discover_chrome_cdp",
        lambda: ("ws://127.0.0.1:1/devtools/browser/x", "Microsoft Edge"),
    )

    def fake_start(
        name,
        endpoint,
        *,
        wait=False,
        backend=None,
        browser=None,
        target=None,
        chrome_cdp_url=None,
        chrome_hub_url=None,
    ):
        started.append((endpoint, backend, chrome_cdp_url, chrome_hub_url))
        return {"name": name, "state": "ready", "backend": backend}

    monkeypatch.setattr(broker, "start", fake_start)
    assert main(["setup", url]) == 0
    captured = capsys.readouterr()
    assert "Connecting with chrome-cdp (selected candidate: Microsoft Edge)" in captured.err
    assert started == [
        ("https://example.invalid/azure", "chrome-cdp", "ws://127.0.0.1:1/devtools/browser/x", url)
    ]
    assert json.loads(captured.out) == {"transport": "broker", "name": "default"}


def test_setup_refuses_a_backend_whose_extra_is_missing_before_announcing(
    config, monkeypatch, capsys
):
    """A 'Connecting with…' line would advertise a broker that is never started."""
    from qlix import inventory_setup

    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)
    monkeypatch.setattr(
        inventory_setup,
        "_discover_chrome_cdp",
        lambda: ("ws://127.0.0.1:1/devtools/browser/x", "Chrome"),
    )
    monkeypatch.setattr(broker, "_module_available", lambda _m: False)
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("started a broker"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    captured = capsys.readouterr()
    assert "Connecting with" not in captured.err
    error = json.loads(captured.err)["error"]
    assert "needs the optional dependency websockets" in error
    assert "--backend terminal-browser" in error
    assert not (config / "inventory.json").exists()


def test_setup_names_a_derived_connection_in_the_call_that_attaches_chrome(
    config, monkeypatch, capsys
):
    from qlix import inventory_setup

    started: list[dict[str, object]] = []
    discoveries: list[str] = []
    # `default` already serves another proxy, so this endpoint needs a derived name.
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [{"name": "default", "url": "https://example.invalid/other", "state": "ready"}],
    )
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)

    def fake_discover() -> tuple[str, str]:
        discoveries.append("Microsoft Edge")
        return "ws://127.0.0.1:1/devtools/browser/x", "Microsoft Edge"

    monkeypatch.setattr(inventory_setup, "_discover_chrome_cdp", fake_discover)

    def fake_start(
        name,
        endpoint,
        *,
        wait=False,
        backend=None,
        browser=None,
        target=None,
        chrome_cdp_url=None,
        chrome_hub_url=None,
    ):
        started.append(
            {
                "name": name,
                "endpoint": endpoint,
                "wait": wait,
                "backend": backend,
                "browser": browser,
                "target": target,
                "chrome_cdp_url": chrome_cdp_url,
                "chrome_hub_url": chrome_hub_url,
            }
        )
        return {"name": name, "state": "ready", "backend": backend}

    monkeypatch.setattr(broker, "start", fake_start)
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 0
    captured = capsys.readouterr()
    # One call carries both decisions: the derived name and the discovered Chrome
    # endpoint the user just offered, so naming never costs a second attachment.
    assert started == [
        {
            "name": "example-invalid-azure",
            "endpoint": "https://example.invalid/azure",
            "wait": True,
            "backend": "chrome-cdp",
            "browser": None,
            "target": None,
            "chrome_cdp_url": "ws://127.0.0.1:1/devtools/browser/x",
            "chrome_hub_url": "https://example.invalid/azure/hub/",
        }
    ]
    assert discoveries == ["Microsoft Edge"]
    assert "example-invalid-azure" in captured.err
    assert "selected candidate: Microsoft Edge" in captured.err
    # The endpoint is passed to the broker, not printed as an identity claim.
    assert "ws://127.0.0.1:1" not in captured.err
    assert (
        json.loads(captured.out)
        == json.loads((config / "inventory.json").read_bytes())
        == {"transport": "broker", "name": "example-invalid-azure"}
    )


def _two_running_browsers(tmp_path, monkeypatch):
    from qlix.engine import chrome_cdp

    paths = []
    for name, port in (("chrome", 9701), ("brave", 9702)):
        path = tmp_path / name / "DevToolsActivePort"
        path.parent.mkdir(parents=True)
        path.write_text(f"{port}\n/devtools/browser/{name}\n", encoding="utf-8")
        paths.append(path)
    monkeypatch.setattr(
        chrome_cdp,
        "_devtools_active_port_candidates",
        lambda: [("Google Chrome", paths[0]), ("Brave", paths[1])],
    )
    monkeypatch.setattr(chrome_cdp, "_port_open", lambda *a, **k: True)


def test_setup_asks_for_an_override_when_discovery_is_ambiguous(
    config, monkeypatch, capsys, tmp_path
):
    from qlix import inventory_setup

    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)
    monkeypatch.delenv("QLIX_CHROME_CDP_URL", raising=False)
    _two_running_browsers(tmp_path, monkeypatch)
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("picked a browser"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "Google Chrome" in error and "Brave" in error
    assert "QLIX_CHROME_CDP_URL" in error
    assert not (config / "inventory.json").exists()


def test_setup_reports_an_invalid_cdp_override(config, monkeypatch, capsys):
    from qlix import inventory_setup

    monkeypatch.setattr(broker, "connections", lambda: [])
    monkeypatch.setattr(inventory_setup, "_discover_terminal_browser", lambda _u: None)
    monkeypatch.setattr(
        chrome_cdp, "_devtools_active_port_candidates", lambda: pytest.fail("read profiles")
    )
    monkeypatch.setenv("QLIX_CHROME_CDP_URL", "ws://192.0.2.10:9222/devtools/browser/abc")
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("attached anyway"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    assert "loopback" in json.loads(capsys.readouterr().err)["error"]
    assert not (config / "inventory.json").exists()


def test_setup_reports_a_lone_failed_broker_instead_of_ambiguity(config, monkeypatch, capsys):
    (config / "config.toml").unlink()
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [
            {
                "url": "https://example.invalid/azure",
                "state": "sign-in-failed",
                "name": "default",
                "reason": "CdpUnavailableError: Install qlix[direct] (websockets).",
            }
        ],
    )
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "No ready qlix connection" in error
    assert "https://example.invalid/azure" in error
    assert "'default' is sign-in-failed" in error
    assert "Install qlix[direct]" in error
    assert "qlix disconnect default" in error
    assert not (config / "inventory.json").exists()


def test_setup_labels_a_backend_failure_as_a_report_not_a_remedy(config, monkeypatch, capsys):
    """A stale chrome-cdp broker must not present a Chrome-only dependency as the fix."""
    (config / "config.toml").unlink()
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [
            {
                "url": "https://example.invalid/azure",
                "state": "sign-in-failed",
                "name": "default",
                "backend": "chrome-cdp",
                "reason": "CdpUnavailableError: Install qlix[direct] (websockets).",
            }
        ],
    )
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "It reported: CdpUnavailableError" in error
    assert "may not apply to another" in error
    assert "came from the chrome-cdp backend" in error
    assert "--backend terminal-browser" in error
    assert "qlix disconnect default" in error


def test_setup_names_the_brokers_that_make_reuse_ambiguous(config, monkeypatch, capsys):
    (config / "config.toml").unlink()
    monkeypatch.setattr(
        broker,
        "connections",
        lambda: [
            {"url": "https://example.invalid/azure", "state": "ready", "name": "office"},
            {"url": "https://example.invalid/azure", "state": "signing-in", "name": "home"},
        ],
    )
    monkeypatch.setattr(broker, "start", lambda *a, **k: pytest.fail("opened browser"))
    assert main(["setup", "https://example.invalid/azure/hub/"]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "Several qlix connections serve https://example.invalid/azure" in error
    assert "'home'" in error and "'office'" in error
    assert "qlix disconnect" not in error
    assert not (config / "inventory.json").exists()
