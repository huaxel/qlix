# Plan 004: Raise the direct PEM transport's WebSocket message limit to match the browser transport

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- src/qlix/engine/certificate.py src/qlix/engine/chrome_cdp.py tests/test_certificate.py`
> If any listed file changed since this plan was written, compare the "Current state"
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

`websockets` defaults to a 1 MiB maximum message size and fails the connection with close code
1009 when a larger frame arrives. The Chrome CDP transport raises that limit to 32 MiB
(`src/qlix/engine/chrome_cdp.py:249`); the direct PEM transport passes no `max_size`, so a large
Engine reply — `GetScript` on a big load script, `GetObjects`/`GetLayout` on a wide sheet,
`GetTablesAndKeys` on a wide model — closes the session mid-read instead of returning data. The
failure surfaces as the generic `The direct Engine connection closed.`, which looks like a
credentials or proxy problem. Both transports talk to the same Engine and must accept the same
replies.

## Current state

`src/qlix/engine/certificate.py:116-158` — `_CertificateTransport.open`:

```python
    async def open(self, websocket_url: str) -> None:
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidHandshake
        except ImportError as exc:
            raise QlikEngineError("Install qlix[direct] for certificate connections.") from exc

        class DirectConnect(connect):  # type: ignore[misc]
            # Never forward the client credential or user assertion to a redirect target.
            def process_redirect(self, exc: Exception) -> Exception:
                return exc

        # websockets' host override affects only TCP; the URI still supplies TLS SNI,
        # certificate verification, and the HTTP Host header.
        hostname = urlsplit(websocket_url).hostname
        try:
            async with asyncio.timeout(15):
                self._socket = await DirectConnect(
                    websocket_url,
                    ssl=self._context,
                    host=self._connect_ip or hostname,
                    server_hostname=hostname,
                    additional_headers={"X-Qlik-User": self._identity},
                    proxy=None,
                    close_timeout=3,
                )
                while (await self._receive()).get("method") != "OnConnected":
                    pass
                self._reader = asyncio.create_task(self._read_replies())
```

Note there is no `max_size` argument. The browser transport, for comparison,
`src/qlix/engine/chrome_cdp.py:246-253`:

```python
            self._socket = await LocalConnect(
                self.cdp_url,
                open_timeout=OPEN_TIMEOUT_SECONDS,
                close_timeout=3,
                max_size=32 * 1024 * 1024,
                proxy=None,
            )
```

The consequence of an oversized frame: `_receive()` catches `ConnectionClosed` and returns
`_closed_error(exc)`, which is `QlikEngineError("The direct Engine connection closed.")` unless the
close code is 1001 (session limit). A 1009 close is therefore indistinguishable from a network
drop.

Existing test infrastructure you will reuse: `tests/test_certificate.py` has a `tls_export`
fixture (line ~43) that mints a CA, server and client certificate with `openssl` and returns
`(tmp_path, ssl_server_context)`, plus several tests that run a real TLS websocket server, e.g.
`test_direct_transport_does_not_follow_redirect` (line ~247) and
`test_direct_rpc_timeout_does_not_consume_the_next_reply` (line ~418).

Measured at `16fc0a1` with `websockets 16.1.1` and a 2 MiB frame from the server:

| Client configuration | Result |
|---|---|
| no `max_size` | `ConnectionClosed` with `rcvd = None` |
| `max_size=32 * 1024 * 1024` | both frames received |

`rcvd` is `None` because the client rejects the frame before a close frame is read, so
`_closed_error` returns `QlikEngineError("The direct Engine connection closed.")` — that generic
message, not a 1009 diagnostic, is the pre-fix symptom your test will see.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Direct transport tests | `uv run pytest -q tests/test_certificate.py` | all pass (~17 s) |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Format | `uv run ruff format --check src tests` | `… already formatted` |
| Types | `uv run mypy src` | `Success: no issues found` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0 |

## Scope

**In scope**:
- `src/qlix/engine/certificate.py`
- `tests/test_certificate.py`

**Out of scope** (do NOT touch):
- `src/qlix/engine/chrome_cdp.py` — already correct; do not align the two by lowering the browser
  limit.
- `src/qlix/engine/client.py` — `EngineSession` is transport-agnostic.
- Making the limit configurable by environment variable: not needed to fix the defect, and it adds
  a per-deployment knob with no evidence to tune it.
- The `close_timeout`, `open` timeout, or TLS settings next to the new argument.

## Git workflow

- Branch: `advisor/004-direct-transport-max-size` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `fix(engine): accept Engine replies larger than 1 MiB over a direct PEM connection`.
- Do not push or open a PR.

## Steps

### Step 1: Pass `max_size` on the direct transport

In `_CertificateTransport.open`, add one keyword argument to the `DirectConnect(...)` call,
matching the browser transport's value, and name why:

```python
                self._socket = await DirectConnect(
                    websocket_url,
                    ssl=self._context,
                    host=self._connect_ip or hostname,
                    server_hostname=hostname,
                    additional_headers={"X-Qlik-User": self._identity},
                    proxy=None,
                    close_timeout=3,
                    # Same ceiling as the browser transport: a wide GetScript,
                    # GetLayout or GetTablesAndKeys reply exceeds websockets' 1 MiB default.
                    max_size=32 * 1024 * 1024,
                )
```

**Verify**: `uv run mypy src/qlix/engine/certificate.py` → `Success: no issues found`.

### Step 2: Prove a reply larger than 1 MiB is now received

Add one test to `tests/test_certificate.py`, modelled on
`test_direct_transport_does_not_follow_redirect` (real TLS server via `serve(...)`, `tls_export`
fixture). Shape:

```python
async def test_direct_transport_accepts_a_reply_larger_than_one_mib(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export
    payload = "x" * (2 * 1024 * 1024)  # 2 MiB, twice websockets' default ceiling

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        request = json.loads(await ws.recv())
        await ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": {"qReturn": {"qScript": payload}}}
            )
        )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        async with certificate_session(
            endpoint, directory, user_directory="corp", user_id="job"
        ) as session:
            script = await get_script(session, -1)
    assert len(script) == len(payload)
```

Read `tests/test_certificate.py:186-200` for how `certificate_session` is opened in existing tests
and copy that calling convention (options may include `app=`; `get_script` lives in
`qlix.engine.load_script`). If `get_script` requires an app handle, adapt the assertion to whatever
the simplest call is that returns the `qScript` string — the point is the 2 MiB round-trip, not the
specific method.

Before fixing, confirm the test fails for the intended reason: run it once with the fix reverted
(`git stash` is not needed — temporarily delete the `max_size` line, run, restore) and record the
observed error. It should be `QlikEngineError: The direct Engine connection closed.`, not a TLS or
handshake error.

**Verify**: `uv run pytest -q tests/test_certificate.py -k "larger_than_one_mib"` → 1 passed, and
with the line removed → 1 failed with the closed-connection message.

### Step 3: Confirm nothing else changed

**Verify**: `uv run pytest -q tests/test_certificate.py` → all pass, including the new test.

## Test plan

One new test in `tests/test_certificate.py` proving a 2 MiB Engine reply is received over a real
mutual-TLS connection. Modelled on `test_direct_transport_does_not_follow_redirect`. It skips when
`openssl` or `websockets.asyncio.server` is unavailable — the gate requires `openssl`, so a skip
there is a gate failure, not a pass.

## Done criteria

ALL must hold:

- [ ] `grep -n "max_size=32 \* 1024 \* 1024" src/qlix/engine/certificate.py` → exactly one match
- [ ] `uv run pytest -q tests/test_certificate.py` passes with the new test, not skipped
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] Full gate exits 0
- [ ] `git status --porcelain` lists only `src/qlix/engine/certificate.py`, `tests/test_certificate.py`,
      `plans/README.md`
- [ ] `plans/README.md` status row for 004 updated

## STOP conditions

Stop and report (do not improvise) if:

- The `DirectConnect(...)` call does not match the excerpt (code drifted).
- The new test fails with a TLS/handshake error rather than a closed connection: the fixture or the
  endpoint shape is wrong, and that is a different problem.
- The 2 MiB reply is rejected even *with* `max_size` set — that would mean the limit is enforced
  somewhere else (proxy, Engine, or `_read_replies` buffering); report where.
- You cannot force the pre-fix failure because the test passes without the fix: report it. A test
  that cannot distinguish the bug is not evidence.

## Maintenance notes

- Both transports now hard-code 32 MiB. If Qlik ever ships replies above that, change both in one
  commit and add a test at the new ceiling; a reviewer should search for `max_size` before
  approving any change to one of them.
- The exact 1 MiB default is a `websockets` policy, not a protocol limit; a dependency bump could
  change the symbol but not the failure mode.
