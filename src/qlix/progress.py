"""Best-effort CLI progress, separate from review artifacts and error reporting."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic

PROGRESS_MODES = ("auto", "plain", "never")


class Progress:
    def __init__(self, mode: str | None, *, auto_allowed: bool = True) -> None:
        if mode is None:
            mode = os.environ.get("QLIX_PROGRESS", "auto")
            if mode not in PROGRESS_MODES:
                raise ValueError(f"QLIX_PROGRESS must be one of: {', '.join(PROGRESS_MODES)}.")
        self.enabled = mode == "plain" or (mode == "auto" and auto_allowed and sys.stderr.isatty())
        self.started = monotonic()

    def __call__(self, message: str) -> None:
        if self.enabled:
            try:
                print(f"[{monotonic() - self.started:.1f}s] {message}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                # Losing a progress stream must not interrupt a deployment.
                self.enabled = False

    @contextmanager
    def waiting(self, message: str) -> Iterator[None]:
        """Print once after one second, unless the operation has already ended."""
        if not self.enabled:
            yield
            return

        from threading import Timer

        timer = Timer(1.0, self, (message,))
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:
            # Progress is optional even if the process cannot start a thread.
            yield
            return
        try:
            yield
        finally:
            timer.cancel()
            timer.join()
