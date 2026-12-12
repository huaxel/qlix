# AGENTS.md

Instructions for coding agents working in this repository.

## Verify your work

The single gate is:

```bash
out=$(mktemp -d -t qlix-check.XXXXXX); bash scripts/check-project.sh "$out"
```

`OUTPUT_DIR` must already exist and be empty — `mktemp -d` satisfies that. The
gate runs `uv sync --locked --extra browser --extra direct`, `ruff check`,
`ruff format --check`, `mypy src`, `pytest`, `node --test tests/*.test.mjs`,
`uv build`, `twine check --strict`, and `scripts/check-wheel-skill.sh` against the
installed wheel.

`openssl` must be on `PATH`. Without it the mutual-TLS tests skip, and those tests
cover every direct PEM writer — a skipped run is not a pass.

Focused inner loop:

```bash
uv run pytest -q tests/<file>
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
```

## Do not touch

- `src/qlix/dsl/released/v0_5_2/` is a frozen, hash-pinned copy of the 0.5.2
  compiler, used only to replay released baselines. Editing it breaks
  `tests/test_dsl_adoption.py` and changes historical evidence.
- Do not lower the dependency floor in `pyproject.toml`.
- Do not add an optional dependency without a `[project.optional-dependencies]`
  entry plus a preflight in `src/qlix/broker.py` (`require_backend_dependency`).
  A missing extra must fail in the foreground, never as a broker stuck in
  `sign-in-failed`.

## Conventions

- Commits use Conventional Commits with a scope, e.g. `feat(cli): preflight
  missing backend extras …`, `chore: release qlix 0.8.0`, `test(cli): verify TTY
  output through a real pseudo-terminal`.
- Any CLI change keeps `CLI.md`, `README.md`, and `src/qlix/SKILL.md` in step.
  `src/qlix/SKILL.md` ships inside the wheel and is byte-compared by
  `scripts/check-wheel-skill.sh`.
- Exit codes are a contract: `0` success, `1` runtime/policy/config error
  (including `app` usage errors), `2` check failed/drifted or non-`app` argparse
  usage error. See `## Exit codes` in `CLI.md` and `src/qlix/exit_codes.py`.
- Broker shutdown timings are test-only env knobs, not operator settings:
  `QLIX_SHUTDOWN_DEADLINE` (default 15 s) and `QLIX_SHUTDOWN_GRACE` (default 5 s),
  both rejected at or above the client's 20 s lease wait. Set them in a test's
  environment to assert shutdown behaviour without waiting out production
  timeouts; leave them unset everywhere else. See `src/qlix/broker.py`.
- Terminal output is TTY-aware: JSON when stdout is piped or `--json` is passed,
  human output on a terminal. Styling honours `NO_COLOR` and `TERM=dumb`
  (`src/qlix/terminal.py`).
- Secrets never enter the repository. `root.pem`, `client.pem`,
  `client_key.pem`, policy files, run directories (`~/.local/state/qlix/run`),
  and capture artifacts are private and outside Git.

## Safety

The CLI is read-only by default. A prepared plan, a policy grant, or read access
is not approval. Saving a script is not a reload. A session-limit refusal is not
retried automatically. For the full operator guide, read `src/qlix/SKILL.md`
instead of duplicating it here.

## Where to look

- `src/qlix/cli.py` — argparse tree, dispatch, TTY rendering.
- `src/qlix/broker.py` — SSO broker lifecycle, lease, shutdown.
- `src/qlix/dsl/` — frontend spec/compiler/planner, and the frozen released
  compiler.
- `src/qlix/policy.py` — trusted policy resolution.
- `tests/` — one file per module; `tests/test_broker.py` drives a fake engine
  through real subprocesses.
