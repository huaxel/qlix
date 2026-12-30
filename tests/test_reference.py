import json
from hashlib import sha256

import pytest

from qlix.cli import main
from qlix.engine.client import QlikEngineError
from qlix.engine.functions import read_function_catalogue
from qlix.reference import (
    FunctionEntry,
    Reference,
    ReferenceError,
    build_payload,
    dump_payload,
    import_engine_capture,
    load_reference,
    parse_arity,
    write_reference,
)


def sample_functions():
    return [
        {"name": "Rank", "group": "RNK", "signature": "dual Rank ([TOTAL] expr [, mode=0])"},
        {"name": "fAbs", "group": "NUM", "signature": "num fAbs (x)"},
    ]


def engine_functions():
    return [
        {
            "qName": item["name"],
            "qGroup": item["group"],
            "qSignature": item["signature"],
        }
        for item in sample_functions()
    ]


@pytest.mark.parametrize(
    ("signature", "expected"),
    [
        ("dual Rank ([TOTAL] expr [, mode=0 [, fmt=0]])", (1, 3)),
        ("dual Num# (text[, format_code[, decimal_sep[, thousands_sep]]])", (1, 4)),
        ("num Pi ()", (0, 0)),
        ("bool MatchesField (matching_field_name, ...)", (1, None)),
        ("str MatchingFields ([field_name[, containing_field_name[, ...]]])", (0, None)),
        ("any If (condition, then, else)", (3, 3)),
        ("dual Date (expr [, format_code])", (1, 2)),
        # Verbatim from a live GetFunctions (Engine 12.2561.21): stacked and [ALL]
        # aggregation modifiers, and slots prefixed with a type word.
        ("num Sum ([DISTINCT][ALL][TOTAL] expr)", (1, 1)),
        ("int Count ([DISTINCT][ALL][TOTAL] expr)", (1, 1)),
        ("num Max ([ALL][TOTAL] expr [, rank])", (1, 2)),
        ("num Fractile ([TOTAL][ALL][DISTINCT] expr, fraction)", (2, 2)),
        ("str Concat ([DISTINCT][TOTAL] string [, delimiter [, sort_weight]])", (1, 3)),
        ("dual FirstSortedValue ([DISTINCT][ALL][TOTAL] value, sort_weight [, rank])", (2, 3)),
        ("dual Column (int ColumnNo)", (1, 1)),
        (
            "bool InMonths (int n_months, timestamp, base_date, period_no "
            "[, first_month_of_year=1])",
            (4, 5),
        ),
        ("dual MonthsEnd (int n_months, date [, period_no = 0 [, first_month_of_year=1]])", (2, 4)),
    ],
)
def test_parse_arity_optional_and_variadic_groups(signature, expected):
    arity = parse_arity(signature)
    assert arity is not None
    assert (arity.minimum, arity.maximum) == expected


@pytest.mark.parametrize(
    "signature",
    [
        "statement",
        "dual Broken (",
        "dual Nested (a, f(b))",
        "dual Empty (a, )",
        "num Sum ([TOTAL [<fld{,fld}>]] expr)",
        "num Example (value[, fmt)",
        "num Example (x])",
        "num Example (x[y])",
        "num Example (x) or Example (x, y)",
        "num Example (x) description text",
        "num Example (text, format='a,b')",
        "num Example (x | y)",
        "num Example (x, ..., last)",
        "dual Aggr ([DISTINCT][NODISTINCT] expr, (dim_and_sort), ...)",
        "num Example (int a b)",
        "num Example (text format)",
    ],
)
def test_parse_arity_returns_none_when_unclear(signature):
    assert parse_arity(signature) is None


def test_build_payload_is_sorted_and_counted():
    payload = build_payload(sample_functions(), engine_version="12.2.0", synced_at="now")
    assert payload["kind"] == "qlix/function-reference"
    assert payload["engineVersion"] == "12.2.0"
    assert payload["functionCount"] == 2
    assert [item["name"] for item in payload["functions"]] == ["fAbs", "Rank"]
    assert json.loads(dump_payload(payload)) == payload


def test_build_payload_rejects_duplicates_and_empty_names():
    with pytest.raises(ReferenceError):
        build_payload(sample_functions() + sample_functions(), engine_version=None)
    with pytest.raises(ReferenceError):
        build_payload([{"name": " ", "group": "NUM", "signature": "x"}], engine_version=None)


def test_write_and_load_roundtrip(tmp_path):
    path = tmp_path / "functions.json"
    payload = build_payload(sample_functions(), engine_version="12.2.0", synced_at="now")
    write_reference(path, payload)
    reference = load_reference(path)
    assert reference.engine_version == "12.2.0"
    assert [entry.name for entry in reference.functions] == ["fAbs", "Rank"]
    assert reference.find("fabs") == FunctionEntry("fAbs", "NUM", "num fAbs (x)")
    assert reference.suggestions("abs")[0].name == "fAbs"
    # A second sync may replace the same file.
    write_reference(path, build_payload(sample_functions(), engine_version="12.3.0"))
    assert load_reference(path).engine_version == "12.3.0"


def test_write_refuses_unrelated_content(tmp_path):
    path = tmp_path / "functions.json"
    path.write_text('{"not": "a reference"}\n', encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_reference(
            path, build_payload(sample_functions(), engine_version=None, synced_at="now")
        )


def test_load_rejects_wrong_kind(tmp_path):
    path = tmp_path / "functions.json"
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "kind": "something/else",
                "syncedAt": "now",
                "functions": [{"name": "x", "group": "NUM", "signature": "num x ()"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ReferenceError):
        load_reference(path)


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def rpc(self, handle, method, params=None, timeout_ms=None):
        self.calls.append((handle, method))
        value = self.responses[method]
        if isinstance(value, Exception):
            raise value
        return value


async def test_read_function_catalogue_uses_global_handle():
    session = FakeSession(
        {
            "EngineVersion": {"qVersion": {"qComponentVersion": "12.2.0"}},
            "GetFunctions": {"qFunctions": engine_functions()},
        }
    )
    catalogue = await read_function_catalogue(session)
    assert catalogue["engineVersion"] == "12.2.0"
    assert len(catalogue["functions"]) == 2
    assert session.calls == [(-1, "EngineVersion"), (-1, "GetFunctions")]


async def test_read_function_catalogue_tolerates_missing_version():
    session = FakeSession(
        {
            "EngineVersion": QlikEngineError("unsupported"),
            "GetFunctions": {"qFunctions": engine_functions()},
        }
    )
    catalogue = await read_function_catalogue(session)
    assert catalogue["engineVersion"] is None


def test_reference_find_is_case_insensitive():
    reference = Reference(
        engine_version=None,
        synced_at="now",
        functions=(FunctionEntry("Num#", "NUMI", "dual Num# (text)"),),
    )
    assert reference.find("num#") is not None
    assert reference.find("missing") is None


def test_ref_sync_cli_writes_a_reference(tmp_path, monkeypatch, capsys):
    import qlix.broker as broker_module
    from qlix import inventory_setup

    monkeypatch.setattr(
        broker_module,
        "ask",
        lambda *args, **kwargs: {
            "engineVersion": "12.2.0",
            "functions": sample_functions(),
        },
    )
    monkeypatch.setattr(inventory_setup, "broker_name", lambda *args, **kwargs: "test")
    output = tmp_path / "functions.json"
    assert main(["ref", "sync", "--connection", "test", "-o", str(output)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["functionCount"] == 2
    assert report["engineVersion"] == "12.2.0"
    reference = load_reference(output)
    assert [entry.name for entry in reference.functions] == ["fAbs", "Rank"]


def test_ref_sync_direct_engine_error_is_a_cli_error(tmp_path, monkeypatch, capsys):
    from contextlib import asynccontextmanager

    from qlix.engine import certificate
    from qlix.engine.client import QlikEngineError

    config = tmp_path / "config"
    (config / "qlix").mkdir(parents=True)
    (config / "qlix" / "config.toml").write_text(
        '[direct.work]\nengine_url = "wss://engine.invalid:4747"\ncert_dir = "/private"\n'
        'user_directory = "dir"\nuser_id = "user"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))

    @asynccontextmanager
    async def failing_session(*_args, **_kwargs):
        raise QlikEngineError("Engine refused the function catalogue.")
        yield

    monkeypatch.setattr(certificate, "certificate_session", failing_session)
    output = tmp_path / "functions.json"
    assert main(["ref", "sync", "--profile", "work", "-o", str(output)]) == 1
    captured = capsys.readouterr()
    assert "Engine refused the function catalogue." in json.loads(captured.err)["error"]
    assert not output.exists()


@pytest.mark.parametrize("wrapped", [False, True])
def test_ref_import_replays_qix_capture_without_a_broker(tmp_path, monkeypatch, capsys, wrapped):
    monkeypatch.setattr("qlix.broker.ask", lambda *a, **k: pytest.fail("must run offline"))
    capture = tmp_path / "get-functions.json"
    result = {"qFunctions": engine_functions()}
    data = json.dumps({"jsonrpc": "2.0", "id": 7, "result": result} if wrapped else result).encode()
    capture.write_bytes(data)
    out = tmp_path / "reference.json"
    assert main(["ref", "import", str(capture), "--engine-version", "12.2.0", "-o", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["functionCount"] == 2
    assert report["captureSha256"] == sha256(data).hexdigest()
    loaded = load_reference(out)
    assert loaded.capture_sha256 == report["captureSha256"]
    assert loaded.engine_version == "12.2.0"

    assert main(["ref", "fn", "Abs", "--ref", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["suggestions"][0]["name"] == "fAbs"
    script = tmp_path / "script.qvs"
    script.write_text("LOAD fAbs(1, 2) AS x;", encoding="utf-8")
    assert main(["script", "lint", str(script), "--ref", str(out)]) == 2
    lint = json.loads(capsys.readouterr().out)
    assert lint["reference"]["captureSha256"] == report["captureSha256"]
    assert lint["reference"]["sha256"] == sha256(out.read_bytes()).hexdigest()
    assert lint["findings"][0]["code"] == "arity_mismatch"


@pytest.mark.parametrize(
    "data",
    [
        '{"jsonrpc":"2.0","error":{"message":"private diagnostic"}}',
        '{"result":{"qFunctions":[]}}',
        '{"qFunctions":[],"qFunctions":[]}',
        '{"qFunctions":[{"qName":"fAbs","qGroup":"NUM"}]}',
        '{"qDocList":[]}',
    ],
)
def test_ref_import_refuses_invalid_or_unrelated_engine_replies(tmp_path, data):
    capture = tmp_path / "get-functions.json"
    capture.write_text(data, encoding="utf-8")
    with pytest.raises(ReferenceError) as err:
        import_engine_capture(capture, engine_version="fixture")
    assert "private diagnostic" not in str(err.value)


def test_catalogue_rejects_duplicate_json_keys_in_reference(tmp_path):
    path = tmp_path / "functions.json"
    path.write_text(
        '{"schemaVersion":2,"schemaVersion":1,"kind":"qlix/function-reference"}', encoding="utf-8"
    )
    with pytest.raises(ReferenceError, match="strict UTF-8 JSON"):
        load_reference(path)
