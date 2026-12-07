import json
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from qlix import broker
from qlix.cli import main
from qlix.engine import certificate

APP = UUID("00000000-0000-4000-8000-000000000001")
OTHER = UUID("00000000-0000-4000-8000-000000000002")


@pytest.fixture(autouse=True)
def isolate_inventory_preference(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))


@pytest.mark.parametrize("mode", ["broker", "direct"])
@pytest.mark.parametrize("command", ["sheets", "fields"])
@pytest.mark.parametrize(
    ("rows", "error"),
    [
        ([{"id": str(APP), "name": "Café"}], None),
        ([{"id": str(APP), "name": "Café WIP"}], "No visible app"),
        ([{"id": str(APP), "name": "Café"}, {"id": str(OTHER), "name": "CAFÉ"}], "More than one"),
        ([{"id": "invalid", "name": "Café"}], "valid UUID"),
    ],
)
def test_read_by_unique_exact_name(mode, command, rows, error, monkeypatch, capsys):
    calls = []
    result = []

    def ask(connection, *, op, app, context):
        calls.append((op, app))
        return rows if op == "apps" else result

    @asynccontextmanager
    async def session(*args, app, **kwargs):
        calls.append(("open", app))
        try:
            yield
        finally:
            calls.append(("close", app))

    async def list_apps(_session):
        return rows

    async def list_metadata(_session, _doc):
        return result

    if mode == "broker":
        monkeypatch.setattr(broker, "ask", ask)
        prefix = []
        expected = [("apps", None)] + ([(command, str(APP))] if not error else [])
    else:
        from qlix.engine import inspection

        class Session:
            async def open_doc(self, app):
                calls.append(("doc", app))
                return object()

        @asynccontextmanager
        async def direct_session(*args, app=None, **kwargs):
            async with session(*args, app=app, **kwargs):
                yield Session()

        monkeypatch.setattr(certificate, "certificate_session", direct_session)
        monkeypatch.setattr(inspection, "list_apps", list_apps)
        monkeypatch.setattr(inspection, f"list_{command}", list_metadata)
        prefix = [
            "direct",
            "--engine-url",
            "wss://engine.invalid:4747",
            "--cert-dir",
            "/unused",
            "--user-directory",
            "dir",
            "--user-id",
            "user",
        ]
        expected = [("open", None), ("close", None)]
        if not error:
            expected += [("open", APP), ("doc", str(APP)), ("close", APP)]

    status = main([*prefix, command, "--app-name", "CAFÉ"])
    captured = capsys.readouterr()
    assert calls == expected
    if error:
        assert status == 1
        assert not captured.out
        assert error in json.loads(captured.err)["error"]
    else:
        assert status == 0
        assert json.loads(captured.out) == result


@pytest.mark.parametrize("flags", [["--app-name", "  "], [str(APP), "--app-name", "Café"]])
def test_invalid_name_selector_fails_in_parser(flags):
    with pytest.raises(SystemExit) as exc:
        main(["direct", "sheets", *flags])
    assert exc.value.code == 2
