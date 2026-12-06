import asyncio

import pytest

from qlix.engine.reload import (
    ReloadRejectedError,
    ReloadUncertainError,
    monitored_reload,
    reload_open_document,
)


class Engine:
    def __init__(self, *, result=None, progress=None, intermediate=None):
        self.result = {"qResult": {"qSuccess": True}} if result is None else result
        self.progress = (
            {"qProgressData": {"qFinished": True, "qErrorData": []}}
            if progress is None
            else progress
        )
        self.intermediate = intermediate
        self.observed = asyncio.Event()
        self.calls = []

    async def rpc(self, handle, method, params, timeout_ms):
        self.calls.append(method)
        assert timeout_ms > 0
        if method == "ConfigureReload":
            assert handle == -1 and params == [True, True, False]
            return {}
        if method == "DoReloadEx":
            assert handle == 7 and params == [{"qMode": 1, "qPartial": False, "qDebug": False}]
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
    assert "DoSave" not in engine.calls


async def test_earlier_errors_are_not_lost_when_terminal_progress_is_clean():
    engine = Engine(intermediate={"qFinished": False, "qErrorData": [{"qMessage": "private"}]})
    observed = []
    with pytest.raises(ReloadRejectedError):
        await reload_open_document(
            engine, 7, poll_seconds=0.005, on_progress=lambda *args: observed.append(args)
        )
    assert observed[0] == (False, 1)
    assert observed[-1] == (True, 0)


@pytest.mark.parametrize(
    "engine_options",
    [
        {"progress": {"qFinished": False, "qErrorData": []}},
        {"progress": {"qFinished": True}},
        {"progress": ["qFinished", "qErrorData"]},
        {"progress": {"qProgressData": {"qFinished": True, "qErrorData": {"qMessage": "x"}}}},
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


async def test_transport_failure_is_uncertain_not_rejected():
    class Broken(Engine):
        async def rpc(self, handle, method, params, timeout_ms):
            if method == "DoReloadEx":
                self.calls.append(method)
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
                self.calls.append(method)
                await asyncio.Event().wait()
            return await super().rpc(handle, method, params, timeout_ms)

    engine = Stalled()
    with pytest.raises(ReloadUncertainError, match="Check server status"):
        await reload_open_document(engine, 7, timeout_seconds=0.03, poll_seconds=1)
    assert engine.calls == ["ConfigureReload", "DoReloadEx"]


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
