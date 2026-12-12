# Plan 001: Add a repository `AGENTS.md` so a fresh agent finds the gate and the invariants without rediscovering them

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- scripts/check-project.sh pyproject.toml .gitignore README.md CLI.md src/qlix/SKILL.md`
> If any listed file changed since this plan was written, compare the "Current
> state" excerpts against the live files before proceeding; on a mismatch, treat
> it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: dx
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

This repository has no `AGENTS.md`, `CLAUDE.md`, or `CONTRIBUTING.md`. Everything an
agent needs to work here safely — that the gate is `scripts/check-project.sh` and it
takes a mandatory empty output directory, that `openssl` must be on `PATH` or the
mutual-TLS suite silently skips, that there are Node test suites in addition to
pytest, that `src/qlix/dsl/released/v0_5_2/` is frozen and hash-pinned — exists only
in shell scripts and tribal knowledge. An agent that guesses (`just ci`, `pytest`,
`npm test`) fails or, worse, passes a reduced check set. One short file removes that
per-session rediscovery and makes every later plan in `plans/` cheaper and safer to
execute.

## Current state

Files that matter:

- `scripts/check-project.sh` — the single gate: `uv sync --locked --extra browser --extra direct`,
  `ruff check`, `ruff format --check`, `mypy src`, `pytest -q`, `node --test tests/*.test.mjs`,
  `uv build`, `twine check --strict`, then `scripts/check-wheel-skill.sh`.
- `pyproject.toml` — tooling config (ruff line length 100, `mypy` with `disallow_untyped_defs`),
  pytest `asyncio_mode = "auto"`, optional extras `browser` (playwright) and `direct` (websockets).
- `src/qlix/dsl/released/v0_5_2/` — frozen copies of the 0.5.2 compiler/spec, hash-pinned by
  `tests/test_dsl_adoption.py` (see the digest assertion near line 1798).
- `src/qlix/SKILL.md` — the agent guide that ships inside the wheel; `scripts/check-wheel-skill.sh`
  compares the installed `qlix skill` output against this file byte for byte.
- `.gitignore` — does not ignore `AGENTS.md` (verified: it lists only caches, `.venv/`, `dist/`, `build/`, `*.egg-info/`, `.pi/`).

Verified facts about the gate (`scripts/check-project.sh`):

- Usage is `scripts/check-project.sh OUTPUT_DIR`, and `OUTPUT_DIR` must already exist and be
  empty, with this wording on misuse:
  ```
  Usage: scripts/check-project.sh OUTPUT_DIR
  OUTPUT_DIR must be an existing, empty directory that receives the one
  built wheel and sdist, for example one made with mktemp -d.
  ```
- It exits 1 with `openssl is required: without it the mutual TLS tests are skipped.` when
  `openssl` is missing — the mTLS tests cover every direct PEM writer, so a pass without
  openssl is not a pass.
- It selects `node_suites=(tests/*.test.mjs)` and exits 1 if the glob is empty.

Repo conventions to record (observed, not invented):

- Commit messages are Conventional Commits with a scope: `feat(cli): …`, `fix(engine): …`,
  `build: …`, `chore: release qlix 0.8.0`, `test(cli): …`.
- User-facing CLI behaviour is documented in three places and they must stay in step:
  `CLI.md`, `README.md`, and `src/qlix/SKILL.md` (the last one is verified against the wheel).
- Exit codes are a contract, documented in `CLI.md` under `## Exit codes`: `0` success,
  `1` runtime/policy/config error (including `app` usage errors), `2` check failed/drifted or
  non-`app` argparse usage error. Constants live in `src/qlix/exit_codes.py`.
- Terminal output is TTY-aware: JSON when stdout is piped or `--json` is passed, human output
  on a terminal (see `src/qlix/terminal.py`, `use_color()` honours `NO_COLOR` and `TERM=dumb`).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Format check | `uv run ruff format --check src tests` | `… already formatted` |
| Lint | `uv run ruff check src tests` | `All checks passed!` |
| Types | `uv run mypy src` | `Success: no issues found in … source files` |
| Full gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0, `Artifacts:` listing one wheel and one sdist |
| Ignore check | `git check-ignore -v AGENTS.md` | exit 1, no output (file is not ignored) |

`uv run …` works from the repository root; the venv is `.venv/`.

## Scope

**In scope** (the only file you create or modify):
- `AGENTS.md` (create)

**Out of scope** (do NOT touch):
- `src/qlix/SKILL.md` — it is packaged in the wheel and byte-compared by
  `scripts/check-wheel-skill.sh`; changing it forces a wheel-skill update in the same commit
  and is not what this plan is for.
- `scripts/check-project.sh`, `pyproject.toml` — the gate is not being changed, only documented.
- Any source file under `src/`, any test under `tests/`.

## Git workflow

- Branch: `advisor/001-agents-md` from `main`. Do not commit to `main` directly.
- Leave the change uncommitted unless the operator explicitly authorized a commit. If they did,
  use one commit: `docs: add AGENTS.md with the gate, conventions, and frozen-tree invariants`.
- Do not push. Do not open a PR.

## Steps

### Step 1: Write `AGENTS.md` at the repository root

Create the file with exactly these sections, in this order, using the content below as the
required substance (wording may be tightened, but every command, path, and rule listed here must
appear):

1. **Title and one-line purpose** — "Instructions for coding agents working in this repository."
2. **`## Verify your work`** — state that the gate is
   `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"`, that the output
   directory must exist and be empty (`mktemp -d` satisfies this), that `openssl` must be on
   `PATH` because the mutual-TLS tests skip without it, and that the gate also runs
   `node --test tests/*.test.mjs`, `uv build`, `twine check --strict`, and the installed-wheel
   smoke check. Add the focused inner-loop commands:
   `uv run pytest -q tests/<file>`, `uv run ruff check src tests`,
   `uv run ruff format --check src tests`, `uv run mypy src`.
3. **`## Do not touch`** — `src/qlix/dsl/released/v0_5_2/` is a frozen, hash-pinned copy of the
   0.5.2 compiler used only to replay released baselines; editing it breaks
   `tests/test_dsl_adoption.py` and changes historical evidence. Also: do not lower the
   dependency floor in `pyproject.toml`, and do not add a new optional dependency without an
   `[project.optional-dependencies]` entry plus a preflight in `src/qlix/broker.py`
   (`require_backend_dependency`) — a missing extra must fail in the foreground, never as a
   broker stuck in `sign-in-failed`.
4. **`## Conventions`** — Conventional Commits with a scope (quote two real examples from
   `git log`); keep `CLI.md`, `README.md`, and `src/qlix/SKILL.md` in step for any CLI change,
   noting the wheel byte-comparison; exit codes `0/1/2` as documented in `CLI.md` and
   `src/qlix/exit_codes.py`; terminal output is TTY-aware (JSON when piped or `--json`, human on
   a TTY, `NO_COLOR`/`TERM=dumb` respected per `src/qlix/terminal.py`); secrets never enter the
   repository (`root.pem`, `client.pem`, `client_key.pem`, policy files, run directories and
   capture artifacts are private and outside Git).
5. **`## Safety`** — the CLI's own model: read-only by default; a prepared plan, policy grant, or
   read access is not approval; saving a script is not a reload; no automatic retry of a
   session-limit refusal. Point readers at `src/qlix/SKILL.md` for the full operator guide rather
   than duplicating it.
6. **`## Where to look`** — a five-item map: `src/qlix/cli.py` (argparse tree, dispatch, TTY
   rendering), `src/qlix/broker.py` (SSO broker lifecycle, lease, shutdown), `src/qlix/dsl/`
   (frontend spec/compiler/planner, frozen released compiler), `src/qlix/policy.py` (trusted
   policy resolution) and `tests/` (one file per module; `tests/test_broker.py` drives a fake
   engine through real subprocesses).

Constraints on the content:

- Every command must be one you have actually run in this repository (the four in Step 2 and the
  gate). Do not invent flags.
- Do not include a summary of the product pitch or a copy of `src/qlix/SKILL.md`; link to it by
  path instead.
- No author/license header, no emoji.

**Verify**: `grep -c 'scripts/check-project.sh' AGENTS.md` → at least `1`;
`grep -c 'v0_5_2' AGENTS.md` → at least `1`;
`grep -c 'openssl' AGENTS.md` → at least `1`.

### Step 2: Confirm each documented command actually behaves as documented

Run each command and confirm the stated result. This is what makes the file trustworthy; if any
differs, STOP rather than editing the doc to describe a broken command.

**Verify**:
- `uv run ruff check src tests` → `All checks passed!`
- `uv run ruff format --check src tests` → ends with `already formatted`
- `uv run mypy src` → `Success: no issues found in 82 source files` (the count may be higher; the
  word `Success` is what matters)
- `git check-ignore -v AGENTS.md` → exit 1 with no output

### Step 3: Confirm the gate still passes with the new file present

**Verify**: `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` → exit 0,
and the last lines name exactly one `qlix-0.8.0-py3-none-any.whl` and one `qlix-0.8.0.tar.gz`.
With `--extra browser --extra direct` installed this takes roughly 2 minutes.

## Test plan

No code changes, so no new tests. The verification is that the gate (which includes the
installed-wheel smoke test and `scripts/check-wheel-skill.sh`) still exits 0 with `AGENTS.md`
present, proving the file is inert to packaging.

## Done criteria

ALL must hold:

- [ ] `AGENTS.md` exists at the repository root and is tracked by `git status` as untracked-or-modified
      (not ignored: `git check-ignore -v AGENTS.md` exits 1)
- [ ] It contains the six required sections in order, and the strings
      `scripts/check-project.sh`, `openssl`, `v0_5_2`, `CLI.md`, `src/qlix/SKILL.md`
- [ ] Every command quoted in it was run successfully in Step 2
- [ ] `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src` exit 0
- [ ] The full gate exits 0
- [ ] `git status --porcelain` lists only `AGENTS.md` and `plans/README.md`
- [ ] `plans/README.md` status row for 001 updated

## STOP conditions

Stop and report (do not improvise) if:

- `scripts/check-project.sh` requires something other than the usage documented in "Current state"
  (for example a second argument, or it accepts a non-empty directory).
- The gate fails for a reason unrelated to this file (report the failure; do not "fix" the gate).
- You cannot run `openssl` — do not document a gate you could not execute and do not report a
  skipped mTLS suite as a pass.
- `git check-ignore` reports `AGENTS.md` is ignored (something in `.git/info/exclude` or a global
  ignore list is at play); report it rather than editing ignore rules.

## Maintenance notes

- Keep this file short. When a rule here becomes enforceable by a test or a script, delete the
  prose and rely on the check — deterministic enforcement beats documentation.
- If a new tool (a formatter, a linter, a second test runner) is added to `scripts/check-project.sh`,
  update `## Verify your work` in the same change; otherwise the file becomes the stale thing
  agents stop trusting.
- A reviewer should check one thing: does every command in the file appear verbatim in
  `scripts/check-project.sh` or work when pasted?
