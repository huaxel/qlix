# Plan 006: Make the broker's shutdown waits test-tunable so the broker suite stops burning wall-clock time

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- src/qlix/broker.py tests/test_broker.py tests/test_certificate.py`
> If any listed file changed since this plan was written, compare the "Current state"
> excerpts against the live code before proceeding; on a mismatch, treat it as a STOP
> condition.

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none
- **Category**: perf (test suite / CI)
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

The full gate runs `pytest -q` in about 121 s. `tests/test_broker.py` alone takes about 85 s, and
two of its tests account for ~21 s of that purely by waiting on production shutdown timeouts that
the test cannot shorten: a hardcoded 15-second `os._exit` deadline and a hardcoded 5+2 second grace
for an in-flight operation. Every plan in this repository ends with a gate run, so this cost is paid
repeatedly and discourages running the gate at all. Making two timeouts overridable by an
environment variable — with production defaults unchanged — lets those tests assert the same
behaviour in a fraction of a second.

This plan deliberately does **not** change production timing. The 15-second deadline, the 5-second
grace and the 2-second cancel grace keep their values for real users.

## Current state

`src/qlix/broker.py`

Hardcoded hard-exit deadline, `broker.py:1425-1434` (inside the `__main__` entry point, before
`asyncio.run`):

```python
    if len(sys.argv) in (4, 5, 7):
        # Keep the deadline armed through asyncio.run's own task cancellation.
        # It must expire before the client's 20-second lease wait.
        # No I/O in the fallback. Closing the Playwright pipe hands Chromium
        # shutdown to its driver; leave all browser profile locks untouched.
        shutdown_deadline = Timer(15, os._exit, args=(1,))
        shutdown_deadline.daemon = True
```

Hardcoded in-flight grace, `broker.py:1206-1213` (inside `_hold_ready_session`):

```python
        # Let the active Engine operation close its session before proxy
        # logout. If it stalls, cancel it and give cleanup a short grace.
        if (operation := active_operation) is not None:
            _, pending = await asyncio.wait((operation,), timeout=5)
            if pending:
                operation.cancel()
                await asyncio.wait((operation,), timeout=2)
```

The client-side lease wait that bounds the deadline: `disconnect()` polls for up to 20 seconds
(`broker.py:621-641`, `deadline = time.monotonic() + 20`).

Existing precedent for an env-configured duration, `broker.py:454-467`:

```python
DEFAULT_IDLE_TIMEOUT = 1200.0


def _parse_idle_timeout(value: float | None) -> float:
    if value is None:
        raw = os.environ.get("QLIK_IDLE_TIMEOUT", "").strip()
        if not raw:
            return DEFAULT_IDLE_TIMEOUT
        try:
            value = float(raw)
        except ValueError:
            raise ValueError("QLIK_IDLE_TIMEOUT must be a non-negative number") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError("--idle-timeout must be finite and non-negative")
    return float(value)
```

`math` is already imported in `broker.py`.

Measured baselines on this commit (Apple laptop, Python 3.12 venv at `.venv/`):

| Command | Time |
|---|---|
| `uv run pytest -q --durations=15 tests/test_broker.py` (whole file) | ~85 s |
| `…::Lifecycle::test_stalled_browser_cleanup_does_not_hold_broker_lease` | 16.65 s |
| `…::Lifecycle::test_disconnect_cancels_overdue_rpc` | 6.07 s |
| one `qlix connect --wait` against the fake engine | ~0.41 s |
| one `qlix disconnect` against the fake engine | ~0.22 s |

The 16.65 s test hangs the fake browser's cleanup forever (`FAKE_HANG_CLEANUP` in
`tests/test_broker.py`), so the only thing that ends it is the 15-second `Timer`. The 6.07 s test
blocks an RPC (`FAKE_BLOCK_RPC`), so shutdown pays the 5+2 second grace.

Test harness facts you need (`tests/test_broker.py`):

- `CLI = [sys.executable, "-m", "qlix.cli"]`; `Lifecycle._call(env, *args, ok=True, timeout=30)` runs one
  CLI subprocess and returns parsed JSON.
- `make_env(tmp, **extra)` copies the package into `tmp/qlix`, swaps `qlix/engine/client.py` for the
  `FAKE` module, and returns an env dict; `**extra` is how per-test environment variables are set
  (for example `make_env(tmp, FAKE_BLOCK_RPC="1")`).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Baseline durations | `uv run pytest -q --durations=15 tests/test_broker.py` | all pass; note the totals |
| Two slow tests | `uv run pytest -q tests/test_broker.py -k "stalled_browser_cleanup or disconnect_cancels_overdue_rpc"` | 2 passed, far faster than before |
| Broker suite | `uv run pytest -q tests/test_broker.py` | all pass |
| Cert suite | `uv run pytest -q tests/test_certificate.py` | all pass |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Format | `uv run ruff format --check src tests` | `… already formatted` |
| Types | `uv run mypy src` | `Success: no issues found` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0 |

## Scope

**In scope**:
- `src/qlix/broker.py` (the two timing sites plus one small parsing helper)
- `tests/test_broker.py` (pass the new env vars in the two slow tests)
- `tests/test_certificate.py` (optional Step 4 only)

**Out of scope** (do NOT touch):
- Any production default value. 15 s, 5 s and 2 s must stay the defaults; a reviewer should be able
  to see `Timer(15, …)` behaviour preserved when the variable is unset.
- The client-side lease wait (`deadline = time.monotonic() + 20`) and the `disconnect` polling loop.
- `tests/test_cli_pty.py`, `tests/test_signin_hygiene.py` — they are already fast or assert
  signal semantics; do not retune them.
- Adding CLI flags for these values. Environment variables only, because the tests spawn the CLI.
- Documenting the variables in `README.md`: they exist for the test suite, and promising them as a
  public knob would freeze internals.

## Git workflow

- Branch: `advisor/006-broker-test-timing` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `test(broker): make shutdown waits tunable so the lifecycle suite stops idling`.
- Do not push or open a PR.

## Steps

### Step 1: Add one parsing helper for test-tunable shutdown timing

Next to `_parse_idle_timeout` in `src/qlix/broker.py`, add:

```python
DEFAULT_SHUTDOWN_DEADLINE = 15.0
DEFAULT_SHUTDOWN_GRACE = 5.0


def _env_seconds(name: str, default: float, *, upper: float) -> float:
    """Read a shutdown duration from the environment; tests set it, users do not.

    Not a public knob: it exists so the lifecycle tests can assert behaviour without
    waiting out production timeouts. `upper` keeps a value below the client's lease wait.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0 or value >= upper:
        raise ValueError(f"{name} must be greater than 0 and less than {upper:g}")
    return value
```

**Verify**: `uv run mypy src/qlix/broker.py` → `Success: no issues found`.

### Step 2: Use it at both sites

In the `__main__` block, replace the hardcoded timer with:

```python
        shutdown_deadline = Timer(
            _env_seconds("QLIX_SHUTDOWN_DEADLINE", DEFAULT_SHUTDOWN_DEADLINE, upper=20.0),
            os._exit,
            args=(1,),
        )
```

In `_hold_ready_session`, replace the grace with:

```python
        if (operation := active_operation) is not None:
            grace = _env_seconds("QLIX_SHUTDOWN_GRACE", DEFAULT_SHUTDOWN_GRACE, upper=20.0)
            _, pending = await asyncio.wait((operation,), timeout=grace)
            if pending:
                operation.cancel()
                await asyncio.wait((operation,), timeout=min(2.0, grace))
```

Keep both comments; add one sentence to the timer comment noting that the value is overridable for
tests and must stay below the client's 20-second lease wait (that is what `upper=20.0` enforces).

**Verify**: `uv run pytest -q tests/test_broker.py` → all pass, and the file takes noticeably less
than the ~85 s baseline. Record both numbers.

### Step 3: Use the new knobs in the two slow tests

In `tests/test_broker.py`:

- `Lifecycle.test_stalled_browser_cleanup_does_not_hold_broker_lease` (line ~788): build the env as
  `make_env(tmp, FAKE_HANG_CLEANUP="1", QLIX_SHUTDOWN_DEADLINE="0.5")`. Its purpose — a stalled
  browser cleanup must not hold the broker lease — is unchanged; the hard exit now happens after
  0.5 s. Keep the `timeout=25` on the `disconnect` call and every existing assertion.
- `Lifecycle.test_disconnect_cancels_overdue_rpc` (line ~769): build the env as
  `make_env(tmp, FAKE_BLOCK_RPC="1", QLIX_SHUTDOWN_GRACE="0.1")`. Every existing assertion stays,
  including that the client sees `cancelled during broker shutdown` and that `cleanups` contains one
  line.

Both tests must keep asserting the same behaviour, at the same granularity. If an assertion fails
because the shorter wait changed ordering, STOP and report rather than deleting the assertion.

**Verify**: `uv run pytest -q tests/test_broker.py -k "stalled_browser_cleanup or disconnect_cancels_overdue_rpc" --durations=5`
→ 2 passed; the two durations are now well under 1 s each (compare with 16.65 s and 6.07 s).

### Step 4 (optional, only if Steps 1-3 left the suite above ~100 s): share the TLS material

`tests/test_certificate.py::tls_export` (line ~43) mints a CA key and two RSA-2048 keys with
`openssl` for every test that uses it; the keygen alone measures ~0.22 s per invocation across ~14
tests. If the suite is still above ~100 s after Step 3, keep the certificates:

1. Add a `session`-scoped fixture `tls_material(tmp_path_factory)` that does today's `openssl` work
   once into `tmp_path_factory.mktemp("tls")` and returns that directory. Keep the existing
   `pytest.skip` when `openssl` is missing and the `pytest.importorskip("websockets.asyncio.server")`
   check where it belongs (the server context is per-test).
2. Rewrite `tls_export` (function scope) to `shutil.copytree(tls_material, tmp_path / "tls")` and
   build the `ssl.SSLContext` and the `QLIX_RUNTIME_DIR` environment there, exactly as today.

Per-test isolation must survive: each test still gets its own copy of the files and its own runtime
directory.

**Verify**: `uv run pytest -q tests/test_certificate.py` → all pass; no test marked skipped.

### Step 5: Confirm the whole gate and record the result

**Verify**: `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` → exit 0.
Note the `pytest -q` line's total time and compare with the 121 s baseline.

## Test plan

No new behavioural tests. The two modified tests keep their assertions and gain an env override.
The evidence is a measured `--durations` comparison before and after, which you must include in your
report: per-test durations for the two targeted tests and the file total.

## Done criteria

ALL must hold:

- [ ] `grep -n "QLIX_SHUTDOWN_DEADLINE\|QLIX_SHUTDOWN_GRACE" src/qlix/broker.py` shows both names,
      and `grep -n "Timer(15" src/qlix/broker.py` returns no match
- [ ] With the variables unset, the defaults are 15 s, 5 s and 2 s (readable in the source)
- [ ] `uv run pytest -q --durations=15 tests/test_broker.py` passes and reports a smaller file total
      than 85 s
- [ ] `uv run pytest -q tests/test_broker.py tests/test_certificate.py` passes
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] Full gate exits 0
- [ ] `git status --porcelain` lists only `src/qlix/broker.py`, `tests/test_broker.py`,
      (optionally) `tests/test_certificate.py`, `plans/README.md`
- [ ] `plans/README.md` status row for 006 updated

## STOP conditions

Stop and report (do not improvise) if:

- Either site does not match the excerpt (code drifted).
- A test only passes because an assertion was removed or relaxed — that is not a valid outcome;
  report instead.
- The shortened waiting exposes a real ordering dependency (for example the broker's socket file is
  still present when the next `connect` runs). That is a finding about the lifecycle, not a test
  tuning issue: report it and revert this plan's test changes.
- `tests/test_signin_hygiene.py` or `tests/test_cli_pty.py` starts failing: they assert signal and
  TTY semantics; report rather than retune them.
- Setting `QLIX_SHUTDOWN_DEADLINE` from an unrelated environment breaks a user-facing behaviour in
  the gate — that means the variable needs a narrower name or a guard; report before renaming.

## Maintenance notes

- These two variables are test-only. If a user ever needs to tune shutdown, that is a separate,
  documented decision with a different name (`QLIX_BROKER_SHUTDOWN_TIMEOUT`) and a README entry.
- The invariant "deadline < client lease wait" is now enforced by `upper=20.0`. If the client's
  lease wait changes, change `upper` in the same commit.
- The remaining wall-clock cost in `tests/test_broker.py` is process spawning (~197 CLI subprocesses
  at ~70 ms each). Reducing that further means batching assertions per spawned broker, which
  weakens per-test isolation — not recommended without a separate design.
