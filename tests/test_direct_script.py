import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qlix import app_apply, script_apply
from qlix.cli import main
from qlix.engine import certificate
from qlix.engine.client import QlikEngineError
from qlix.engine.load_script import get_script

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
        (cert_dir / name).chmod(0o600)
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
    state = SimpleNamespace(
        script=BEFORE,
        calls=[],
        opens=[],
        lose_save=False,
        syntax_errors=[],
        documents=[],
        staged=None,
        staged_reply=None,
        reject_stage=False,
    )

    class Session:
        async def open_doc(self, app_id):
            assert app_id == APP
            state.documents.append(app_id)
            return SimpleNamespace(handle=7, get_app_layout=self.get_app_layout)

        async def get_app_layout(self):
            return {"qLastReloadTime": "2026-12-09T12:00:00Z"}

        async def rpc(self, handle, method, params=None, timeout_ms=None):
            state.calls.append((handle, method))
            if method == "CreateSessionApp":
                assert handle == -1
                return {"qHandle": 9, "qGenericId": "SessionApp_syntax"}
            if method == "CheckScriptSyntax":
                assert handle == 9
                return {"qErrors": state.syntax_errors}
            if method == "GetScript":
                if handle == 9:
                    return (
                        {"qScript": state.staged}
                        if state.staged_reply is None
                        else state.staged_reply
                    )
                assert handle == 7
                return {"qScript": state.script}
            if method == "SetScript":
                if handle == 7:
                    state.script = params[0]
                else:
                    assert handle == 9
                    state.staged = params[0]
                    if state.reject_stage:
                        return {"unexpected": True}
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


def _checked_plan_args(apply_args, output):
    return ["script", "plan", *apply_args[2:7], "--check-syntax", "--output", str(output)]


def test_pem_checked_plan_uses_only_transient_syntax_then_reads_target(direct, tmp_path, capsys):
    state, apply_args, policy, text = direct
    policy.write_text(text.replace('"script_save"', '"script_syntax"'))
    state.calls.clear()
    state.documents.clear()
    capsys.readouterr()
    output = tmp_path / "checked.json"
    args = _checked_plan_args(apply_args, output)
    state.syntax_errors = [{"qLineInTab": 0, "qColInLine": 2, "privateMessage": "not output"}]
    assert main(args) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["syntaxLocations"] == [{"qLineInTab": 0, "qColInLine": 2}]
    assert "not output" not in captured.out + captured.err
    assert not output.exists() and state.documents == []
    assert state.staged == AFTER
    assert state.calls == [
        (-1, "CreateSessionApp"),
        (9, "SetScript"),
        (9, "GetScript"),
        (9, "CheckScriptSyntax"),
    ]
    assert len(state.opens) == 2

    state.syntax_errors = []
    assert main(args) == 0
    assert json.loads(output.read_text())["syntaxChecked"] is True
    assert len(state.opens) == 4
    assert state.calls[-1] == (7, "GetScript") and state.documents == [APP]
    assert main(apply_args) == 1
    assert "script_save" in json.loads(capsys.readouterr().err)["error"]
    assert state.script == BEFORE
    assert len(state.opens) == 4


SYNTAX_INPUT = "// PRIVATE_CANDIDATE café\r\nLET x = 2;\r\n"


@pytest.mark.parametrize(
    "reply",
    [
        SYNTAX_INPUT,
        {"qScript": SYNTAX_INPUT},
        {"qReturn": SYNTAX_INPUT},
        {"qResult": {"qScript": SYNTAX_INPUT}},
        {"qReturn": {"qResult": {"qScript": SYNTAX_INPUT}}},
        {"qReturn": {"qType": "String", "qScript": SYNTAX_INPUT}},
        {"qType": "String", "qResult": {"qScript": SYNTAX_INPUT}},
    ],
    ids=[
        "text",
        "qScript",
        "wrapped-text",
        "wrapped-qScript",
        "twice-wrapped",
        "typed-text",
        "typed-envelope",
    ],
)
async def test_script_readback_preserves_unwrapped_and_wrapped_text(reply):
    session = AsyncMock()
    session.rpc.return_value = reply
    assert await get_script(session, 9) == SYNTAX_INPUT
    session.rpc.assert_awaited_once_with(9, "GetScript")


@pytest.mark.parametrize(
    "staged_reply",
    [
        {"qScript": "PRIVATE_OTHER"},
        {"qScript": SYNTAX_INPUT.replace("\r\n", "\n")},
        {"qReturn": {"qScript": None}},
        {"qType": "String", "qScript": "PRIVATE_OTHER", "qReturn": {"qScript": SYNTAX_INPUT}},
        {"qResult": {"qType": "String", "qScript": SYNTAX_INPUT, "qSuccess": False}},
    ],
    ids=[
        "different-script",
        "normalized-line-endings",
        "no-script-text",
        "conflicting-texts",
        "failed-result",
    ],
)
def test_checked_plan_refuses_unconfirmed_syntax_input(direct, tmp_path, capsys, staged_reply):
    state, apply_args, policy, text = direct
    policy.write_text(text.replace('"script_save"', '"script_syntax"'))
    Path(apply_args[2]).write_bytes(SYNTAX_INPUT.encode())
    state.staged_reply = staged_reply
    state.calls.clear()
    state.documents.clear()
    capsys.readouterr()
    output = tmp_path / "checked.json"

    code = main(_checked_plan_args(apply_args, output))
    captured = capsys.readouterr()
    assert code == 1, (captured.out, state.calls)
    assert not captured.out and "PRIVATE_" not in captured.err
    assert not output.exists() and not state.documents
    assert state.calls == [(-1, "CreateSessionApp"), (9, "SetScript"), (9, "GetScript")]


@pytest.mark.parametrize("capabilities", ['"read"', '"script_syntax"', '"read", "script_save"'])
def test_pem_checked_plan_requires_both_explicit_grants(direct, tmp_path, capsys, capabilities):
    state, apply_args, policy, text = direct
    policy.write_text(text.replace('"read", "script_save"', capabilities))
    output = tmp_path / "checked.json"
    capsys.readouterr()
    assert main(_checked_plan_args(apply_args, output)) == 1
    assert "does not grant" in json.loads(capsys.readouterr().err)["error"]
    assert len(state.opens) == 1 and not output.exists()


def test_pem_checked_plan_does_not_check_a_script_after_failed_staging(direct, tmp_path, capsys):
    state, apply_args, policy, text = direct
    policy.write_text(text.replace('"script_save"', '"script_syntax"'))
    state.reject_stage = True
    state.calls.clear()
    capsys.readouterr()
    output = tmp_path / "checked.json"
    assert main(_checked_plan_args(apply_args, output)) == 1
    assert "SetScript" in json.loads(capsys.readouterr().err)["error"]
    assert state.calls == [(-1, "CreateSessionApp"), (9, "SetScript")]
    assert not output.exists()


def test_combined_pem_plan_requires_syntax_before_reviewing_changed_script(
    direct, tmp_path, capsys
):
    state, apply_args, policy, text = direct
    policy.write_text(text.replace('"script_save"', '"script_syntax"'))
    manifest = Path(apply_args[6])
    sheets = manifest.parent / "sheet.yaml"
    fixture = Path(__file__).resolve().parents[1] / "examples/synthetic-smoke.yaml"
    sheets.write_bytes(fixture.read_bytes())
    output = tmp_path / "combined.json"
    cli = [
        "app",
        "plan",
        str(manifest),
        "--target",
        "smoke",
        "--output",
        str(output),
        "--check-script-syntax",
        "--check-expressions",
    ]
    state.calls.clear()
    state.documents.clear()
    capsys.readouterr()
    state.syntax_errors = [{"qLineInTab": 0, "qColInLine": 1}]
    assert main(cli) == 2
    messages = json.loads(capsys.readouterr().out)
    assert messages["status"] == "syntax_rejected" and messages["errorCount"] == 1
    assert not output.exists() and state.documents == []
    assert state.calls == [
        (-1, "CreateSessionApp"),
        (9, "SetScript"),
        (9, "GetScript"),
        (9, "CheckScriptSyntax"),
    ]

    state.syntax_errors = []
    assert main(cli) == 0
    report = json.loads(output.read_text())
    assert report["scriptPlan"]["syntaxChecked"] is True
    assert report["frontendChecks"] == {"status": "deferred"}
    assert state.documents == [APP]
    # Existing apply verifier must still accept the exact artifact and nested script hash.
    checked, stamp = app_apply._review(
        report,
        report["planHash"],
        {"appId": APP, "endpoint": ENDPOINT},
        Path(apply_args[2]).read_bytes(),
        sheets.read_bytes(),
    )
    assert checked == report["scriptPlan"] and stamp is not None
