# Plan 005: Preserve the Engine's own error message on the direct PEM transport

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- src/qlix/engine/certificate.py src/qlix/engine/client.py tests/test_certificate.py tests/test_lookup_evidence.py`
> If any listed file changed since this plan was written, compare the "Current state"
> excerpts against the live code before proceeding; on a mismatch, treat it as a STOP
> condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none (independent of plan 004, same file, different lines)
- **Category**: bug
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

The direct PEM transport throws away the Engine's error message and keeps only the numeric code:

```python
raise QlikEngineError(f"Engine rejected the RPC{diagnostic}.")
```

Callers depend on that text. `is_not_found_error` (`src/qlix/engine/client.py:134-157`) recognises a
missing object only by the Engine's own diagnostic (`Object not found`,
`LOCERR_GENERIC_OBJECT_NOT_FOUND`, …), and `EngineSession._lookup_exists`
(`client.py:753-771`) uses it to answer "does this field/variable/bookmark exist?". Over a PEM
connection that answer is always "unknown" today, so `app check --target` over PEM reports
`not_verified` where it could report present/absent, and an operator gets
`Engine rejected the RPC (code 27).` instead of the reason. The browser transport already preserves
the message (`client.py:349-353`), so the two transports disagree about the same Engine.

## Current state

`src/qlix/engine/certificate.py:224-244` — end of `_CertificateTransport.rpc`:

```python
        error = message.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            diagnostic = f" (code {code})" if type(code) is int else ""
            raise QlikEngineError(f"Engine rejected the RPC{diagnostic}.")
        result = message.get("result")
        if not isinstance(result, dict):
            raise QlikEngineError("The Engine returned an unexpected RPC result.")
        return cast(dict[str, Any], result)
```

The browser shim's equivalent, `src/qlix/engine/client.py:349-354` (JavaScript, inside
`_ENGINE_SHIM_JS`), establishes the message contract this plan must match:

```javascript
                const engineError = new Error(
                  "Qlik Engine RPC error (code " + message.error.code + "): "
                  + (message.error.message || "no engine message")
                  + "\\n" + JSON.stringify(message.error)
                );
```

So the contract is: first line `Qlik Engine RPC error (code <N>): <engine message>`, and the full
error object (which may carry server-supplied parameter names and values) on a later line, which
`_translate_error` moves into the private `detail` attribute.

`is_not_found_error` requires exactly that shape — it strips the prefix with
`re.sub(r"^Qlik Engine RPC error \(code -?[0-9]+\): ", "", message)` and compares the remainder
against `_MISSING_OBJECT_DIAGNOSTICS` (`client.py:121-131`), which includes
`locerr_generic_object_not_found`.

`EngineSession.rpc` (`client.py:529-556`) then wraps any `QlikEngineError` as
`f"{method} failed: {exc}"` and copies `exc.detail`; `is_not_found_error` understands that wrapper
too (it strips a `Get…` prefix before ` failed: `).

`QlikEngineError` has a `detail: str | None = None` attribute (declared near `client.py:97-100`).

Measured at `16fc0a1` against the real `_CertificateTransport` with a stubbed socket replying
`{"code": 27, "message": "LOCERR_GENERIC_OBJECT_NOT_FOUND", "parameters": ["secret-live-field"]}`:

```
transport -> QlikEngineError: Engine rejected the RPC (code 27).
             detail=None
             is_not_found_error=False
session   -> QlikEngineError: GetScript failed: Engine rejected the RPC (code 27).
             is_not_found_error=False
```

Both halves of the contract are lost: the Engine's diagnostic never reaches the message, and the
server-supplied parameter never reaches `detail`.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Direct transport tests | `uv run pytest -q tests/test_certificate.py` | all pass (~17 s) |
| Lookup evidence tests | `uv run pytest -q tests/test_lookup_evidence.py` | all pass |
| App check tests | `uv run pytest -q tests/test_app_check.py` | all pass |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Format | `uv run ruff format --check src tests` | `… already formatted` |
| Types | `uv run mypy src` | `Success: no issues found` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0 |

## Scope

**In scope**:
- `src/qlix/engine/certificate.py`
- `tests/test_certificate.py`

**Out of scope** (do NOT touch):
- `src/qlix/engine/client.py` — `is_not_found_error` and `EngineSession` already implement the
  contract; this plan makes the transport conform to it.
- `src/qlix/engine/chrome_cdp.py` and the JS shim — already correct.
- Classifying session-limit (`code 1001`) *RPC* errors as `QlikSessionLimitError`: the direct path
  detects a session limit from the WebSocket close code 1001 (`_closed_error`,
  `certificate.py:103-110`), and no evidence says the Engine also sends 1001 as an RPC error. Do
  not add that classification here; it would change cooldown behaviour without evidence.
- `_translate_error` in `client.py`.

## Git workflow

- Branch: `advisor/005-direct-rpc-error-message` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `fix(engine): keep the Engine error message on direct PEM RPC failures`.
- Do not push or open a PR.

## Steps

### Step 1: Build the error the same way the browser shim does

Replace the `error is not None` block in `_CertificateTransport.rpc` with:

```python
        error = message.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            text = error.get("message") if isinstance(error, dict) else None
            # Same shape as the browser shim: the printable first line carries the code
            # and the fixed Engine message; server-supplied parameters stay private in
            # `detail` so a name or value never reaches a log or a terminal.
            if not isinstance(text, str) or not text.strip():
                text = "no engine message"
            prefix = (
                f"Qlik Engine RPC error (code {code})"
                if type(code) is int
                else "Qlik Engine RPC error"
            )
            failure = QlikEngineError(f"{prefix}: {text}")
            if isinstance(error, dict):
                failure.detail = json.dumps(error, ensure_ascii=False, sort_keys=True)
            raise failure
```

`json` is already imported in this module. Keep the surrounding `result` handling unchanged.

**Verify**: `uv run mypy src/qlix/engine/certificate.py` → `Success: no issues found`.

### Step 2: Prove the message survives, and that lookup evidence now works

Add one test to `tests/test_certificate.py` using the real TLS server pattern from
`test_direct_transport_does_not_follow_redirect` (line ~247) and
`test_direct_refusal_blocks_another_session_before_connect` (line ~221), which show how to reply to
one request:

```python
async def test_direct_transport_preserves_the_engine_error_message(tls_export):
    serve = pytest.importorskip("websockets.asyncio.server").serve
    directory, tls = tls_export

    async def engine(ws):
        await ws.send(json.dumps({"method": "OnConnected"}))
        request = json.loads(await ws.recv())
        await ws.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {
                        "code": 27,
                        "message": "LOCERR_GENERIC_OBJECT_NOT_FOUND",
                        "parameters": ["secret-live-field"],
                    },
                }
            )
        )

    async with serve(engine, "127.0.0.1", 0, ssl=tls) as server:
        endpoint = f"wss://localhost:{server.sockets[0].getsockname()[1]}"
        async with certificate_session(
            endpoint, directory, user_directory="corp", user_id="job"
        ) as session:
            with pytest.raises(QlikEngineError) as raised:
                await get_script(session, 7)

    message = str(raised.value)
    assert message == (
        "GetScript failed: Qlik Engine RPC error (code 27): LOCERR_GENERIC_OBJECT_NOT_FOUND"
    )
    # Server-supplied parameters never reach the printable message.
    assert "secret-live-field" not in message
    assert "secret-live-field" in (raised.value.detail or "")
    # The diagnostic is now recognisable, which is the point of the change.
    assert is_not_found_error(raised.value, method="GetScript") is True
```

Import `is_not_found_error` from `qlix.engine.client` and `get_script` from `qlix.engine.load_script`
if the test file does not already import them. `certificate_session` options may include `app=`;
check the existing tests (line ~186) and pass only what the session needs — this test issues a bare
RPC on handle 7, so no `app` is required.

Record the pre-fix behaviour: temporarily revert Step 1 and confirm the same test fails on the
first assertion with `GetScript failed: Engine rejected the RPC (code 27).`

**Verify**: `uv run pytest -q tests/test_certificate.py -k "preserves_the_engine_error"` → 1 passed.

### Step 3: Confirm no existing expectation regressed

**Verify**:
- `uv run pytest -q tests/test_lookup_evidence.py` → all pass
- `uv run pytest -q tests/test_app_check.py` → all pass
- `uv run pytest -q tests/test_certificate.py` → all pass

## Test plan

One new test in `tests/test_certificate.py`: an Engine error with a missing-object diagnostic and a
server-supplied parameter must (a) produce the contract message, (b) keep the parameter out of the
message but inside `detail`, and (c) satisfy `is_not_found_error`. Existing coverage of the
recogniser lives in `tests/test_lookup_evidence.py` (see its `Qlik Engine RPC error (code 27)` case
around line 96) — read it first so the new assertion matches the established shape.

## Done criteria

ALL must hold:

- [ ] `grep -c "Engine rejected the RPC" src/qlix/engine/certificate.py` returns `0`
- [ ] `grep -c "Qlik Engine RPC error" src/qlix/engine/certificate.py` is at least `1`
- [ ] `uv run pytest -q tests/test_certificate.py tests/test_lookup_evidence.py tests/test_app_check.py`
      all pass, with the new test present and not skipped
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] Full gate exits 0
- [ ] `git status --porcelain` lists only `src/qlix/engine/certificate.py`, `tests/test_certificate.py`,
      `plans/README.md`
- [ ] `plans/README.md` status row for 005 updated

## STOP conditions

Stop and report (do not improvise) if:

- The `error is not None` block does not match the excerpt (code drifted).
- The Engine's error object uses a different key than `code`/`message` in the fake and in real
  captures you can find in `tests/fixtures/` — report what you found instead of guessing.
- `tests/test_app_check.py` starts reporting *more* `passed` checks over PEM because a lookup now
  resolves: that is a behavioural improvement, but it must be a deliberate, separately reported
  change. Report the diff rather than silently updating expectations.
- `is_not_found_error` still returns `False` after the change: report the exact message string and
  do not edit the recogniser to accept it.

## Maintenance notes

- Three places now build this message shape: the JS shim (`client.py`), the direct transport
  (`certificate.py`), and anything a future transport adds. A dedicated helper
  (`engine_error_from_reply(error)`) in `client.py` would be the natural consolidation; it is out of
  scope here because it would touch the browser path.
- Keep server-supplied parameters out of the printable message. A reviewer should confirm the test
  asserting `secret-live-field not in message` still exists after any future change to error
  formatting.
