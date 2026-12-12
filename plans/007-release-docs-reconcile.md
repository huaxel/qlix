# Plan 007: Reconcile the release documentation with what 0.8.0 actually shipped

> **Executor instructions**: Follow this plan step by step. Run every verification
> command and confirm the expected result before moving to the next step. If
> anything in "STOP conditions" occurs, stop and report — do not improvise. When
> done, update the status row for this plan in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 16fc0a1..HEAD -- BACKLOG.md CAPABILITIES.md ROADMAP.md src/qlix/SKILL.md README.md`
> If any listed file changed since this plan was written, compare the "Current state"
> excerpts against the live text before proceeding; on a mismatch, treat it as a STOP
> condition.

## Status

- **Priority**: P2
- **Effort**: S
- **Risk**: LOW
- **Depends on**: none
- **Category**: docs
- **Planned at**: commit `16fc0a1`, 2026-12-12

## Why this matters

Four documents describe the product's state, and three of them are out of date relative to the
`v0.8.0` tag: the backlog's newest release section is 0.7.0, the capability table still marks two
shipped features `**Unreleased:**`, the roadmap stops at 0.5.3, and the agent guide that ships in
the wheel never mentions `qlix init`, which the README promotes as the 0.7.0+/0.8.0 starting point.
An agent or operator reading these files gets a false picture of what is available and what is
already released — and `BACKLOG.md`'s "Architectural principles" section is the reference the
codebase's own comments point at, so staleness there propagates.

Every claim below was verified against Git history and the files at `16fc0a1`. Do not "improve"
documentation beyond these four items: this plan fixes drift, not style.

## Current state

Verified with `git log --oneline v0.7.0..v0.8.0` (17 commits, listed in Step 1) and
`git cat-file -e v0.7.0:src/qlix/<file>`:

1. **`BACKLOG.md` has no 0.8.0 section.** It opens with the goal paragraphs and prior-art link, then
   `## Released in [0.7.0](https://pypi.org/project/qlix/0.7.0/)` at line 7. The tag `v0.8.0` exists
   and `pyproject.toml` says `version = "0.8.0"`.
2. **`CAPABILITIES.md` marks shipped features unreleased.** Line 14 (one-off app repair guards) says
   "**Unreleased:** `qlix app audit` reports generic orphan and inbound-reference findings…"; line 17
   (manifest deployment and adoption) says "**Unreleased:** offline `app scaffold` turns a saved
   export into starter tracked sheet YAML…". Both `src/qlix/app_audit.py` and
   `src/qlix/app_scaffold.py` exist in `v0.7.0`, so both statements were already false at 0.7.0.
3. **`ROADMAP.md` stops at 0.5.3.** Its first section is
   `## 0.5.3: Hub setup and remembered PEM apps (released)` (line 3); there is no 0.6.0, 0.7.0 or
   0.8.0 section, although `git tag` lists `v0.6.0`, `v0.7.0`, `v0.8.0`.
4. **`src/qlix/SKILL.md` never mentions `qlix init`.** `grep -c "qlix init" src/qlix/SKILL.md` returns
   `0`. `README.md:72` says "`qlix init` requires qlix 0.8.0 or later" and `README.md:80` says
   "With qlix 0.8.0 or later installed, run `qlix init sales-demo`". The guide's
   "## Start with the least access needed" list covers `app check`, `dsl compile`, `app scaffold`,
   `app audit`, `ref`/`script lint`, `mcp`, `setup`, `direct`, `connections` — but not `init`.

`src/qlix/SKILL.md` is packaged in the wheel and byte-compared by `scripts/check-wheel-skill.sh`, so
any edit there must keep the file self-consistent and must not change its `--help` claims. The
file's own guidance is "Use `qlix --version` and the installed command's `--help` for syntax", so
keep additions short and non-prescriptive.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Release commit list | `git log --oneline v0.7.0..v0.8.0` | 17 lines, headed by `chore: release qlix 0.8.0` |
| Tags | `git tag --list 'v0.*'` | includes `v0.6.0`, `v0.7.0`, `v0.8.0` |
| Gate | `out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` | exit 0; the wheel-skill step compares `qlix skill` with `src/qlix/SKILL.md` |
| SKILL byte check only | `uv run pytest -q tests/test_skill.py` | all pass |

## Scope

**In scope**:
- `BACKLOG.md` (add one release section)
- `CAPABILITIES.md` (remove two stale "Unreleased" markers)
- `ROADMAP.md` (add one section for 0.8.0)
- `src/qlix/SKILL.md` (one sentence about `qlix init`)

**Out of scope** (do NOT touch):
- `README.md` — it is already correct about 0.8.0; do not restructure it.
- `CLI.md` — it documents the CLI as of this commit and was updated with the 0.8.0 CLI work.
- `docs/adoption-decisions.md` — its Koios counts use different denominators (124 scaffolded objects
  / 166 matched entities / 201 declared of 605 cells / 1 044 objects including nested) and are
  internally consistent. Do not "fix" numbers you cannot recompute from the private export.
- Any source or test file. This plan changes prose only.
- Version numbers in `pyproject.toml` / `src/qlix/__init__.py`.

## Git workflow

- Branch: `advisor/007-release-docs-reconcile` from `main`.
- Leave uncommitted unless the operator authorized a commit. If so:
  `docs: record 0.8.0 in the backlog and roadmap and drop stale unreleased markers`.
- Do not push, do not tag, do not re-release.

## Steps

### Step 1: Add the 0.8.0 release section to `BACKLOG.md`

Insert immediately above the existing `## Released in [0.7.0](https://pypi.org/project/qlix/0.7.0/)`
heading (line 7), in the same style: a heading with the PyPI link, then a bullet list of
user-facing changes.

Source material — the exact commits in the release:

```
1e88d8f chore: release qlix 0.8.0
3942e3a feat(cli): group --help by task and pin TTY output through a pty
927115c feat(cli): add TTY output, NO_COLOR, fast --version, and opt-in metadata cache
f199de6 feat(cli): add shell completion, tty inventory UX, and lint reference status
9f0a5cb build: require openssl so the gate cannot pass with mTLS tests skipped
975d6d8 fix(engine): harden broker protocol gating, readback checks, and write verification
e69f623 fix(engine): lease direct writers at the policy boundary and harden verification
78369dc fix(dsl): encode calculated remainder labels as qv
9558f35 fix: guard deployment phase transitions and Engine verification
aca3724 fix(dsl): preserve existing Engine IDs during adoption
3fcba60 feat(app): create missing document variables from a pinned payload
bf50aff feat(cli): initialize a local Qlik project
c0ea579 fix(dsl): preserve unowned fields when retiring array settings
fcbc7a8 feat(dsl): expand verified frontend scaffolding and adoption
```

Write **five to seven bullets**, each describing an outcome for a user (not a commit message), and
each verifiable from `CLI.md` or the code. Suggested coverage — confirm each against the file named
before writing it:

- **Terminal-first CLI.** `--json` on `apps`, `sheets`, `fields`, `connections`, `sign-ins`,
  `setup --show`, `cache`, `script lint`, `ref fn`, `qvd schema`, `init`, `app check`, `use`,
  `disconnect`; tables on a TTY; `NO_COLOR` and `TERM=dumb` honoured (verify: `CLI.md` opening
  section and `src/qlix/terminal.py`).
- **Grouped `--help` and shell completion** for Bash, Zsh and Nushell (verify: `CLI.md` `## Shell
  completion`).
- **Fast startup** and an opt-in local metadata cache with `qlix cache status|clean|prune`
  (verify: `CLI.md` cache section).
- **`qlix init`** starter project (verify: `src/qlix/project_init.py`).
- **Broker/Engine hardening**: missing backend extras refused before a broker starts; write leases
  and readback checks strengthened (verify: `src/qlix/broker.py::require_backend_dependency`, and
  `CLI.md`'s backend note).
- **Adoption fidelity**: existing Engine IDs preserved, unowned fields preserved when retiring array
  settings, calculated remainder labels encoded as `qv` (verify: `docs/adoption-decisions.md`
  and `src/qlix/dsl/compiler.py`).
- **Variables**: missing document variables created from a pinned payload
  (verify: `src/qlix/variable_create.py`).

Do not claim anything absent from those sources. If a bullet cannot be verified in the file named,
drop it — a shorter accurate section is the goal.

**Verify**: `git log --oneline -1` unchanged; `grep -n "Released in \[0.8.0\]" BACKLOG.md` → one
match at a line number below `grep -n "Released in \[0.7.0\]" BACKLOG.md`'s line.

### Step 2: Drop the two stale `**Unreleased:**` markers in `CAPABILITIES.md`

Both features shipped by 0.7.0 (verified present in the `v0.7.0` tree). Minimal edit: replace the
word `Unreleased` with nothing and reflow the sentence so the claim reads as current, for example:

- Line 14: `**Partial.** Snapshot/patch helpers and reusable measure/dimension drift guards are in the
  package. `qlix app audit` reports generic orphan and inbound-reference findings from a saved
  export — …`
- Line 17: `**Released.** Policy-bound PEM `app create` and phased `app plan`/`app apply`; read-only
  export and adoption over PEM or browser SSO. Offline `app scaffold` turns a saved export into
  starter tracked sheet YAML for a new app by default; …`

Keep every other qualifier in those cells (the "it is an audit, not a repair" clause, the
best-effort caveat, the links). Do not upgrade `**Partial.**` to `**Released.**` on line 14: the
cell's own text explains the part that remains open, and that is the honest status.

**Verify**: `grep -c "Unreleased" CAPABILITIES.md` → `0`; `grep -c "app audit" CAPABILITIES.md` and
`grep -c "app scaffold" CAPABILITIES.md` are each at least `1`.

### Step 3: Add an 0.8.0 section to `ROADMAP.md`

`ROADMAP.md` is a short per-release summary. Insert a `## 0.8.0: a terminal-first CLI and verifiable
delivery (released)` section above `## 0.5.3` (line 3), three to five sentences, drawn only from the
commit list in Step 1 and `BACKLOG.md`'s new section. State plainly that 0.6.0 and 0.7.0 sections
are absent because the roadmap tracks only the current direction — or, if you prefer a complete
record, add two one-line sections for 0.6.0 and 0.7.0 using `BACKLOG.md`'s existing release sections
as the source. Pick one of those two options and say which you chose in your report; do not invent a
third.

**Verify**: `grep -n "^## 0.8.0" ROADMAP.md` → one match, above `grep -n "^## 0.5.3" ROADMAP.md`'s
line.

### Step 4: Mention `qlix init` in `src/qlix/SKILL.md`

In the `## Start with the least access needed` bullet list, add one clause to the **Offline** bullet
(do not add a new bullet): after the existing `app check` / `dsl compile` / `script lineage`
description, state that `qlix init DIR` writes a synthetic starter project (`Qlikfile.toml`,
`load.qvs`, `sheets.yaml`) offline, refuses to overwrite existing files, and contacts no Engine, so
`qlix app check` has something to check. Keep it to one sentence, in the guide's existing voice
(imperative, no marketing).

Rules for this file:

- Do not change the frontmatter, the heading order, or any other bullet.
- Keep the sentence's claims verifiable from `src/qlix/project_init.py` (starter contents, refusal on
  collision) and from the `init` parser in `src/qlix/cli.py`.
- No trailing whitespace, no emoji, and keep the file's existing ~100-column wrapping.

**Verify**: `grep -c "qlix init" src/qlix/SKILL.md` → at least `1`.

### Step 5: Prove the packaged guide still matches

`scripts/check-wheel-skill.sh` compares `qlix skill` output in a freshly installed wheel with
`src/qlix/SKILL.md` byte for byte, so a stale copy elsewhere would fail the gate; the in-repo test
catches a simpler mismatch.

**Verify**: `uv run pytest -q tests/test_skill.py` → all pass; then the full gate:
`out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"` → exit 0, and the
`Installed wheel:` line reports the smoke checks passed.

## Test plan

No new tests. Step 5 runs the existing skill and wheel checks, which is what enforces that the
bundled guide matches the shipped CLI.

## Done criteria

ALL must hold:

- [ ] `grep -n "Released in \[0.8.0\]" BACKLOG.md` → one match, above the 0.7.0 heading
- [ ] `grep -c "Unreleased" CAPABILITIES.md` → `0`
- [ ] `grep -n "^## 0.8.0" ROADMAP.md` → one match, above the 0.5.3 heading
- [ ] `grep -c "qlix init" src/qlix/SKILL.md` → at least `1`
- [ ] `uv run pytest -q tests/test_skill.py` passes
- [ ] Full gate exits 0 (this also proves the wheel's `SKILL.md` matches)
- [ ] `git status --porcelain` lists only `BACKLOG.md`, `CAPABILITIES.md`, `ROADMAP.md`,
      `src/qlix/SKILL.md`, `plans/README.md`
- [ ] `plans/README.md` status row for 007 updated

## STOP conditions

Stop and report (do not improvise) if:

- A release section already exists for 0.8.0 in `BACKLOG.md` or `ROADMAP.md` (someone landed it
  first) — report and skip that step instead of duplicating.
- A `CAPABILITIES.md` claim you are re-marking cannot be confirmed against the `v0.7.0` tree using
  `git cat-file -e v0.7.0:<path>`.
- `tests/test_skill.py` or the wheel-skill step fails after the `SKILL.md` edit: revert that edit and
  report; do not edit `scripts/check-wheel-skill.sh` or the test to fit the prose.
- You are tempted to renumber or rewrite `docs/adoption-decisions.md`'s Koios counts: don't. Report
  the inconsistency you think you see instead, with the two line numbers.

## Maintenance notes

- Keep release sections additive. `BACKLOG.md` is the durable record and the source for any future
  CHANGELOG; never rewrite a past section.
- `CAPABILITIES.md`'s markers are the load-bearing part of that table. A reviewer should check that
  every `**Unreleased:**` left in it corresponds to something absent from the latest tag —
  `git cat-file -e v0.8.0:<path>` is the quick test.
- `src/qlix/SKILL.md` is shipped code. Any change there must be verified by the gate, not by eye.
