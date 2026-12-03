"""Run a standalone coroutine so SIGTERM/SIGHUP still reach its cleanup.

Python's default SIGTERM exits without running ``finally`` blocks, which would
skip the Qlik proxy logout and leave a session slot held until the inactivity
timeout. Agent tools commonly stop long commands with SIGTERM. Here the first
signal cancels the main task, exactly as asyncio already does for SIGINT, so
``async with`` cleanup (including logout) runs. Later signals are ignored while
cleanup finishes; ``kill -9`` still bypasses everything.
"""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Coroutine
from typing import Any

STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class StopRequested(Exception):
    """The command was stopped by a signal after its cleanup ran."""


def run_stoppable[T](coro: Coroutine[Any, Any, T]) -> T:
    received: list[str] = []
    previous = {sig: signal.getsignal(sig) for sig in STOP_SIGNALS}
    # A signal the parent chose to ignore (e.g. nohup's SIGHUP) stays ignored.
    handled = tuple(sig for sig in STOP_SIGNALS if previous[sig] is not signal.SIG_IGN)

    async def main() -> T:
        task = asyncio.current_task()
        assert task is not None
        loop = asyncio.get_running_loop()

        def stop(sig: signal.Signals) -> None:
            if not received:
                received.append(sig.name)
                task.cancel()

        for sig in handled:
            loop.add_signal_handler(sig, stop, sig)
        try:
            return await coro
        finally:
            # Keep ignoring repeats until asyncio.run returns.
            for sig in handled:
                loop.remove_signal_handler(sig)
                signal.signal(sig, signal.SIG_IGN)

    try:
        return asyncio.run(main())
    except asyncio.CancelledError:
        if received:
            raise StopRequested(f"stopped by {received[0]}; cleanup ran") from None
        raise
    finally:
        for sig, handler in previous.items():
            if handler is not None:  # None: installed outside Python; cannot restore
                signal.signal(sig, handler)
