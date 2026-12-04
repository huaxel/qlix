import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from qlix import script_apply
from qlix.cli import main
from qlix.engine import certificate
from qlix.engine.client import QlikEngineError

APP = "00000000-0000-0000-0000-000000000001"
ENDPOINT = "wss://engine.invalid:4747"
BEFORE, AFTER = "LET x = 1;", "LET x = 2;"


@pytest.fixture
def direct(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    for name in ("root.pem", "client.pem", "client_key.pem"):
        (cert_dir / name).touch()
    source = repo / "load.qvs"
    source.write_text(AFTER)
    (repo / "sheet.yaml").touch()
    manifest = repo / "Qlikfile.toml"
    manifest.write_text(
        'version = 1\n[targets.smoke]\nconnection = "work"\n'
        'script = "load.qvs"\nsheets = "sheet.yaml"\n'
    )
    policy = tmp_path / "policy.toml"
    policy_text = f'''version = 1
[targets.smoke]
transport = "direct"
connection = "work"
engine_url = "{ENDPOINT}"
cert_dir = "{cert_dir}"
user_directory = "TEST"
user_id = "service"
apps = ["{APP}"]
capabilities = ["read", "script_save"]
'''
    policy.write_text(policy_text)
    monkeypatch.setenv("QLIX_POLICY_FILE", str(policy))
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / "runtime"))
    state = SimpleNamespace(script=BEFORE, calls=[], opens=[], lose_save=False)

    class Session:
        async def open_doc(self, app_id):
            assert app_id == APP
            return SimpleNamespace(handle=7)

        async def rpc(self, handle, method, params=None):
            state.calls.append((handle, method))
            if method == "CreateSessionApp":
                assert handle == -1
                return {"qHandle": 9, "qGenericId": "SessionApp_syntax"}
            if method == "CheckScriptSyntax":
                assert handle == 9
                return {"qErrors": []}
            if method == "GetScript":
                assert handle == 7
                return {"qScript": state.script}
            if method == "SetScript":
                if handle == 7:
                    state.script = params[0]
                else:
                    assert handle == 9
                return {}
            assert method == "DoSave" and handle == 7
            if state.lose_save:
                raise QlikEngineError("The direct Engine connection closed.")
            return {}

    @asynccontextmanager
    async def session(endpoint, directory, **kwargs):
        assert endpoint == ENDPOINT and directory == cert_dir
        assert str(kwargs["app"]) == APP
        assert kwargs["user_id"] == "service"
        state.opens.append(endpoint)
        yield Session()

    monkeypatch.setattr(certificate, "certificate_session", session)
    monkeypatch.setattr(script_apply.broker, "ask", lambda *a, **k: pytest.fail("used broker"))
    review = tmp_path / "review.json"
    flags = ["--target", "smoke", "--qlikfile", str(manifest)]
    assert main(["script", "plan", str(source), *flags, "--output", str(review)]) == 0
    assert state.calls == [(7, "GetScript")]
    assert len(state.opens) == 1
    reviewed = json.loads(review.read_text())
    assert reviewed["target"] == {"endpoint": ENDPOINT, "appId": APP}
    args = [
        "script",
        "apply",
        str(source),
        *flags,
        "--review-plan",
        str(review),
        "--apply",
        "--confirm-plan",
        reviewed["planHash"],
        "--artifacts-dir",
        str(tmp_path),
    ]
    return state, args, policy, policy_text


def test_direct_script_apply_reuses_transient_check_and_guarded_save(direct, capsys):
    state, args, _, _ = direct
    capsys.readouterr()
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["saved"] and result["status"] == "verified" and not result["reloaded"]
    assert state.calls.count((7, "DoSave")) == 1
    assert len(state.opens) == 4
    assert state.calls[-1] == (7, "GetScript")


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ('["read", "script_save"]', '["read"]', "does not grant"),
        (ENDPOINT, "wss://other.invalid:4747", "does not match"),
        (APP, "00000000-0000-0000-0000-000000000002", "does not match"),
    ],
)
def test_direct_script_policy_and_review_rechecked_before_apply(direct, capsys, old, new, expected):
    state, args, policy, text = direct
    policy.write_text(text.replace(old, new))
    capsys.readouterr()
    assert main(args) == 1
    assert expected in json.loads(capsys.readouterr().err)["error"]
    assert len(state.opens) == 1
    assert state.calls == [(7, "GetScript")]


def test_direct_script_lost_save_reply_leaves_journal_without_retry(direct, capsys):
    from pathlib import Path

    state, args, _, _ = direct
    state.lose_save = True
    capsys.readouterr()
    assert main(args) == 1
    result = json.loads(capsys.readouterr().err)
    journal = json.loads((Path(result["artifacts"]) / "journal.json").read_text())
    assert journal["stage"] == "save_attempted"
    assert state.calls.count((7, "DoSave")) == 1
    assert len(state.opens) == 3


def test_direct_script_refuses_checkout_controlled_tls_roots(direct, capsys):
    state, args, policy, _ = direct
    root = policy.parent / "certs" / "root.pem"
    untrusted = policy.parent / "repo" / "root.pem"
    untrusted.touch()
    root.unlink()
    root.symlink_to(untrusted)
    capsys.readouterr()
    assert main(args) == 1
    assert "outside the tracked target directory" in json.loads(capsys.readouterr().err)["error"]
    assert len(state.opens) == 1
