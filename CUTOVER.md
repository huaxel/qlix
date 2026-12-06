# Remove the old Qlik implementations

`qlix` owns generic connection, QIX/QRS and frontend delivery code. Atom owns deployment defaults and business behavior. Dotfiles owns installation, operator defaults and Rex wiring. Do not retain local import shims or vendor the package in either repository.

## Current Atom state

Atom `main` pins published qlix 0.3.5 and has retired the offline compiler, reader
and schema wrappers (`compile_frontend.py`, `diff_frontend.py`,
`inspect_frontend.py`, two schema exporters and `validate_frontend_fields.py`).
The packaged planning, inspection, compile, schema, acceptance and field-audit
commands replaced them, the PRI consumer script and sheet spec are checked
together through an offline Qlikfile, and the data-free gate passes. The
compiler's validated inventory and exclusive file output ship in 0.3.4. Only
the live `apply_frontend.py` wrapper remains. No production Qlik deployment was
performed for this cutover.

## Cutover criteria

The goal is a working replacement for each workflow the consumers still need, not a PyPI release or matching command names. A locally built wheel is sufficient for rehearsal. Before a shared checkout depends on the package, pin an artifact its consumers can install reproducibly; do not put a developer's checkout or home-directory path in the shared lockfile.

| Workflow | Evidence | Before retiring the original |
| --- | --- | --- |
| Dotfiles browser sign-in, reuse, and app/sheet metadata | Live two-terminal Rex smoke passed; idle/disconnect/error handling covered by subprocess tests. | Done for the local cutover; legacy broker and duplicate tests removed. |
| Atom frontend compiler, plan, and bundle provenance | Offline compiler, planner, and Qlik regression suites passed using the wheel in a disposable Atom checkout; the 0.3.4 compiler matched the retired wrapper's JSON and summary byte for byte on the vehicle and PRI specs. | Done: Atom pins a release containing the replacement and the compiler wrapper is retired. Rerun the domain suites after any further dependency bump. |
| Atom inventory, master snapshots, and syntax validation | Live QIX sheet/field commands and a complete private snapshot reused one socket (53 sheets, 261 fields, 140 reported masters). A seeded transient syntax check passed with zero errors and its second socket was not retained. Fake QRS contract tests pass. | The generic reader is retired in favour of packaged `inspect`/`state.json`; keep Atom's domain snapshot and expression validators until their packaged equivalents cover their checks. Verify QRS on an authorized deployment if consumers need it. |
| Atom frontend writes and recovery | Both policy-bound PEM apply and browser-SSO `qlix dsl apply` were exercised on a disposable app. Browser rehearsal with the 0.3.6 change set verified a persisted title update, private recovery files, a no-op replan, stale-plan refusal before writing, and restoration to byte-identical inspection artifacts. | Pin the release containing the browser numeric comparison fix, migrate browser runbooks, and pass the Atom gate before retiring `apply_frontend.py`. |
| Atom script deployment/reload | Local diff, hash-bound plan, guarded script-only save, and a caller-owned persistent reload helper are implemented. The helper monitors but does not save, retry, or cancel persistent work. | On an authorized disposable app, prove script save and that the deployment reports terminal progress through `GetProgress(0)`. Integrate the helper without changing Atom’s readiness checks, recovery policy or save ordering. |
| Atom browser acceptance | The installed CLI can export the suite schema, compile a manifest, and invoke the packaged runner through a trusted driver module. | Smoke-test a real driver on a disposable app; keep any Atom suites and fixtures that assert business behavior. |

Do not remove the remaining Atom implementation merely because a wheel builds or installs.

## Atom

1. Configure the package source and regenerate the Python lock with `uv`. Verify a clean sync without local `PYTHONPATH` additions.
2. Put the virtual-proxy URL in Atom deployment configuration. Calls that depended on Atom's implicit default must pass it explicitly; the package intentionally has no deployment-specific default. Keep vehicle-specific `qlik_frontend.operational` logic in its Atom domain, not in the distributed DSL.
3. Switch callers to `qlix.engine.client`, `qlix.auth.browser`, and `qlix.dsl`. Replace generic CLI invocations with the packaged commands once their flags and output formats are validated. Keep domain validators, script builders, QVS/DSL project assets and application bindings in Atom. Repoint any domain CLI that depends on a helper in an old standalone file before removing that file.
4. Run Atom's data-free gate. On an authorized disposable test environment, verify client authentication, representative inspection, syntax check, and a dry-run plan made from a real snapshot. Verify any workflows that use raw Engine RPC or produce local artifacts, not just imports.
5. Delete superseded implementations and duplicate tests after the callers pass; retain Atom-specific integration and domain regression tests. Search for old imports, CLI names, path setup and docs. Package QRS app discovery emits JSON, whereas the old app listing also wrote CSV; check consumers before treating those surfaces as identical.

## Dotfiles

1. Replace the `home/common.nix` symlink to `bin/qlik` with installation wiring for the pinned package, browser extra and a supported Chromium runtime. If the `qlik` alias is kept, it must only exec `qlix`. Update `skills/qlik/SKILL.md` and the Justfile test target; remove `QLIK_ATOM_ROOT` setup.
2. In your Rex session, verify named connection reuse between terminals, Engine availability, and metadata commands. Brokers have separate profiles; coordinate reuse and shut down the old broker with its own command only when no other terminal needs it. Never copy cookies or remove active browser locks.
3. Remove `bin/qlik` and the duplicated broker lifecycle tests once the installed replacement is working. Keep only a small wiring smoke test if needed.

## Disposable rehearsal (local `0.1.0` wheel)

- `uv run --with` exercised Atom after removing its Engine, browser auth and generic DSL files in an archived copy and remapping 149 Python files. The Qlik-focused data-free suite passed 2,420 tests. One hidden dependency surfaced: the PRI review bundle hashes compiler source files. At cutover, fingerprint the installed `qlix.dsl` resources and distribution version, not absent `python/libs/core/qlik_frontend/*.py` paths.
- An isolated `uv tool install` proved the installed executable works without the Atom checkout and that a thin alias can call it. Tested version, local connection listing and offline compile only; Rex live session reuse was not tested. If official `qlik` is installed alongside this tool, use `qlix` as the entry point rather than shadowing it with an alias.

## Dotfiles live smoke and retirement

The installed `0.1.0` wheel completed interactive browser SSO on WSLg from Rex. A second Rex terminal reused the same named broker to list apps and read sheet metadata. No apps were changed. Dotfiles then removed its broker and duplicate lifecycle tests; its Justfile accepts an approved wheel and verifies the supplied release SHA-256 before handing it to `uv`. The old implementing files' uncommitted changes were backed up privately before removal. At the time of this smoke, the Atom import switch was still only a rehearsal. A later parity run reached the Hub but the Engine socket closed with code 1001 (reported as a likely session limit). The transient syntax check did not run and private snapshot capture was not reached. No automatic retry or persistent app change occurred.

The updated broker subsequently passed the socket reuse and snapshot smoke in Rex: from zero Engine sockets, three metadata commands and a full private snapshot reached one successful open, with the same broker PID. The snapshot was mode `0600`; it was removed after counting metadata. A synthetic transient syntax check with a seeded variable increased the count to two, confirmed success, and left no cached Engine socket. There was no persistent save, reload, or app modification.

No release upload or app deployment is implied by building a wheel.
