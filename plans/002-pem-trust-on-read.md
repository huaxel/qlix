# Plan 002: Enforce PEM credential trust checks on every direct operation, including reads

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- src/qlix/policy.py tests/test_policy.py README.md`
> If any listed file changed since this plan was written, compare the "Current state"
> excerpts against the live code before proceeding; on a mismatch, treat it as a STOP
> condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

`resolve_target` is the boundary that decides whether a Qlikfile inside a checkout may act on a
real Qlik app. It refuses a policy that lives inside the tracked directory, because "a checkout
cannot grant itself access" (`src/qlix/policy.py:200-210`). For direct (PEM) targets it applies
the same rule to the three credential files — but only for write-ish operations. A **read**
(`qlix app check --target`, the default `operation=READ`) opens a live Engine session with
whatever `cert_dir` the policy names, unchecked: the path may point inside the checkout or the
repository, and the files may be group/world-writable. The identity used for the read is
therefore chosen without the trust rule that guards writes. Making the check unconditional is a
small, uniform change that removes a path-dependent hole in the same boundary.

## Current state

`src/qlix/policy.py` — trusted-policy resolution. The relevant variables:

- `READ`, `SCRIPT_SAVE`, `SCRIPT_SYNTAX`, `RELOAD`, `FRONTEND_APPLY`, `VARIABLE_CREATE` are the
  operation constants; `resolve_target(..., operation: str = READ)` defaults to `READ`.
- `assert_trusted_policy_location(path, manifest_path, *, label="qlix policy")` (line 187) resolves
  the path strictly (so the file must exist), refuses anything inside the manifest directory or
  the enclosing Git worktree, refuses `st_mode & 0o022`, and returns the resolved path.

The block to change, `src/qlix/policy.py:556-566`:

```python
    resolved.require_operation(operation)
    if (
        operation in {SCRIPT_SAVE, SCRIPT_SYNTAX, RELOAD, FRONTEND_APPLY, VARIABLE_CREATE}
        and resolved.direct is not None
    ):
        for name in ("root.pem", "client.pem", "client_key.pem"):
            assert_trusted_policy_location(
                resolved.direct.cert_dir / name, manifest_path, label="PEM credential"
            )
    return resolved
```

Why this is a real hole: `open_read_only` (`src/qlix/policy.py:702`) yields
`open_direct_session(target, READ)` for a `direct` transport, which reaches `direct_sessions`
(`src/qlix/policy.py:719`) and reads `root.pem`, `client.pem`, `client_key.pem` out of
`direct.cert_dir`. Nothing between load and connect re-validates that directory for `READ`.

Repo convention for this check: `_create_target` (`src/qlix/policy.py`, just above
`resolve_target`) already applies the identical three-file loop for creation; match that shape.

Measured at `16fc0a1` on a scratch policy/manifest pair — an inline `direct` target whose
`cert_dir` sits inside the checkout, with `capabilities = ["read", "frontend_apply"]`:

| Operation | Result |
|---|---|
| `read` | **resolved**, `cert_dir` = `<repo>/certs` accepted |
| `frontend_apply` | `PolicyError: The PEM credential must live outside the tracked target directory; a checkout cannot grant itself access.` |

So the read path is the only one that accepts in-checkout credentials, and the refusal message the new
tests should match already exists verbatim.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Focused tests | `uv run pytest -q tests/test_policy.py` | all pass |
| Neighbour tests | `uv run pytest -q tests/test_app_check.py tests/test_dsl_adoption.py` | all pass |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Format | `uv run ruff format --check src tests` | `… already formatted` |
| Types | `uv run mypy src` | `Success: no issues found` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0 |

## Scope

**In scope**:
- `src/qlix/policy.py`
- `tests/test_policy.py`
- `README.md` (one sentence, see Step 4)

**Out of scope** (do NOT touch):
- `src/qlix/broker.py` — the SSO path already validates its own endpoint binding; this plan is
  about PEM credentials only.
- `src/qlix/engine/certificate.py` — the transport is not the boundary being fixed.
- `assert_trusted_policy_location` itself: do not relax it (no "existence optional for reads"
  variant). The point is one rule for every operation.
- The `direct` CLI (`qlix direct --profile …`): it does not resolve policy targets, so nothing
  changes there. Do not add policy resolution to it.

## Git workflow

- Branch: `advisor/002-pem-trust-on-read` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `fix(policy): require trusted PEM credentials for reads, not only writes`.
- Do not push or open a PR.

## Steps

### Step 1: Make the credential check unconditional for direct targets

Replace the conditional block at `src/qlix/policy.py:558-566` with an unconditional check for
direct targets. Target shape:

```python
    resolved.require_operation(operation)
    if resolved.direct is not None:
        # The credential decides which identity a read acts as, so the same rule
        # applies to every operation: a checkout cannot name its own PEM files.
        for name in ("root.pem", "client.pem", "client_key.pem"):
            assert_trusted_policy_location(
                resolved.direct.cert_dir / name, manifest_path, label="PEM credential"
            )
    return resolved
```

Note the consequence you must keep: `assert_trusted_policy_location` resolves strictly, so a
direct target whose PEM files do not exist now fails at resolution with
`No PEM credential file at <path>.` instead of failing later at connect time. That is intended —
same as writes today.

**Verify**: `uv run pytest -q tests/test_policy.py` → report the pass/fail counts. Expect failures
in tests that resolve a direct target without creating PEM files; handle them in Step 2, not by
weakening the check.

### Step 2: Repair tests whose subject is *not* the trust rule

For each failing test in `tests/test_policy.py`, apply this decision rule:

- **If the test is about resolution/grants/transports** (for example
  `test_direct_profile_policy_resolves` around line 269 and `test_inline_direct_policy_resolves`
  around line 311, which resolve a `direct` target with `capabilities = ["read"]` and no
  credential files on disk), keep its subject and make it valid: create the certificate directory
  and touch the three files, exactly as
  `test_transport_support_and_grants_are_independent` (line 357) already does:
  ```python
      cert_dir = trusted.parent / "certs"
      cert_dir.mkdir()
      for name in ("root.pem", "client.pem", "client_key.pem"):
          (cert_dir / name).touch()
      body = body.replace("/srv/qlix/certs", str(cert_dir))
  ```
  Use `tmp_path`-based directories, never a literal path outside the test tree. Keep each test's
  existing assertions.
- **If a test asserts that a direct READ succeeds even though no trusted credential exists**
  (i.e. it encodes the old behaviour), invert it: assert `PolicyError` with a message containing
  `PEM credential`.

Do not delete a test. Do not add `pytest.skip`. If a failing test does not fit either branch,
STOP and report it with its name and the assertion.

**Verify**: `uv run pytest -q tests/test_policy.py` → all pass.

### Step 3: Add the regression tests for the hole itself

Append to `tests/test_policy.py`, modelled on `test_policy_inside_the_same_git_worktree_is_refused`
(line 189) and `test_policy_group_writable_is_refused` (line 203). Use the existing helpers
(`trusted`, `project` fixtures, `write_policy`, `INLINE_DIRECT`) — read them first; `INLINE_DIRECT`
carries `cert_dir = "/srv/qlix/certs"` and `capabilities = ["read"]`.

Three tests, each asserting `PolicyError` whose message contains `PEM credential`:

1. **Read with the credential directory inside the checkout**: point `cert_dir` at
   `project / "certs"` (create the three files there), resolve with the default operation
   (`READ`), and assert the refusal names `PEM credential`.
2. **Read with the credential directory inside the same Git worktree but outside the manifest
   directory**: the existing `test_policy_inside_the_same_git_worktree_is_refused` shows the
   fixture pattern for a second directory under a shared `.git`.
3. **Read with a group-writable credential file**: create the dir and files under `tmp_path`,
   `chmod 0o666` one of them, resolve with `READ`, assert the refusal.

Also add one positive test proving the rule is *not* over-broad: a `direct` target whose three
files exist outside the checkout with `0o600` resolves successfully for `READ`
(`assert resolved.direct is not None`).

**Verify**: `uv run pytest -q tests/test_policy.py -k "read or credential"` → all pass, and the
count includes your four new tests.

### Step 4: Document the rule in one place

`README.md:505` currently reads:

```
- Direct targets name a `[direct.NAME]` profile or carry inline `engine_url`/`cert_dir`/`user_directory`/`user_id`/`connect_ip` settings.
```

Append one sentence to that bullet, matching its voice:

> Every direct operation — reads included — requires `root.pem`, `client.pem` and
> `client_key.pem` to exist outside the tracked directory and the checkout, and to be
> readable only by their owner; a checkout cannot name its own credentials.

**Verify**: `grep -n "Every direct operation" README.md` → exactly one match.

## Test plan

New tests live in `tests/test_policy.py` (Step 3): three refusals for the read path (in-checkout,
same-worktree, group-writable) and one acceptance for a correctly placed credential set. Model the
structure on `test_policy_inside_the_same_git_worktree_is_refused` and
`test_transport_support_and_grants_are_independent`.

Verification: `uv run pytest -q tests/test_policy.py` → all pass, including the four new tests.

## Done criteria

ALL must hold:

- [ ] `grep -n "if resolved.direct is not None:" src/qlix/policy.py` shows the unconditional check
      and `grep -c "SCRIPT_SAVE, SCRIPT_SYNTAX, RELOAD" src/qlix/policy.py` returns `0` for the
      credential gate
- [ ] `uv run pytest -q tests/test_policy.py` passes with at least four new tests
- [ ] `uv run pytest -q tests/test_app_check.py tests/test_dsl_adoption.py` passes
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] Full gate exits 0
- [ ] `git status --porcelain` lists only `src/qlix/policy.py`, `tests/test_policy.py`, `README.md`,
      `plans/README.md`
- [ ] `plans/README.md` status row for 002 updated

## STOP conditions

Stop and report (do not improvise) if:

- The block at `src/qlix/policy.py:556-566` does not match the excerpt (code drifted).
- A test outside `tests/test_policy.py` fails because it resolves a direct read without
  credentials: report the test names. Do not create files inside the repository tree to satisfy
  it, and do not weaken the check.
- You are tempted to make existence optional for reads: stop. That changes the security property
  and belongs to a different, owner-approved decision.
- Any failure suggests `README.md`'s neighbouring bullets describe a different trust model than
  this plan: report the conflict instead of editing more documentation.

## Maintenance notes

- Any new direct operation constant added to `policy.py` automatically inherits this check; do not
  re-introduce an operation allowlist here.
- If credential-free reads ever become a requirement (for example a "dry resolve" used by a
  planning command), introduce an explicit, named function such as `resolve_direct_metadata()` in
  the same module instead of a conditional in this loop — a reviewer should see one gate, not two.
- A reviewer should scrutinise: that the tests use `tmp_path` rather than real paths, and that no
  test now passes because a skip was added.
