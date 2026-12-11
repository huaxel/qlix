import json
import sys
import threading
from contextlib import asynccontextmanager

import pytest

from qlix import broker
from qlix.cli import main
from qlix.engine import certificate, inspection
from qlix.progress import Progress


@pytest.fixture
def timers(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("QLIX_PROGRESS", raising=False)
    created = []

    class Timer:
        def __init__(self, delay, callback, args):
            assert delay == 1.0
            self.fire = lambda: callback(*args)
            self.events = []
            created.append(self)

        def start(self):
            assert self.daemon
            self.events.append("start")

        def cancel(self):
            self.events.append("cancel")

        def join(self):
            self.events.append("join")

    monkeypatch.setattr(threading, "Timer", Timer)
    return created


@pytest.mark.parametrize(
    ("tty_out", "tty_err", "flags", "enabled"),
    [
        (True, True, [], True),
        (False, True, [], False),
        (True, False, [], False),
        (True, True, ["--json"], False),
        (False, False, ["--json", "--progress", "plain"], True),
        (True, True, ["--progress", "never"], False),
    ],
)
def test_inventory_progress_modes(timers, monkeypatch, capsys, tty_out, tty_err, flags, enabled):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty_out)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty_err)
    if flags[-1:] == ["never"]:
        monkeypatch.setenv("QLIX_PROGRESS", "plain")

    def read(name, **kwargs):
        assert name == "named"
        if enabled:
            timers[0].fire()
        return []

    monkeypatch.setattr(broker, "ask", read)
    assert main(["apps", "--connection", "named", *flags]) == 0
    captured = capsys.readouterr()
    if tty_out and "--json" not in flags:
        assert captured.out.split() == ["ID", "APP"]
    else:
        assert json.loads(captured.out) == []
    if enabled:
        assert "Waiting for apps via SSO connection named" in captured.err
        assert timers[0].events == ["start", "cancel", "join"]
    else:
        assert captured.err == ""
        assert timers == []


def test_failed_fast_read_cancels_pending_progress(timers, monkeypatch, capsys):
    def fail(*args, **kwargs):
        assert timers[0].events == ["start"]
        raise ConnectionError("read failed")

    monkeypatch.setenv("QLIX_PROGRESS", "plain")
    monkeypatch.setattr(broker, "ask", fail)
    assert main(["apps", "--connection", "named"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {"error": "read failed"}
    assert timers[0].events == ["start", "cancel", "join"]


@pytest.mark.parametrize("saved", [False, True])
def test_pem_progress_names_profile_not_endpoint(timers, monkeypatch, capsys, tmp_path, saved):
    config = tmp_path / "qlix"
    config.mkdir()
    (config / "config.toml").write_text("""[direct.work]
engine_url = "wss://private.invalid:4747"
cert_dir = "/private"
user_directory = "dir"
user_id = "user"
""")

    @asynccontextmanager
    async def direct(*args, **kwargs):
        timers[0].fire()
        yield object()

    async def list_apps(_session):
        return []

    monkeypatch.setattr(certificate, "certificate_session", direct)
    monkeypatch.setattr(inspection, "list_apps", list_apps)
    if saved:
        assert main(["setup", "--profile", "work"]) == 0
        capsys.readouterr()
    prefix = [] if saved else ["direct", "--profile", "work"]
    assert main([*prefix, "apps", "--progress", "plain"]) == 0
    result = capsys.readouterr()
    assert json.loads(result.out) == []
    assert result.err.count("Waiting for apps via PEM profile work") == 1
    assert "private" not in result.err
    assert len(timers) == 1


def test_waiting_emits_during_a_blocking_read(capsys):
    fired = threading.Event()

    class ObservedProgress(Progress):
        def __call__(self, message):
            super().__call__(message)
            fired.set()

    with ObservedProgress("plain").waiting("still working"):
        assert fired.wait(timeout=5)
    assert capsys.readouterr().err.count("still working") == 1
