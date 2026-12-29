import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from qlix import script_apply
from qlix.cli import main
from qlix.engine.client import Document, QlikEngineError
from qlix.script_identity import script_digest
from qlix.script_plan import plan_script

APP = UUID("00000000-0000-0000-0000-000000000001")
TARGET = "https://example.invalid/proxy"
BEFORE, AFTER = "LET v = 1;\r\n", "LET v = 2;\r\n"


def plan(candidate=AFTER):
    return plan_script(
        candidate.encode(),
        APP,
        {
            "appId": str(APP),
            "endpoint": TARGET,
            "sha256": script_digest(BEFORE),
        },
    )


def test_preview_and_mismatched_review_never_acquire_endpoint(tmp_path, monkeypatch, capsys):
    def forbidden(*args):
        pytest.fail("preview or invalid review acquired endpoint")

    monkeypatch.setattr(script_apply.broker, "lock_endpoint", forbidden)
    source, review = tmp_path / "script.qvs", tmp_path / "plan.json"
    source.write_bytes(AFTER.encode())
    reviewed = plan()
    review.write_text(json.dumps(reviewed))
    args = ["script", "apply", str(source), "--review-plan", str(review)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "offline-preview"
    live = [
        *args,
        "--apply",
        "--confirm-plan",
        reviewed["planHash"],
        "--artifacts-dir",
        str(tmp_path),
    ]
    assert main([*live, "--base-url", "https://other.invalid"]) == 1
    source.write_bytes(BEFORE.encode())
    assert main([*live, "--base-url", TARGET]) == 1
    assert not list(tmp_path.glob("*/reviewed-plan.json"))


def fake_engine(
    monkeypatch,
    directory,
    *,
    starting=BEFORE,
    save_reply=None,
    ignore_set=False,
    stale_reopen=False,
):
    calls = []
    current = starting
    opens = 0

    @asynccontextmanager
    async def browser(url):
        assert url == TARGET
        yield

    class Session:
        async def open_doc(self, app):
            nonlocal opens
            assert app == str(APP)
            opens += 1
            return SimpleNamespace(handle=7)

        async def rpc(self, handle, method, params=None, timeout_ms=None):
            nonlocal current
            assert handle == 7
            if method == "GetScript":
                return {"qScript": starting if opens == 2 and stale_reopen else current}
            assert (directory / "before.qvs").read_bytes() == BEFORE.encode()
            assert (directory / "before.qvs").stat().st_mode & 0o777 == 0o600
            record = json.loads((directory / "journal.json").read_text())
            calls.append(method)
            if method == "SetScript":
                assert record["stage"] == "set_script_attempted"
                if not ignore_set:
                    current = params[0]
                return {}
            assert method == "DoSave"
            assert record["stage"] == "save_attempted"
            return {} if save_reply is None else save_reply

    @asynccontextmanager
    async def engine(url, anchor):
        assert url == TARGET and anchor == str(APP)
        yield Session()

    async def syntax(session, script):
        assert opens == 0
        return {"valid": True, "scriptSha256": hashlib.sha256(script.encode()).hexdigest()}

    monkeypatch.setattr(script_apply.broker, "browser_environment", AsyncMock())
    monkeypatch.setattr(script_apply, "browser_page", browser)
    monkeypatch.setattr(script_apply, "engine_session", engine)
    monkeypatch.setattr(script_apply, "check_script", syntax)
    return calls


@pytest.mark.parametrize("reply", [None, False, 0, "", [], {"qReturn": False}, {"qSuccess": True}])
async def test_document_save_refuses_unrecognized_results_without_retry(reply):
    session = AsyncMock()
    session.rpc.return_value = reply
    with pytest.raises(QlikEngineError, match="save outcome is unknown"):
        await Document(session, 7, str(APP)).do_save(timeout_ms=321)
    session.rpc.assert_awaited_once_with(7, "DoSave", [], 321)


async def test_live_path_saves_only_after_backup_and_verifies_reopened_script(
    tmp_path, monkeypatch
):
    calls = fake_engine(monkeypatch, tmp_path)
    result = await script_apply._apply(AFTER.encode(), plan(), tmp_path)
    assert calls == ["SetScript", "DoSave"]
    assert result["saved"] and result["status"] == "verified" and not result["reloaded"]
    assert json.loads((tmp_path / "journal.json").read_text())["stage"] == "verified"


@pytest.mark.parametrize(
    "settings,match,calls,stage",
    [
        ({"starting": "manual edit"}, "changed after review", [], None),
        ({"ignore_set": True}, "readback did not match", ["SetScript"], "set_script_attempted"),
        (
            {"save_reply": {"qSuccess": False}},
            "empty result",
            ["SetScript", "DoSave"],
            "save_attempted",
        ),
        (
            {"stale_reopen": True},
            "Reopened app script",
            ["SetScript", "DoSave"],
            "save_acknowledged",
        ),
    ],
)
async def test_failed_or_uncertain_apply_never_claims_verified(
    tmp_path, monkeypatch, settings, match, calls, stage
):
    attempted = fake_engine(monkeypatch, tmp_path, **settings)
    with pytest.raises(RuntimeError if "save_reply" in settings else ValueError, match=match):
        await script_apply._apply(AFTER.encode(), plan(), tmp_path)
    assert attempted == calls
    journal = tmp_path / "journal.json"
    assert (json.loads(journal.read_text())["stage"] if journal.exists() else None) == stage


async def test_noop_does_not_save_or_back_up(tmp_path, monkeypatch):
    calls = fake_engine(monkeypatch, tmp_path)
    result = await script_apply._apply(BEFORE.encode(), plan(BEFORE), tmp_path)
    assert not calls and not result["saved"]
    assert not (tmp_path / "before.qvs").exists()


@pytest.mark.parametrize("stale", [False, True])
async def test_script_progress_tracks_readback_without_disclosing_qvs(tmp_path, monkeypatch, stale):
    calls = fake_engine(monkeypatch, tmp_path, stale_reopen=stale)
    messages = []

    def progress(message):
        messages.append((message, tuple(calls)))

    work = script_apply.apply_with_sessions(
        AFTER.encode(),
        plan(),
        tmp_path,
        lambda: script_apply.engine_session(TARGET, str(APP)),
        progress=progress,
    )
    if stale:
        with pytest.raises(ValueError, match="Reopened app script"):
            await work
    else:
        assert (await work)["status"] == "verified"
    assert messages == [
        ("Checking candidate script syntax in a temporary session app", ()),
        ("Checking live script against the review", ()),
        ("Previous script backed up; setting the reviewed script", ()),
        ("Script readback matched; saving the app", ("SetScript",)),
        ("Save acknowledged; reopening the app to verify the script", ("SetScript", "DoSave")),
    ]
