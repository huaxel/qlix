"""One shared runtime per OS user, a durable sign-in log, and signal-safe cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

# Reuse the fake Playwright and Qlik page from the session-reuse suite.
from test_session_reuse import BASE, fake_browser  # noqa: F401

from qlix import broker, signin_log
from qlix.engine import client as qlik_engine

SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture(autouse=True)
def default_stop_signals():
    """Undo ignored signals inherited from the caller (``nohup``, a shell's ``&``).

    qlix keeps an ignored signal ignored on purpose, so without this the stop
    tests time out whenever the suite itself runs in the background.
    """
    defaults = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGHUP: signal.SIG_DFL,
    }
    previous = {sig: signal.signal(sig, handler) for sig, handler in defaults.items()}
    yield
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def _probe_env(tmp: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"QLIX_RUNTIME_DIR"}}
    env.update(PYTHONPATH=SRC, **extra)
    return env


def test_runtime_root_ignores_tmpdir_xdg_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("QLIX_RUNTIME_DIR", raising=False)
    expected = broker.runtime_root()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert broker.runtime_root() == expected
    assert expected.parts[-4:] == (".local", "state", "qlix", "run")


def test_first_run_creates_private_state_parent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.delenv("QLIX_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(broker.pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    mask = os.umask(0o022)
    try:
        run = broker.root()
    finally:
        os.umask(mask)
    assert run.parent.stat().st_mode & 0o777 == 0o700
    assert run.stat().st_mode & 0o777 == 0o700
    run.parent.chmod(0o755)
    with pytest.raises(ValueError, match="chmod 700"):
        broker.root()
    assert run.parent.stat().st_mode & 0o777 == 0o755


def test_runtime_root_override_must_be_absolute_and_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", "relative/dir")
    with pytest.raises(ValueError, match="absolute"):
        broker.root()
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path / ("x" * 80)))
    with pytest.raises(ValueError, match="too long"):
        broker.socket_path("work")


def test_processes_with_different_tmpdir_and_xdg_share_the_lease(tmp_path: Path) -> None:
    shared = tmp_path / "run"
    holder = textwrap.dedent(
        """
        import sys, time
        from qlix import broker
        fd = broker.lock_endpoint("https://qlik.example.invalid/proxy")
        print("held", flush=True)
        time.sleep(30)
        """
    )
    contender = textwrap.dedent(
        """
        from qlix import broker
        try:
            broker.lock_endpoint("https://qlik.example.invalid/proxy")
        except BlockingIOError:
            print("refused")
        else:
            print("acquired")
        """
    )
    # Both processes get the same explicit root but different implicit hints.
    first = subprocess.Popen(
        [sys.executable, "-c", holder],
        env=_probe_env(
            tmp_path,
            QLIX_RUNTIME_DIR=str(shared),
            TMPDIR=str(tmp_path / "a"),
            XDG_RUNTIME_DIR=str(tmp_path / "xa"),
        ),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert first.stdout is not None and first.stdout.readline().strip() == "held"
        second = subprocess.run(
            [sys.executable, "-c", contender],
            env=_probe_env(
                tmp_path,
                QLIX_RUNTIME_DIR=str(shared),
                TMPDIR=str(tmp_path / "b"),
                XDG_RUNTIME_DIR=str(tmp_path / "xb"),
            ),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert second.stdout.strip() == "refused", second.stderr
    finally:
        first.kill()
        first.wait()


def _events() -> list[dict[str, Any]]:
    path = broker.root() / signin_log.LOG_NAME
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_sign_in_and_confirmed_logout_are_logged(fake_browser: dict[str, Any]) -> None:  # noqa: F811
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            pass

    asyncio.run(run())
    opened, closed = _events()
    assert opened["event"] == "sign-in" and opened["endpoint"] == BASE
    assert closed["event"] == "sign-out" and closed["id"] == opened["id"]
    assert closed["signed_in"] is True and closed["logout_acknowledged"] is True
    report = signin_log.summary(3600)
    assert report["may_hold_slots"] == 0
    assert [row["status"] for row in report["sign_ins"]] == ["logged out"]


def test_failed_sign_in_is_logged_as_possibly_holding_a_slot(
    fake_browser: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qlix.auth import browser as auth

    async def refuse(*_args: Any) -> Any:
        raise RuntimeError("sso failed")

    monkeypatch.setattr(auth, "open_authenticated_page", refuse)

    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            pytest.fail("sign-in should fail")

    with pytest.raises(RuntimeError):
        asyncio.run(run())
    (row,) = signin_log.summary(3600)["sign_ins"]
    assert row["status"] == "sign-in failed; may hold a slot"


def test_cancelled_run_still_logs_out(fake_browser: dict[str, Any]) -> None:  # noqa: F811
    async def run() -> None:
        async with qlik_engine.browser_page(BASE):
            current = asyncio.current_task()
            assert current is not None
            current.cancel()
            await asyncio.sleep(1)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert fake_browser["log"] == ["main:logout", "context:close"]
    assert _events()[-1]["logout_acknowledged"] is True


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_first_stop_signal_during_logout_does_not_interrupt_it(
    fake_browser: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    from qlix.stoppable import StopRequested, run_stoppable

    main: asyncio.Task[Any] | None = None

    async def logout(page: Any, base_url: str) -> bool:
        assert main is not None
        os.kill(os.getpid(), sig)
        async with asyncio.timeout(5):
            while not main.cancelling():
                await asyncio.sleep(0)
        return await end_proxy_session(page, base_url)

    async def run() -> None:
        nonlocal main
        main = asyncio.current_task()
        async with qlik_engine.browser_page(BASE):
            pass

    end_proxy_session = qlik_engine.end_proxy_session
    monkeypatch.setattr(qlik_engine, "end_proxy_session", logout)
    expected = KeyboardInterrupt if sig == signal.SIGINT else StopRequested
    with pytest.raises(expected):
        run_stoppable(run())
    assert fake_browser["log"] == ["main:logout", "context:close"]
    assert _events()[-1]["logout_acknowledged"] is True


def test_session_limit_is_logged(fake_browser: dict[str, Any]) -> None:  # noqa: F811
    broker.note_session_limit(BASE)
    (event,) = signin_log.summary(3600)["session_limit_events"]
    assert event["endpoint"] == BASE


def test_unclosed_sign_in_from_dead_process_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path))
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    signin_log.record("sign-in", id="gone", endpoint=BASE, backend="playwright")
    path = tmp_path / signin_log.LOG_NAME
    entry = json.loads(path.read_text())
    path.write_text(json.dumps({**entry, "pid": dead.pid}) + "\n")
    signin_log.record("sign-in", id="live", endpoint=BASE, backend="playwright")
    statuses = {row["id"]: row["status"] for row in signin_log.summary(3600)["sign_ins"]}
    assert statuses == {"gone": "no logout recorded; may hold a slot", "live": "open"}


def test_summary_reads_both_log_files_under_one_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(signin_log, "MAX_LOG_BYTES", 500)
    signin_log.record("sign-in", id="old", endpoint="e", backend="b")
    started = tmp_path / "writer-started"
    writer = textwrap.dedent(
        """
        import os
        from pathlib import Path
        from qlix import signin_log
        signin_log.MAX_LOG_BYTES = 500
        Path(os.environ["WRITER_STARTED"]).write_text("1")
        signin_log.record("sign-in", id="new", endpoint="x" * 600, backend="b")
        """
    )
    env = _probe_env(tmp_path, QLIX_RUNTIME_DIR=str(tmp_path), WRITER_STARTED=str(started))
    original_read_text = Path.read_text
    process: subprocess.Popen[str] | None = None

    def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal process
        if path == tmp_path / signin_log.LOG_NAME and process is None:
            process = subprocess.Popen(
                [sys.executable, "-c", writer], env=env, text=True, stdout=subprocess.PIPE
            )
            deadline = time.monotonic() + 10
            while not started.exists():
                if time.monotonic() >= deadline:
                    raise AssertionError("writer did not start")
                time.sleep(0.01)
            time.sleep(0.2)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    try:
        report = signin_log.summary(3600)
        assert {row["id"] for row in report["sign_ins"]} == {"old"}
    finally:
        if process is not None:
            process.wait(timeout=30)
    assert "new" in {row["id"] for row in signin_log.summary(3600)["sign_ins"]}


def test_log_rotates_instead_of_growing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(signin_log, "MAX_LOG_BYTES", 400)
    for n in range(10):
        signin_log.record("sign-in", id=f"s{n}", endpoint=BASE, backend="playwright")
    assert (tmp_path / signin_log.LOG_NAME).stat().st_size <= 400
    assert (tmp_path / (signin_log.LOG_NAME + ".1")).exists()
    ids = {row["id"] for row in signin_log.summary(3600)["sign_ins"]}
    assert "s9" in ids


SIGTERM_SCRIPT = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from qlix.stoppable import StopRequested, run_stoppable

    marker = Path(sys.argv[1])

    async def work():
        try:
            print("ready", flush=True)
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.2)  # async cleanup, like a proxy logout
            marker.write_text("cleaned")

    try:
        run_stoppable(work())
    except StopRequested as exc:
        print(exc, flush=True)
        sys.exit(1)
    """
)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_stop_signal_runs_async_cleanup(tmp_path: Path, sig: signal.Signals) -> None:
    marker = tmp_path / "marker"
    proc = subprocess.Popen(
        [sys.executable, "-c", SIGTERM_SCRIPT, str(marker)],
        env=_probe_env(tmp_path),
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
    proc.send_signal(sig)
    time.sleep(0.05)
    proc.send_signal(sig)  # a repeat must not interrupt cleanup
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode == 1
    assert f"stopped by {sig.name}" in out
    assert marker.read_text() == "cleaned"


def test_signal_handlers_are_restored(tmp_path: Path) -> None:
    from qlix.stoppable import run_stoppable

    before = signal.getsignal(signal.SIGTERM)

    async def work() -> int:
        return 7

    assert run_stoppable(work()) == 7
    assert signal.getsignal(signal.SIGTERM) is before


def test_ignored_sighup_stays_ignored_for_nohup(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    script = "import signal; signal.signal(signal.SIGHUP, signal.SIG_IGN)\n" + SIGTERM_SCRIPT
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(marker)],
        env=_probe_env(tmp_path),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=1)  # still running: nohup semantics preserved
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        assert "stopped by SIGTERM" in out and marker.read_text() == "cleaned"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_terminal_browser_logouts_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QLIX_RUNTIME_DIR", str(tmp_path))
    signin_log.record("terminal-logout", endpoint=BASE, logout_acknowledged=False)
    (event,) = signin_log.summary(3600)["terminal_browser_logouts"]
    assert event["logout_acknowledged"] is False


def test_concurrent_writers_lose_no_records_across_rotation(tmp_path: Path) -> None:
    writer = textwrap.dedent(
        """
        import sys
        from qlix import signin_log
        signin_log.MAX_LOG_BYTES = 2000
        for n in range(40):
            signin_log.record("sign-in", id=f"{sys.argv[1]}-{n}", endpoint="e", backend="b")
        """
    )
    env = _probe_env(tmp_path, QLIX_RUNTIME_DIR=str(tmp_path))
    procs = [subprocess.Popen([sys.executable, "-c", writer, f"w{i}"], env=env) for i in range(4)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    lines = []
    for name in (signin_log.LOG_NAME + ".1", signin_log.LOG_NAME):
        lines += (tmp_path / name).read_text().splitlines()
    assert all(json.loads(line)["event"] == "sign-in" for line in lines)
    # Older generations are dropped by design; the newest file must never exceed the cap.
    assert (tmp_path / signin_log.LOG_NAME).stat().st_size <= 2000
    newest = [json.loads(line)["id"] for line in lines]
    assert len(newest) == len(set(newest))
