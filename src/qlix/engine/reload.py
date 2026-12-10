"""Qlik reload mechanics for caller-owned Engine sessions; never save or open apps."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from typing import Any, Protocol


class ReloadSession(Protocol):
    async def rpc(self, handle: int, method: str, params: list[Any], timeout_ms: int) -> Any: ...


class ReloadUncertainError(RuntimeError):
    """The reload may have run; verify the app and shared outputs before any retry."""


class ReloadRejectedError(RuntimeError):
    """Engine reports failure or errors on a finished reload; never save on this result."""


def _check_progress(reply: object) -> tuple[bool, int]:
    if not isinstance(reply, dict):
        raise ReloadUncertainError("Engine did not provide reload progress.")
    progress = reply.get("qProgressData", reply)
    if not isinstance(progress, dict) or not isinstance(progress.get("qErrorData"), list):
        raise ReloadUncertainError("Engine did not provide a reload error inventory.")
    return progress.get("qFinished") is True, len(progress["qErrorData"])


def _require_clean_reload(reply: object, *, finished: bool, errors_seen: bool) -> None:
    """Only a successful reply and clean progress observed through termination prove completion."""
    if not finished:
        raise ReloadUncertainError(
            "Engine did not confirm terminal reload progress; do not retry yet."
        )
    if not isinstance(reply, dict) or not isinstance(reply.get("qResult"), dict):
        raise ReloadUncertainError("Engine did not return a reload result.")
    result = reply["qResult"]
    failure = result.get("qFailureData")
    memory = result.get("qEndedWithMemoryConstraint", False)
    # FailureData documents qErrors only. An unknown diagnostic is not proof
    # of a clean reload, even when the recognized error list is empty.
    if failure is not None and (
        not isinstance(failure, dict)
        or failure.keys() - {"qErrors"}
        or ("qErrors" in failure and not isinstance(failure["qErrors"], list))
    ):
        raise ReloadUncertainError(
            "Engine returned malformed or unrecognized post-load diagnostics."
        )
    if type(result.get("qSuccess")) is not bool or type(memory) is not bool:
        raise ReloadUncertainError("Engine did not return valid reload status flags.")
    if not result["qSuccess"] or memory or (failure and failure.get("qErrors")) or errors_seen:
        raise ReloadRejectedError("Engine reported reload or indexing errors; do not save.")


async def reload_open_document(
    session: ReloadSession,
    handle: int,
    *,
    timeout_seconds: float = 600,
    poll_seconds: float = 10,
    before_reload: Callable[[], Awaitable[None]] | None = None,
    on_progress: Callable[[bool, int], None] | None = None,
) -> None:
    """Run one full reload of an already authorized document without saving it.

    Use a dedicated Engine session with no competing reload/save or progress
    consumers: GetProgress(0) is not request-ID scoped. The caller owns backup,
    domain validation, recovery, save, and any cancellation policy. After
    ConfigureReload, await before_reload to recheck the review and install any
    write-ahead claims. No DoReloadEx is scheduled if either step fails. Once
    dispatched, script STORE side effects can occur even if the helper raises.
    No raw diagnostics, script text, or log paths reach the progress callback.
    """
    if type(handle) is not int or handle <= 0:
        raise ValueError("An open document handle is required.")
    if not all(math.isfinite(value) and value > 0 for value in (timeout_seconds, poll_seconds)):
        raise ValueError("Monitoring durations must be positive and finite.")
    await session.rpc(-1, "ConfigureReload", [True, True, False], timeout_ms=10000)
    if before_reload is not None:
        await before_reload()
    task = asyncio.create_task(
        session.rpc(
            handle,
            "DoReloadEx",
            [{"qMode": 1, "qPartial": False, "qDebug": False}],
            timeout_ms=max(1, math.ceil(timeout_seconds * 1000)),
        )
    )
    errors_seen = False

    async def observe() -> tuple[bool, int]:
        finished, count = _check_progress(
            await session.rpc(-1, "GetProgress", [0], timeout_ms=10000)
        )
        if on_progress is not None:
            on_progress(finished, count)
        return finished, count

    try:
        async with asyncio.timeout(timeout_seconds):
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=poll_seconds)
                if not done:
                    _, count = await observe()
                    errors_seen |= count > 0
            reply = await task
            finished, count = await observe()
            errors_seen |= count > 0
    except Exception as error:
        raise ReloadUncertainError(
            "Reload outcome is uncertain; no save or cancellation was attempted. "
            "Check server status and shared outputs before retrying."
        ) from error
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    _require_clean_reload(reply, finished=finished, errors_seen=errors_seen)


async def monitored_reload(
    session: Any,
    handle: int,
    session_app_id: str,
    record: Callable[[dict[str, Any]], None],
    *,
    timeout_seconds: float = 600,
    poll_seconds: float = 10,
    cancel_wait_seconds: float = 20,
) -> dict[str, Any]:
    """Keep diagnostics and request cancellation before releasing a timed-out session.

    The caller must own this dedicated session and its newly created session app.
    Raw progress can contain script literals: record it only in private local files.
    Cancellation acceptance is not proof that the reload has stopped.
    """
    if not session_app_id.startswith("SessionApp_"):
        raise ValueError("Only a temporary session app may be monitored")
    if not all(
        math.isfinite(value) and value > 0
        for value in (timeout_seconds, poll_seconds, cancel_wait_seconds)
    ):
        raise ValueError("Monitoring durations must be positive and finite")
    record({"event": "start", "session_app_id": session_app_id, "handle": handle})
    task = asyncio.create_task(
        session.rpc(
            handle,
            "DoReloadEx",
            [{"qMode": 1, "qPartial": False, "qDebug": False}],
            timeout_ms=int((timeout_seconds + cancel_wait_seconds + 30) * 1000),
        )
    )
    deadline = asyncio.get_running_loop().time() + timeout_seconds

    errors_seen = False

    async def progress() -> bool:
        nonlocal errors_seen
        value = await session.rpc(-1, "GetProgress", [0], timeout_ms=10000)
        record({"event": "progress", "value": value})
        finished, count = _check_progress(value)
        errors_seen |= count > 0
        return finished

    try:
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("Temporary reload exceeded its monitoring deadline")
            done, _ = await asyncio.wait({task}, timeout=min(poll_seconds, remaining))
            if not done:
                await progress()
        result = await task
        finished = await progress()
        _require_clean_reload(result, finished=finished, errors_seen=errors_seen)
        record({"event": "complete", "result": result})
        return result
    except BaseException:
        if not task.done() or (not task.cancelled() and task.exception() is not None):
            record({"event": "cancel_requested"})
            try:
                await session.rpc(
                    -1,
                    "CancelReload",
                    ["Isolated validation deadline or interruption"],
                    timeout_ms=10000,
                )
                done, _ = await asyncio.wait({task}, timeout=cancel_wait_seconds)
                record({"event": "cancel_result", "request_finished": bool(done)})
                await progress()
            except Exception as error:
                record({"event": "cancel_uncertain", "error_type": type(error).__name__})
        else:
            # A transport timeout may end the client task while the server reload continues.
            try:
                await progress()
            except Exception as error:
                record(
                    {
                        "event": "progress_unavailable",
                        "error_type": type(error).__name__,
                    }
                )
        raise
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
