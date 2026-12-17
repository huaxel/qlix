"""Recovery-directory reporting for `dsl apply` failures, without a broker or browser."""

from __future__ import annotations

import argparse
import io
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from qlix import frontend_apply

APP = "00000000-0000-0000-0000-000000000001"


def _args(tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(
        app=APP,
        apply=True,
        confirm_plan="hash",
        base_url="https://example.invalid/proxy",
        artifacts_dir=tmp_path,
        spec="spec",
        snapshot="snapshot",
        review_plan="plan",
        baseline=None,
        library_snapshot=None,
        connection="work",
    )


@pytest.fixture
def offline_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"status": "reviewable", "planHash": "hash"}
    spec = type("Spec", (), {"model_dump": lambda self, mode: {}})()
    monkeypatch.setattr(frontend_apply, "parse_spec", lambda _: spec)
    monkeypatch.setattr(frontend_apply, "load_plan_json", lambda _: plan)
    monkeypatch.setattr(frontend_apply, "plan_frontend", lambda *a, **k: plan)
    monkeypatch.setattr(frontend_apply, "require_live_supported", lambda _: None)


def _fail_with(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    def ask(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(frontend_apply.broker, "ask", ask)


@pytest.mark.usefixtures("offline_plan")
def test_settled_failure_removes_empty_recovery_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fail_with(
        monkeypatch, ValueError("Live frontend does not match. No persistent write attempted.")
    )
    assert frontend_apply.run(_args(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "No recovery artifacts were written" in err
    assert "Inspect recovery artifacts" not in err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("offline_plan")
@pytest.mark.parametrize(
    "exc", [TimeoutError("timed out"), ConnectionError("closed"), KeyboardInterrupt()]
)
def test_lost_broker_reply_keeps_recovery_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: BaseException,
) -> None:
    _fail_with(monkeypatch, exc)
    assert frontend_apply.run(_args(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "Inspect recovery artifacts" in err
    if isinstance(exc, KeyboardInterrupt):
        assert "apply outcome is unknown" in err
    (kept,) = tmp_path.iterdir()
    assert kept.is_dir()


def _retire_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {
        "status": "reviewable",
        "planHash": "hash",
        "entities": [{"id": "old", "kind": "sheet", "action": "retire"}],
    }
    monkeypatch.setattr(frontend_apply, "load_plan_json", lambda _: plan)
    monkeypatch.setattr(frontend_apply, "plan_frontend", lambda *a, **k: plan)


@pytest.mark.usefixtures("offline_plan")
def test_retirement_without_a_broker_is_refused_before_any_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _retire_plan(monkeypatch)

    def no_session(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unscoped retirement must not open an Engine session")

    monkeypatch.setattr(frontend_apply, "execute", no_session)
    args = _args(tmp_path)
    args.connection = None
    assert frontend_apply.run(args) == 1
    err = capsys.readouterr().err
    assert "--frontend-retire-app" in err and "frontend_retire" in err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("offline_plan")
def test_retirement_through_a_broker_is_left_to_its_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _retire_plan(monkeypatch)
    sent: list[str] = []

    def reply(*args: Any, **kwargs: Any) -> Any:
        sent.append(kwargs["op"])
        (Path(kwargs["recovery_dir"]) / "baseline.json").write_text("{}")
        return {"saved": True}

    monkeypatch.setattr(frontend_apply.broker, "ask", reply)
    assert frontend_apply.run(_args(tmp_path)) == 0
    assert sent == ["apply_frontend"]


@pytest.mark.parametrize("reply", [b"\xff", b"{", b"[]", b"{}", b'{"error":"x","result":null}'])
def test_invalid_broker_reply_leaves_apply_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: bytes
) -> None:
    broker = frontend_apply.broker
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.makefile.return_value = io.BytesIO(reply)
    monkeypatch.setattr(broker, "socket_path", lambda _: tmp_path / "work.sock")
    monkeypatch.setattr(broker.socket, "socket", lambda *a: sock)
    with pytest.raises(ConnectionError, match="invalid reply"):
        broker.ask("work", op="apply_frontend")


@pytest.mark.usefixtures("offline_plan")
@pytest.mark.parametrize("machine", [False, True])
def test_verified_frontend_reports_recovery_in_selected_format(
    tmp_path, monkeypatch, capsys, machine
):
    import json

    def reply(*args, **kwargs):
        assert kwargs["op"] == "apply_frontend"
        (Path(kwargs["recovery_dir"]) / "baseline.json").write_text("{}")
        return {"saved": True}

    monkeypatch.setattr(frontend_apply.broker, "ask", reply)
    args = _args(tmp_path)
    args.json = machine
    assert frontend_apply.run(args) == 0
    captured = capsys.readouterr()
    assert not captured.err
    (recovery,) = tmp_path.iterdir()
    if machine:
        assert json.loads(captured.out) == {
            "status": "verified",
            "appId": APP,
            "planHash": "hash",
            "saved": True,
            "recoveryDirectory": str(recovery),
            "baseline": str(recovery / "baseline.json"),
        }
    else:
        assert captured.out == f"Verified frontend; saved=True; recovery/baseline: {recovery}\n"
