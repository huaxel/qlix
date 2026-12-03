"""Recovery-directory reporting for `dsl apply` failures, without a broker or browser."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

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


def _fail_with(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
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
@pytest.mark.parametrize("exc", [TimeoutError("timed out"), ConnectionError("closed")])
def test_lost_broker_reply_keeps_recovery_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
) -> None:
    _fail_with(monkeypatch, exc)
    assert frontend_apply.run(_args(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "Inspect recovery artifacts" in err
    (kept,) = tmp_path.iterdir()
    assert kept.is_dir()
