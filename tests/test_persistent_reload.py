import asyncio
import time

import pytest

from qlix.engine.reload import (
    ReloadRejectedError,
    ReloadUncertainError,
    monitored_reload,
    reload_open_document,
)

# Requests that would change server or app state. The persistent reload primitive
# may configure and monitor a reload; it must never persist, cancel or repeat one.
FORBIDDEN = frozenset({"DoSave", "Save", "CancelReload", "AbortReload", "Reload", "DoReload"})
TERMINAL_CLEAN = {"qProgressData": {"qFinished": True, "qErrorData": []}}
NON_TERMINAL = {"qProgressData": {"qFinished": False, "qErrorData": []}}
SUCCESS = {"qResult": {"qSuccess": True}}
_UNSET = object()


def assert_no_writes(engine):
    assert not FORBIDDEN & set(engine.calls), engine.calls


class Engine:
    """Fake Engine that records every request and only returns what it was given."""

    def __init__(self, *, result=None, progress=_UNSET, intermediate=None):
        self.result = dict(SUCCESS) if result is None else result
        self.progress = TERMINAL_CLEAN if progress is _UNSET else progress
        self.intermediate = intermediate
        self.observed = asyncio.Event()
        self.requests = []

    @property
    def calls(self):
        return [method for method, _, _ in self.requests]

    async def rpc(self, handle, method, params, timeout_ms):
        assert timeout_ms > 0
        self.requests.append((method, handle, params))
        if method == "ConfigureReload":
            return {}
        if method == "DoReloadEx":
            if self.intermediate is not None:
                await self.observed.wait()
            return self.result
        assert method == "GetProgress" and handle == -1 and params == [0]
        if self.intermediate is not None and not self.observed.is_set():
            self.observed.set()
            return self.intermediate
        return self.progress


async def test_success_confirms_terminal_progress_but_does_not_save():
    engine = Engine()
    observed = []
    await reload_open_document(engine, 7, on_progress=lambda *args: observed.append(args))
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert observed == [(True, 0)]
    assert_no_writes(engine)


async def test_full_reload_is_configured_before_the_reload_is_requested():
    engine = Engine()
    await reload_open_document(engine, 7)
    assert engine.requests == [
        ("ConfigureReload", -1, [True, True, False]),
        ("DoReloadEx", 7, [{"qMode": 1, "qPartial": False, "qDebug": False}]),
        ("GetProgress", -1, [0]),
    ]
    assert_no_writes(engine)


async def test_clean_nonterminal_progress_polls_to_success():
    engine = Engine(
        intermediate={"qFinished": False, "qErrorData": []},
        result={"qResult": {"qSuccess": True, "qFailureData": {"qErrors": []}}},
    )
    observed = []
    await reload_open_document(
        engine, 7, poll_seconds=0.005, on_progress=lambda *args: observed.append(args)
    )
    assert observed == [(False, 0), (True, 0)]
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress", "GetProgress"]


@pytest.mark.parametrize(
    "result",
    [
        {"qSuccess": False},
        {"qSuccess": True, "qEndedWithMemoryConstraint": True},
        {"qSuccess": True, "qFailureData": {"qErrors": [{"qMessage": "private"}]}},
    ],
)
async def test_rejects_reload_or_indexing_failure(result):
    engine = Engine(result={"qResult": result})
    with pytest.raises(ReloadRejectedError, match="do not save") as error:
        await reload_open_document(engine, 7)
    assert "private" not in str(error.value)
    assert engine.calls.count("DoReloadEx") == 1
    assert_no_writes(engine)


async def test_terminal_indexing_errors_reject_a_successful_reload_result():
    # DoReloadEx says success; the terminal progress reports error data.
    engine = Engine(
        progress={"qProgressData": {"qFinished": True, "qErrorData": [{"qMessage": "private"}]}}
    )
    with pytest.raises(ReloadRejectedError, match="do not save") as error:
        await reload_open_document(engine, 7)
    assert "private" not in str(error.value)
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


async def test_earlier_errors_are_not_lost_when_terminal_progress_is_clean():
    engine = Engine(intermediate={"qFinished": False, "qErrorData": [{"qMessage": "private"}]})
    observed = []
    with pytest.raises(ReloadRejectedError):
        await reload_open_document(
            engine, 7, poll_seconds=0.005, on_progress=lambda *args: observed.append(args)
        )
    assert observed[0] == (False, 1)
    assert observed[-1] == (True, 0)
    assert_no_writes(engine)


@pytest.mark.parametrize(
    "engine_options",
    [
        {"progress": {"qFinished": False, "qErrorData": []}},
        {"progress": {"qFinished": True}},
        {"progress": ["qFinished", "qErrorData"]},
        {"progress": {"qProgressData": {"qFinished": True, "qErrorData": {"qMessage": "x"}}}},
        {"progress": {"qProgressData": {"qFinished": True, "qErrorData": None}}},
        {"progress": {"qProgressData": {"qFinished": 1, "qErrorData": []}}},
        {"progress": None},
        {"progress": []},
        {"progress": "finished"},
        {"result": {"qResult": {}}},
        {"result": {"qResult": {"qSuccess": True, "qFailureData": {"qErrors": None}}}},
        {"result": {"qResult": {"qSuccess": True, "qFailureData": ["qErrors"]}}},
        # "false" and 1 are truthy but not the boolean the Engine contract requires.
        {"result": {"qResult": {"qSuccess": "false"}}},
        {"result": {"qResult": {"qSuccess": True, "qEndedWithMemoryConstraint": 1}}},
    ],
)
async def test_malformed_or_nonterminal_evidence_is_uncertain(engine_options):
    engine = Engine(**engine_options)
    with pytest.raises(ReloadUncertainError):
        await reload_open_document(engine, 7)
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


@pytest.mark.parametrize("failure", [None, {}, {"qErrors": []}])
async def test_empty_failure_data_allows_terminal_success(failure):
    engine = Engine(result={"qResult": {"qSuccess": True, "qFailureData": failure}})
    await reload_open_document(engine, 7)
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


@pytest.mark.parametrize("known_errors", [{}, {"qErrors": []}])
async def test_unrecognized_failure_data_never_proves_success(known_errors):
    engine = Engine(
        result={
            "qResult": {
                "qSuccess": True,
                "qFailureData": {**known_errors, "otherDiagnostic": "synthetic private detail"},
            }
        }
    )
    with pytest.raises(ReloadUncertainError, match="post-load diagnostics") as error:
        await reload_open_document(engine, 7)
    assert "synthetic private detail" not in str(error.value)
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


async def test_partial_progress_without_an_error_inventory_is_never_terminal():
    engine = Engine(intermediate={"qFinished": False})
    observed = []
    with pytest.raises(ReloadUncertainError):
        await reload_open_document(
            engine, 7, poll_seconds=0.005, on_progress=lambda *args: observed.append(args)
        )
    assert observed == []
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


async def test_terminal_looking_progress_before_the_reply_is_not_success():
    class Flipping(Engine):
        """Report a terminal state before the reload reply, then a non-terminal one."""

        async def rpc(self, handle, method, params, timeout_ms):
            if method == "DoReloadEx":
                self.requests.append((method, handle, params))
                await self.observed.wait()
                return self.result
            if method == "GetProgress":
                self.requests.append((method, handle, params))
                reply = NON_TERMINAL if self.observed.is_set() else TERMINAL_CLEAN
                self.observed.set()
                return reply
            return await super().rpc(handle, method, params, timeout_ms)

    engine = Flipping()
    observed = []
    with pytest.raises(ReloadUncertainError, match="terminal reload progress"):
        await reload_open_document(
            engine, 7, poll_seconds=0.005, on_progress=lambda *args: observed.append(args)
        )
    assert observed == [(True, 0), (False, 0)]
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress", "GetProgress"]
    assert_no_writes(engine)


async def test_transport_failure_is_uncertain_not_rejected():
    class Broken(Engine):
        async def rpc(self, handle, method, params, timeout_ms):
            if method == "DoReloadEx":
                self.requests.append((method, handle, params))
                raise ConnectionError("Engine socket closed during reload")
            return await super().rpc(handle, method, params, timeout_ms)

    engine = Broken()
    with pytest.raises(ReloadUncertainError, match="Check server status") as error:
        await reload_open_document(engine, 7)
    assert isinstance(error.value.__cause__, ConnectionError)
    assert not isinstance(error.value, ReloadRejectedError)
    assert engine.calls == ["ConfigureReload", "DoReloadEx"]


async def test_timeout_does_not_replay_save_or_assume_server_cancellation():
    class Stalled(Engine):
        async def rpc(self, handle, method, params, timeout_ms):
            if method == "DoReloadEx":
                self.requests.append((method, handle, params))
                await asyncio.Event().wait()
            return await super().rpc(handle, method, params, timeout_ms)

    engine = Stalled()
    with pytest.raises(ReloadUncertainError, match="Check server status"):
        await reload_open_document(engine, 7, timeout_seconds=0.03, poll_seconds=1)
    assert engine.calls == ["ConfigureReload", "DoReloadEx"]
    assert_no_writes(engine)


async def test_polling_stays_bounded_when_every_request_hangs():
    class Hung(Engine):
        async def rpc(self, handle, method, params, timeout_ms):
            self.requests.append((method, handle, params))
            if method == "ConfigureReload":
                return {}
            await asyncio.Event().wait()

    engine = Hung()
    started = time.monotonic()
    with pytest.raises(ReloadUncertainError, match="Check server status"):
        await reload_open_document(engine, 7, timeout_seconds=0.05, poll_seconds=0.005)
    assert time.monotonic() - started < 5
    assert engine.calls == ["ConfigureReload", "DoReloadEx", "GetProgress"]
    assert_no_writes(engine)


async def test_cancellation_during_final_admission_does_not_dispatch_or_cancel_a_reload():
    engine = Engine()
    checking = asyncio.Event()

    async def before_reload():
        checking.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(reload_open_document(engine, 7, before_reload=before_reload))
    try:
        await asyncio.wait_for(checking.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert engine.calls == ["ConfigureReload"]


async def test_cancellation_propagates_without_save_cancel_or_retry():
    class Started(Engine):
        def __init__(self):
            super().__init__()
            self.reloading = asyncio.Event()

        async def rpc(self, handle, method, params, timeout_ms):
            if method == "DoReloadEx":
                self.requests.append((method, handle, params))
                self.reloading.set()
                await asyncio.Event().wait()
            return await super().rpc(handle, method, params, timeout_ms)

    engine = Started()
    task = asyncio.create_task(reload_open_document(engine, 7, poll_seconds=5))
    await engine.reloading.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.calls == ["ConfigureReload", "DoReloadEx"]
    assert_no_writes(engine)


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({}, None),
        (
            {"result": {"qResult": {"qSuccess": True, "qFailureData": {"qErrors": [{}]}}}},
            ReloadRejectedError,
        ),
        (
            {"result": {"qResult": {"qSuccess": True, "qEndedWithMemoryConstraint": True}}},
            ReloadRejectedError,
        ),
        ({"intermediate": {"qFinished": False, "qErrorData": [{}]}}, ReloadRejectedError),
        ({"progress": {"qFinished": True}}, ReloadUncertainError),
    ],
)
async def test_temporary_monitor_requires_clean_reload_evidence(options, error):
    engine = Engine(**options)
    events = []
    work = monitored_reload(engine, 7, "SessionApp_test", events.append, poll_seconds=0.005)
    if error is None:
        assert await work == SUCCESS
    else:
        with pytest.raises(error):
            await work
    assert any(e["event"] == "complete" for e in events) is (error is None)
    assert engine.calls.count("DoReloadEx") == 1
    assert "DoSave" not in engine.calls and "CancelReload" not in engine.calls


async def test_interrupted_temporary_monitor_requests_cancel_without_claiming_completion():
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Disposable(Engine):
        async def rpc(self, handle, method, params, timeout_ms):
            self.requests.append((method, handle, params))
            if method == "DoReloadEx":
                started.set()
                await cancelled.wait()
                return SUCCESS
            if method == "CancelReload":
                cancelled.set()
                return {}
            assert method == "GetProgress"
            return TERMINAL_CLEAN

    engine, events = Disposable(), []
    monitor = asyncio.create_task(monitored_reload(engine, 7, "SessionApp_test", events.append))
    await started.wait()
    monitor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await monitor
    assert engine.calls == ["DoReloadEx", "CancelReload", "GetProgress"]
    assert not any(event["event"] == "complete" for event in events)


async def test_invalid_inputs_never_call_engine():
    engine = Engine()
    for handle, timeout in [(-1, 1), (7, float("nan")), (7, float("inf"))]:
        with pytest.raises(ValueError):
            await reload_open_document(engine, handle, timeout_seconds=timeout)
    assert not engine.calls

    events = []
    for bad in (float("nan"), float("inf"), 0.0, -1.0):
        with pytest.raises(ValueError, match="positive and finite"):
            await monitored_reload(engine, 7, "SessionApp_1", events.append, timeout_seconds=bad)
    assert not events and not engine.calls
