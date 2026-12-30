import asyncio
import json
from contextlib import asynccontextmanager
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest

from qlix import app_reload
from qlix.engine import certificate
from qlix.engine.client import Document, QlikEngineError, QlikSessionLimitError
from qlix.engine.reload import ReloadUncertainError, reload_open_document
from qlix.policy import DirectProfile, ResolvedTarget

APP = UUID("00000000-0000-0000-0000-000000000001")
ENDPOINT = "wss://engine.invalid:4747"
SCRIPT = "LET x = 1;"


@pytest.mark.parametrize(
    "fault,stage,operations,error",
    [
        (None, "verified", ["reload", "save"], None),
        ("drift", None, [], app_reload.ReloadCheckError),
        ("setup_refused", None, [], QlikEngineError),
        ("journal_write_failed", None, [], OSError),
        ("script_changed_during_setup", None, [], app_reload.ReloadCheckError),
        ("model_changed_during_setup", None, [], app_reload.ReloadCheckError),
        ("reload_lost", "reload_attempted", ["reload"], ReloadUncertainError),
        ("reload_limited", "reload_attempted", ["reload"], ReloadUncertainError),
        ("unknown_diagnostics", "reload_attempted", ["reload"], ReloadUncertainError),
        ("missing_field", "reload_acknowledged", ["reload"], app_reload.ReloadCheckError),
        ("invalid_field", "reload_acknowledged", ["reload"], QlikEngineError),
        ("invalid_reopened_field", "save_acknowledged", ["reload", "save"], QlikEngineError),
        ("no_timestamp", "reload_acknowledged", ["reload"], app_reload.ReloadCheckError),
        ("save_lost", "save_attempted", ["reload", "save"], OSError),
        ("stale_reopen", "save_acknowledged", ["reload", "save"], app_reload.ReloadCheckError),
    ],
)
@pytest.mark.parametrize("first_reload", [False, True])
async def test_guarded_reload_phases(
    tmp_path, monkeypatch, fault, stage, operations, error, first_reload
):
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    target = ResolvedTarget(
        name="smoke",
        transport="direct",
        connection="work",
        app_id=APP,
        capabilities=frozenset({"reload"}),
        policy_path=tmp_path / "policy.toml",
        direct=DirectProfile(ENDPOINT, tmp_path, "TEST", "user"),
    )
    plan = {
        "target": {"appId": str(APP), "endpoint": ENDPOINT},
        "planHash": "test",
        "candidateScriptSha256": sha256(SCRIPT.encode()).hexdigest(),
    }
    calls = []
    opens = 0
    configured = False
    observed_running = asyncio.Event()
    timestamp = None if first_reload else "before"
    journal = tmp_path / "journal.json"
    claim = tmp_path / "first-reload.json" if first_reload else None

    async def get_script(session, handle):
        if fault == "drift" or (configured and fault == "script_changed_during_setup"):
            return "edited"
        return SCRIPT

    async def open_doc(app):
        assert app == str(APP)
        return Document(SimpleNamespace(rpc=rpc), 7, app)

    async def rpc(handle, method, params=None, timeout_ms=None):
        nonlocal configured, timestamp
        if method == "GetAppLayout":
            stamp = "before" if fault == "stale_reopen" and opens == 2 else timestamp
            return {
                "qLayout": {
                    "qLastReloadTime": stamp,
                    "qHasData": timestamp is not None,
                    "qIsOpenedWithoutData": False,
                }
            }
        if method == "GetTablesAndKeys":
            return {"qtr": [] if timestamp is None else [{"qName": "Smoke"}], "qk": []}
        if method == "GetField":
            assert handle == 7 and params == ["SmokeValue"]
            if fault == "missing_field":
                return {"qReturn": None}
            if fault == "invalid_field" or (fault == "invalid_reopened_field" and opens == 2):
                return {"qReturn": {"qHandle": -1}}
            return {"qReturn": {"qHandle": 42}}
        if method == "ConfigureReload":
            if fault == "setup_refused":
                raise QlikEngineError("setup unavailable")
            configured = True
            if fault == "model_changed_during_setup":
                timestamp = "another reload"
            return {}
        if method == "DoReloadEx":
            assert configured and json.loads(journal.read_text())["stage"] == "reload_attempted"
            if claim is not None:
                assert json.loads(claim.read_bytes())["status"] == "attempted"
            calls.append("reload")
            if fault == "reload_limited":
                raise QlikSessionLimitError("private refusal")
            if fault == "reload_lost":
                raise ConnectionError("lost reply")
            if fault is None:
                await observed_running.wait()
            if fault != "no_timestamp":
                timestamp = "after"
            if fault == "unknown_diagnostics":
                return {
                    "qResult": {"qSuccess": True, "qFailureData": {"otherDiagnostic": "private"}}
                }
            return {"qResult": {"qSuccess": True}}
        assert method == "GetProgress" and handle == -1 and params == [0]
        finished = fault is not None or observed_running.is_set()
        observed_running.set()
        return {"qProgressData": {"qFinished": finished, "qErrorData": []}}

    @asynccontextmanager
    async def session(endpoint, directory, *, app, **kwargs):
        nonlocal opens
        assert (endpoint, directory, app) == (ENDPOINT, tmp_path, APP)
        opens += 1
        yield SimpleNamespace(open_doc=open_doc, rpc=rpc)

    if fault == "journal_write_failed":

        def fail_journal(path, value, **kwargs):
            assert path == journal and value["stage"] == "reload_attempted" and configured
            raise OSError("could not install journal")

        monkeypatch.setattr(app_reload, "durable_json", fail_journal)

    messages = []

    async def reload(session, handle, **kwargs):
        await reload_open_document(session, handle, poll_seconds=0.005, timeout_seconds=2, **kwargs)

    async def save(session, handle):
        assert json.loads(journal.read_text())["stage"] == "save_attempted"
        calls.append("save")
        if fault == "save_lost":
            raise OSError("lost reply")

    monkeypatch.setattr(certificate, "certificate_session", session)
    monkeypatch.setattr(app_reload, "get_script", get_script)
    monkeypatch.setattr(app_reload, "reload_open_document", reload)
    monkeypatch.setattr(app_reload, "save_script", save)
    if error is None:
        report = await app_reload._execute(
            target,
            plan,
            ("SmokeValue",),
            tmp_path,
            first_reload_claim=claim,
            progress=messages.append,
        )
        assert (
            messages.index("Engine reload: running (reported errors: 0)")
            < messages.index("Engine reload: finished; checking result (reported errors: 0)")
            < messages.index("Saving the reloaded app")
        )
        assert report["status"] == "verified" and report["saved"] and opens == 2
    else:
        with pytest.raises(error):
            await app_reload._execute(
                target,
                plan,
                ("SmokeValue",),
                tmp_path,
                first_reload_claim=claim,
                progress=messages.append,
            )
    if fault == "unknown_diagnostics":
        assert "Engine reload: finished; checking result (reported errors: 0)" in messages
        assert not any("private" in msg or "Saving" in msg for msg in messages)
    if fault == "reload_limited":
        assert opens == 1
    if first_reload and fault == "reload_lost":
        another_run = tmp_path / "another-run"
        another_run.mkdir()
        with pytest.raises(FileExistsError):
            await app_reload._execute(
                target, plan, ("SmokeValue",), another_run, first_reload_claim=claim
            )
        assert opens == 1 and not (another_run / "journal.json").exists()
    assert calls == operations
    assert (json.loads(journal.read_text())["stage"] if journal.exists() else None) == stage
    if claim is not None:
        assert claim.exists() is ("reload" in operations)
    if fault == "drift":
        assert not configured  # Even setup is refused on known drift.


def test_reload_cli_requires_exact_noop_review_and_grant(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from qlix.cli import main
    from qlix.script_plan import plan_script

    repo = tmp_path / "repo"
    repo.mkdir()
    manifest = repo / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        'script = "load.qvs"\nsheets = "sheet.yaml"\n'
    )
    (repo / "load.qvs").write_text(SCRIPT)
    (repo / "sheet.yaml").write_bytes(
        (Path(__file__).resolve().parents[1] / "examples/bi-as-code.yaml").read_bytes()
    )
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o600)
    policy = tmp_path / "policy.toml"
    template = f'''version = 1
[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "{ENDPOINT}"
cert_dir = "{tmp_path}"
user_directory = "TEST"
user_id = "service"
apps = ["{APP}"]
capabilities = ["OPERATION"]
'''
    policy.write_text(template.replace("OPERATION", "read"))
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))
    basis = {"appId": str(APP), "endpoint": ENDPOINT, "sha256": sha256(SCRIPT.encode()).hexdigest()}
    reviewed = plan_script(SCRIPT.encode(), APP, basis)
    review = tmp_path / "plan.json"
    review.write_text(json.dumps(reviewed))
    args = [
        "app",
        "reload",
        str(manifest),
        "--target",
        "smoke",
        "--review-plan",
        str(review),
        "--artifacts-dir",
        str(tmp_path),
        "--confirm-plan",
    ]
    calls = []

    async def execute(target, plan, fields, directory, *, progress):
        calls.append((target.app_id, plan["planHash"], fields))
        assert (directory / "reviewed-plan.json").exists()
        return {"status": "verified"}

    monkeypatch.setattr(app_reload, "_execute", execute)
    assert main([*args, "wrong"]) == 2
    assert main([*args, reviewed["planHash"]]) == 1
    assert not calls
    policy.write_text(template.replace("OPERATION", "reload"))
    changed = plan_script(SCRIPT.encode(), APP, {**basis, "sha256": "0" * 64})
    review.write_text(json.dumps(changed))
    assert main([*args, changed["planHash"]]) == 2
    assert not calls
    review.write_text(json.dumps(reviewed))
    capsys.readouterr()
    assert main([*args, reviewed["planHash"], "--progress", "plain"]) == 0
    assert calls == [(APP, reviewed["planHash"], ("SmokeValue",))]
    captured = capsys.readouterr()
    assert "Reload saved and verified" in captured.err
    assert json.loads(captured.out)["status"] == "verified"


EMPTY = {"qtr": [], "qk": []}
LOADED = {"qtr": [{"qName": "T", "qFields": [{"qName": "F"}]}], "qk": []}


@pytest.mark.parametrize(
    ("layout", "tables"),
    [
        ({}, LOADED),
        ({}, {}),
        ({}, {"qtr": [], "qk": [{"qTables": ["A", "B"]}]}),
        ({"qIsOpenedWithoutData": True}, EMPTY),
        ({"qHasData": False, "qIsOpenedWithoutData": True}, EMPTY),
        ({"qHasData": True, "qIsOpenedWithoutData": False}, EMPTY),
        ({"qHasData": False, "qIsOpenedWithoutData": False, "qLastReloadTime": "x"}, EMPTY),
    ],
)
def test_first_reload_refuses_incomplete_or_nonblank_model(layout, tables):
    with pytest.raises(app_reload.ReloadCheckError):
        app_reload.require_blank_model(layout, tables)


@pytest.mark.parametrize(
    "layout",
    [
        {},  # Observed on Qlik Sense Enterprise for a newly created app.
        {"qHasData": False, "qIsOpenedWithoutData": False, "qLastReloadTime": ""},
    ],
)
def test_first_reload_accepts_blank_model_with_empty_inventory(layout):
    app_reload.require_blank_model(layout, EMPTY)
