# Plan 003: Stop the browser transport from hiding a dead Chrome CDP connection from the broker

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- src/qlix/engine/client.py tests/test_browser_fallbacks.py`
> If either file changed since this plan was written, compare the "Current state"
> excerpts against the live code before proceeding; on a mismatch, treat it as a STOP
> condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

The broker reacts to a lost browser attachment by name: `src/qlix/broker.py:1142-1153` matches
`type(exc).__name__` against `("TerminalPageUnavailableError", "CdpPageUnavailableError")` and, on a
match, sets `state="disconnected"`, records a reason, and stops. A `chrome-cdp` broker is supposed
to leave `ready` when Chrome goes away. But `BrowserEngineTransport` — the only path a real
`chrome-cdp` broker uses — converts every non-terminal exception into a generic `QlikEngineError`,
so a `CdpPageUnavailableError` never reaches the broker. The broker keeps reporting `ready` and
every later call fails with an opaque message, until the user disconnects by hand. The existing
test does not catch this because `tests/test_broker.py` replaces the whole client module with a
fake that raises the CDP error directly, bypassing the real transport.

Measured at `16fc0a1` with a page whose `evaluate` raises `CdpPageUnavailableError`, against the
real `BrowserEngineTransport`:

```
rpc                       -> QlikEngineError: Chrome CDP connection closed.        # wrapped: the bug
open (fresh transport)    -> CdpPageUnavailableError: Chrome CDP connection closed. # escapes only by accident
open (_installed = True)  -> QlikEngineError: Chrome CDP connection closed.         # wrapped: the bug
```

`open` escapes today only because `_ensure_shim()` runs *outside* the `try` block, so the very first
CDP failure happens before the wrapper is reached. Every `open` after the shim is installed — and
every `rpc`, which is where a broker actually notices a dead Chrome — is wrapped. The fix must cover
both methods, and the tests must pre-set `_installed` or they cannot distinguish fixed from broken.

## Current state

`src/qlix/engine/client.py`

Module-level import (line ~55):

```python
from .terminal_page import TerminalPageUnavailableError
```

`BrowserEngineTransport.open` (line ~473) and `.rpc` (line ~485):

```python
    async def open(self, websocket_url: str) -> Any:
        await self._ensure_shim()          # <-- outside the try: this is why `open` escapes today
        try:
            return await self._page.evaluate(
                "(url) => window.__qlikEngine.open(url)", websocket_url
            )
        except TerminalPageUnavailableError:
            raise
        except Exception as error:
            raise _translate_error(str(error)) from error
```

```python
    async def rpc(
        self,
        handle: int,
        method: str,
        params: list[Any] | None = None,
        timeout_ms: int | None = None,
    ) -> Any:
        payload = [handle, method, params if params is not None else [], timeout_ms]
        try:
            return await self._page.evaluate(
                "([handle, method, params, timeoutMs]) =>"
                " window.__qlikEngine.rpc(handle, method, params, timeoutMs)",
                payload,
            )
        except TerminalPageUnavailableError:
            raise
        except Exception as error:
            raise _translate_error(str(error)) from error
```

`_translate_error(message: str)` (line ~107) builds a `QlikEngineError` (or
`QlikSessionLimitError`) from the message text only, so the exception *class* is lost.

`src/qlix/engine/chrome_cdp.py` — defines the classes and is cheap to import (no `websockets`
import at module level):

```python
class CdpPageError(RuntimeError):
    """The attached Chrome CDP tab could not be evaluated safely."""

class CdpPageUnavailableError(CdpPageError):
    """The attached Chrome connection is gone."""
```

`CdpPage.evaluate` raises `CdpPageUnavailableError` when the CDP socket is closed (see
`chrome_cdp.py:383-409`).

`src/qlix/broker.py:1142-1153` — the consumer that never sees it:

```python
                elif (
                    type(exc).__name__
                    in ("TerminalPageUnavailableError", "CdpPageUnavailableError")
                    and not stop.is_set()
                ):
                    unavailable = (
                        "chrome-cdp connection closed"
                        if type(exc).__name__ == "CdpPageUnavailableError"
                        else "terminal-browser target unavailable"
                    )
                    state.update(state="disconnected", reason=unavailable)
                    request_stop()
```

Why the existing test is blind: `tests/test_broker.py` builds a fake package whose
`qlix/engine/client.py` defines a no-op `BrowserEngineTransport`, so
`test_chrome_cdp_unavailable_disconnects_broker` (line ~1999) raises the CDP error from the fake
`EngineSession.rpc` and never exercises the real wrapper.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| New transport tests | `uv run pytest -q tests/test_browser_fallbacks.py` | all pass |
| Broker lifecycle | `uv run pytest -q tests/test_broker.py` | all pass |
| Engine/import budget | `uv run pytest -q tests/test_cli_help.py` | all pass |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Format | `uv run ruff format --check src tests` | `… already formatted` |
| Types | `uv run mypy src` | `Success: no issues found` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0 |

## Scope

**In scope**:
- `src/qlix/engine/client.py`
- `tests/test_browser_fallbacks.py`

**Out of scope** (do NOT touch):
- `src/qlix/broker.py` — the broker's name-based match is correct once the error actually arrives;
  do not change it to match message text instead.
- `src/qlix/engine/chrome_cdp.py` — its error classes are right; only their survival through the
  transport is being fixed.
- `tests/test_broker.py` — its fake deliberately replaces the client module. Do not make it import
  the real transport; the new test lives in `tests/test_browser_fallbacks.py`.
- `_translate_error` — keep it as the fallback for every other failure.

## Git workflow

- Branch: `advisor/003-cdp-unavailable-reexport` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `fix(engine): re-raise a lost Chrome CDP connection instead of a generic Engine error`.
- Do not push or open a PR.

## Steps

### Step 1: Let `CdpPageUnavailableError` through the browser transport

In `src/qlix/engine/client.py`, import the class alongside the existing terminal-page import:

```python
from .chrome_cdp import CdpPageUnavailableError
from .terminal_page import TerminalPageUnavailableError
```

Then add a re-raising branch **before** the catch-all in both `open` and `rpc`, so the two methods
read:

```python
        except TerminalPageUnavailableError:
            raise
        except CdpPageUnavailableError:
            # A lost CDP socket is a connection state, not an Engine error: the
            # broker disconnects the connection when it sees this type.
            raise
        except Exception as error:
            raise _translate_error(str(error)) from error
```

Keep the comment once (in `open`); the `rpc` copy can be bare.

Import-cycle check is part of Step 3: `chrome_cdp` imports only `asyncio`, stdlib, and
`.terminal_page`, and `websockets` stays lazily imported inside its methods, so the new
module-level import adds no optional dependency and no cycle. If the import fails with a cycle,
STOP — do not work around it with a lazy import inside the `except`.

**Verify**: `uv run mypy src/qlix/engine/client.py` → `Success: no issues found`.

### Step 2: Prove the real transport now surfaces the class

Add to `tests/test_browser_fallbacks.py` (read the file first for its import block and style;
`CdpPageUnavailableError` is already imported there):

A minimal fake page plus three tests. **Every test that must fail before the fix sets
`_installed = True`** — without it `_ensure_shim` raises first and the test passes on broken code,
which is worse than no test:

```python
class _ClosedPage:
    """A page whose evaluation fails because the CDP socket is gone."""

    async def evaluate(self, *_args, **_kwargs):
        raise CdpPageUnavailableError("Chrome CDP connection closed.")


async def test_browser_transport_reraises_a_lost_cdp_connection_on_open_when_shim_loaded():
    transport = BrowserEngineTransport(_ClosedPage())
    transport._installed = True  # a real transport is reused; only the first call installs
    with pytest.raises(CdpPageUnavailableError):
        await transport.open("wss://hub.invalid/app/")


async def test_browser_transport_reraises_a_lost_cdp_connection_on_rpc():
    transport = BrowserEngineTransport(_ClosedPage())
    transport._installed = True
    with pytest.raises(CdpPageUnavailableError):
        await transport.rpc(1, "GetDocList")


async def test_browser_transport_keeps_the_class_on_the_first_open():
    # Today this passes for an accidental reason (_ensure_shim runs outside the try).
    # This test pins that behaviour so a future refactor cannot silently lose it.
    transport = BrowserEngineTransport(_ClosedPage())
    with pytest.raises(CdpPageUnavailableError):
        await transport.open("wss://hub.invalid/app/")
```

Import `BrowserEngineTransport` from `qlix.engine.client`. Touching the private `_installed`
attribute is intentional and unavoidable here: it is the only way to reach the wrapped branch.
Do not add a setter or a test-only constructor argument to production code for this.

Before committing, prove each guard test actually distinguishes broken from fixed: revert Step 1
(delete the two `except CdpPageUnavailableError:` branches), run the file, and confirm the `rpc` test
and the `_installed` `open` test FAIL while the third still passes. Restore the fix afterwards.

Also add one control test proving the fallback still works:

```python
async def test_browser_transport_still_translates_engine_errors():
    class _FailingPage:
        async def evaluate(self, *_args, **_kwargs):
            raise RuntimeError("Qlik Engine RPC error (code 27): Object not found")

    transport = BrowserEngineTransport(_FailingPage())
    transport._installed = True
    with pytest.raises(QlikEngineError) as raised:
        await transport.rpc(1, "GetDocList")
    assert not isinstance(raised.value, CdpPageUnavailableError)
```

**Verify**: `uv run pytest -q tests/test_browser_fallbacks.py` → all pass, including four new
tests.

### Step 3: Confirm the import budget and the broker suite are unaffected

`tests/test_cli_help.py` asserts that early CLI commands do not import heavy modules; confirm the
new module-level import did not break the budget, and that the broker's fake-based tests still
pass.

**Verify**:
- `uv run pytest -q tests/test_cli_help.py` → all pass
- `uv run pytest -q tests/test_broker.py` → all pass (this file takes ~85 s)

## Test plan

New tests in `tests/test_browser_fallbacks.py`: the class survives `open`, survives `rpc`, and a
non-CDP failure still becomes a `QlikEngineError`. Model the coroutine style on the existing
`async def test_cdp_page_surfaces_unavailable_after_close` in the same file (around line 320).

Verification: `uv run pytest -q tests/test_browser_fallbacks.py` → all pass.

## Done criteria

ALL must hold:

- [ ] `grep -c "except CdpPageUnavailableError" src/qlix/engine/client.py` returns `2`
- [ ] `grep -n "from .chrome_cdp import" src/qlix/engine/client.py` shows the new import
- [ ] `uv run pytest -q tests/test_browser_fallbacks.py` passes with four new tests, two of which fail when the fix is reverted
- [ ] `uv run pytest -q tests/test_broker.py tests/test_cli_help.py` passes
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] Full gate exits 0
- [ ] `git status --porcelain` lists only `src/qlix/engine/client.py`, `tests/test_browser_fallbacks.py`,
      `plans/README.md`
- [ ] `plans/README.md` status row for 003 updated

## STOP conditions

Stop and report (do not improvise) if:

- The `open`/`rpc` bodies do not match the excerpts (code drifted), or `_translate_error` has been
  moved into a shared helper that both paths already use.
- Importing `chrome_cdp` at module level in `client.py` produces a circular import.
- `tests/test_cli_help.py::test_early_cli_does_not_load_heavy_runtime_modules` fails because
  `chrome_cdp` pulls in a heavy module — report which one; do not add `chrome_cdp` to the allowed
  list.
- `tests/test_broker.py` fails in a way that suggests the broker's name-based match also needs
  changing: report it as a separate finding.

## Maintenance notes

- The broker matches exception **class names** rather than classes to keep `qlix.broker` free of
  engine imports. If a third "connection lost" error type appears, it must be added to both the
  broker's tuple and the transport's re-raise list; consider centralising the tuple in
  `client.py` behind a single `ConnectionLostError` base at that point.
- The fake client module in `tests/test_broker.py` can silently hide transport regressions. A
  reviewer should confirm new transport behaviour is tested against the real class, as here.
