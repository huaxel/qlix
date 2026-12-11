import json
import sys

import pytest

from qlix import broker
from qlix.cli import main

APP = "deadbeef-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000001"
ROWS = [{"id": APP.upper(), "name": "Target"}, {"id": OTHER, "name": "Other"}]


@pytest.fixture(autouse=True)
def isolate_inventory_preference(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))


@pytest.mark.parametrize("source", ["engine", "qrs"])
@pytest.mark.parametrize(
    ("selection", "expected"), [([], ROWS), ([APP], ROWS[:1]), (["--app", APP], ROWS[:1])]
)
def test_broker_apps_filters_locally(monkeypatch, capsys, source, selection, expected):
    def ask(name, **request):
        assert name == "work"
        assert request == {
            "op": "apps" if source == "engine" else "qrs_apps",
            "app": None,
            "context": None,
        }
        return ROWS

    monkeypatch.setattr(broker, "ask", ask)
    assert main(["apps", "--source", source, "--connection", "work", *selection]) == 0
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--match", "tArGeT"], ROWS[:1]),
        (["--match", "T.*"], []),
        ([APP, "--match", "Other"], []),
    ],
)
def test_app_search_is_literal_and_case_insensitive(monkeypatch, capsys, args, expected):
    def ask(name, **request):
        assert request == {"op": "apps", "app": None, "context": None}
        return ROWS

    monkeypatch.setattr(broker, "ask", ask)
    assert main(["apps", *args]) == 0
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize(
    ("command", "rows", "expected"),
    [
        (["apps"], [{"id": "id", "name": "Café\n\x1b[31m"}], "ID  APP\nid  Café\\n\\x1b[31m\n"),
        (["sheets", APP], [{"id": "s1", "title": "Title"}], "ID  SHEET\ns1  Title\n"),
        (["fields", APP], ["Name", "Other\tfield"], "FIELD\nName\nOther\\tfield\n"),
        (["apps", "--match", "absent"], ROWS, "ID  APP\n"),
    ],
)
def test_inventory_table_is_opt_in_and_escapes_control_characters(
    monkeypatch, capsys, command, rows, expected
):
    monkeypatch.setattr(broker, "ask", lambda *args, **kwargs: rows)
    assert main([*command, "--table"]) == 0
    assert capsys.readouterr().out == expected


def test_invisible_app_returns_empty_inventory(monkeypatch, capsys):
    monkeypatch.setattr(broker, "ask", lambda *args, **kwargs: ROWS[:1])
    assert main(["apps", OTHER]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("op", ["sheets", "fields"])
@pytest.mark.parametrize("selection", [[APP], ["--app", APP], ["--context", "my-task"]])
def test_broker_metadata_accepts_either_form_or_remembered_app(monkeypatch, capsys, op, selection):
    monkeypatch.delenv("QLIK_CONTEXT", raising=False)

    def ask(name, **request):
        context = "my-task" if selection[0] == "--context" else None
        assert request == {"op": op, "app": None if context else APP, "context": context}
        return []

    monkeypatch.setattr(broker, "ask", ask)
    assert main([op, *selection]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize(
    "args", [["direct", "sheets"], ["direct", "fields"], ["apps", APP, "--app", OTHER]]
)
def test_parser_requires_one_unambiguous_app_where_needed(args):
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize(
    ("tty", "flags", "table"),
    [(True, [], True), (False, [], False), (True, ["--json"], False), (False, ["--table"], True)],
)
def test_inventory_format_follows_stdout_with_explicit_overrides(
    monkeypatch, capsys, direct, tty, flags, table
):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(broker, "ask", lambda *args, **kwargs: ROWS)

    async def direct_read(args):
        return ROWS

    monkeypatch.setattr("qlix.cli._direct", direct_read)
    prefix = ["direct", "--profile", "work"] if direct else []
    assert main([*prefix, "apps", *flags]) == 0
    output = capsys.readouterr().out
    if table:
        assert output.splitlines()[0].split() == ["ID", "APP"]
        assert "Target" in output
    else:
        assert json.loads(output) == ROWS


def test_inventory_rejects_conflicting_formats(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["apps", "--table", "--json"])
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err
