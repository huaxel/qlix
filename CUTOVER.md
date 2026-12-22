# Remove the old Qlik implementations

`qlix` owns generic connection, QIX/QRS and frontend delivery code. Atom owns deployment defaults and business behavior. Dotfiles owns installation, operator defaults and Rex wiring. Do not retain local import shims or vendor the package in either repository.

## Who owns what

`qlix` owns generic connection, Engine/QRS client, and frontend delivery code. Atom keeps deployment URLs and app bindings, QVS/DSL assets, and domain validation. Dotfiles keeps installation and shell/Rex wiring plus personal defaults, not a second broker. Dotfiles retired its implementation after a live two-terminal SSO and metadata smoke test; installation consumes a verified wheel. Atom installs a pinned qlix release and has retired its offline compiler, diff, inspection, schema and generic live-apply wrappers; its module-specific reload callers remain separate. Do not replace either with an absolute checkout path. See [the capability crosswalk](CAPABILITIES.md) for what has moved and how it compares with Qlik's tools, and the checklist below for switching consumers.

## Current Atom state

Atom retired its offline compiler, diff, inspection, and schema wrappers, and
retired the live `apply_frontend.py` wrapper in `e723a1d66`. Its three-target
Qlikfile still runs through the offline manifest gate.

**Atom moved to qlix 0.9.3 on 2026-12-22.** The comparison below is the evidence
that held the pin before then. At Atom `9fccc4924`,
`python/uv.lock` pinned qlix 0.5.2. The same 460 offline planner, compiler,
straight-table, and field tests passed on 0.5.2; 16 failed on an unmodified
0.7.0 build and on the manifest-lint candidate. All 45 tracked frontend specs
outside `qlik/specs/acceptance/` compiled on both versions, but 35 emitted
different native JSON, including sort, format, and totals properties. Passing
`app check` alone is not upgrade evidence. Review those differences against
Qlik on a disposable app before any later pin change or new expectations.

Only two tracked specs use top-N with a remainder row. The existing bilingual
label expression in one overview spec emitted unchanged in
the initial compiler comparison. In a
scratch copy of one scenario spec, adding `others_label: Autres`
restored the old emitted label without changing the rank limit or column order.
This was a compiler comparison; Atom was not modified.

A live rehearsal with the patched qlix build confirmed that Qlik can omit the
counted dimension's `qSuppressOther: false` on readback. The patch accepted the
omission, verified the save after reopening, and a fresh plan found all six
frontend entities unchanged. With four inline rows and a three-slot limit, both
tables rendered the amounts 8, 5, and 3. The explicit labels rendered as
`Grand total` (16) and `Remainder` (3); both labels were blank in the default
table. The KPI rendered 16. The three-row fixture did not produce a remainder.
This verifies the synthetic case, not Atom's other compiler differences.

The bilingual sheet rehearsal stopped before saving: the Engine dropped
`qOtherLabel.qExpr`, and qlix rejected the mismatch. On the same four synthetic
rows, a temporary session object retained `qOtherLabel.qv` and evaluated the
exact Atom expression to `Autres` with amount 3. A temporary Dutch control
returned `Overige` with amount 3; without the leading `=`, Qlik displayed the
formula text instead. The compiler now emits the measured `qv` form with a
leading `=`. The temporary objects were removed.

The patched wheel saved a clean disposable sheet using Atom's legacy `table`
renderer. With four rows and the display limit reduced from four slots to
three, a fresh plan found all six entities unchanged. The saved table's Engine
rows were `2 / 8`, `3 / 5`, and `Autres / 3`. The browser at 1280 × 800 showed
the same amounts but an empty label on the remainder row. The browser test
stopped at the initial French assertion, before clicking either language
button. A successful Engine readback is not proof of legacy table rendering.
Qlik's table API documents a separate `qDef.othersLabel` client property.
In transient copies of the saved object, adding that property as a string
expression populated `qDimensionInfo.othersLabel` with `Autres`; the Dutch
control populated it with `Overige`. The hypercube rows were unchanged in
both cases. The compiler now supplies this property for dynamic labels on
legacy `table` objects only. The updated wheel passed the local gate. **Verified on a disposable app on 2026-12-22:** qlix 0.9.3 compiled a top-2 legacy table with dynamic `others_label_expression` and `table_totals_label`; at 1280 × 800 the browser rendered `A 8`, `B 5`, `Autres 5` and `Grand total 18`. Atom's lock moved to qlix 0.9.3 the same day after its 460 offline tests and the other frontend expectations were updated (`NEXT-qlix-093-upgrade`).

Recompiling the same 45 specs from Atom `9fccc4924` against the newer rehearsal
build (qlix `bf50aff` plus local fixes) found 38 differing specs, versus 35 with
0.7.0. The comparison matched objects by ID: 84 lost an emitted table total
label, but only 24 in nine specs had totals enabled in the baseline. In 17 specs,
186 chart measure entries gained a `qNumFormat` and `isCustomFormatted: false`;
this was a property addition, not a measured display change. Start with currency
and timestamp rendering: one domain alone accounts for 94 of those entries.
The format rehearsal added a separate sheet to the same disposable app. Qlik
rendered `16 000,25 €` for both currency KPIs and `09/12/2026 16:00` for both
timestamp KPIs, whether the measure was inline or referenced from the library.
The save reopened successfully; a fresh plan found all 13 entities unchanged,
with the same script hash and reload timestamp. This proves these two formats
on the patched build, not parity with 0.5.2 across Atom's apps.

The pivot sort-array difference is already backed by [one native pivot
comparison](docs/adoption-decisions.md#measured-parity-one-live-pivot), not by an
Atom-wide render comparison.

The gated rehearsal wheel passed **439 of the same 460 Atom tests**. All 16
0.7.0 failures remained, and five more failed: stacked-bar baseline creation,
chart show-condition defaults, line-area error wording, bar validation order,
and set-variable button defaults. These failures are not all render defects.
The stacked-bar failure warranted a separate replay: with a baseline actually
made by 0.5.2, the candidate planned a no-op for the unchanged spec. A title
edit, however, also planned changes to the dimension and measure arrays that
0.5.2 did not plan (both planned the legacy mode change). The planner exposed
these changes in review; nothing was applied. For a routine edit, keep the
pinned compiler and review that plan separately. In an offline simulation the
0.5.2 title edit changed just the title, title visibility, and the known mode
transition on the one chart. A refreshed 0.5.2 baseline then planned five
no-ops on the newer wheel. That no-op verifies the refreshed baseline; it does
not migrate ownership or prevent the next edit on the newer wheel from mixing
in compiler changes. Compiler migration remains a separate decision.

## Cutover criteria

The goal is a working replacement for each workflow the consumers still need, not a PyPI release or matching command names. A locally built wheel is sufficient for rehearsal. Before a shared checkout depends on the package, pin an artifact its consumers can install reproducibly; do not put a developer's checkout or home-directory path in the shared lockfile.

| Workflow | Evidence | Before retiring the original |
| --- | --- | --- |
| Dotfiles browser sign-in, reuse, and app/sheet metadata | Live two-terminal Rex smoke passed; idle/disconnect/error handling covered by subprocess tests. | Done for the local cutover; legacy broker and duplicate tests removed. |
| Atom frontend compiler, plan, and bundle provenance | Offline compiler, planner, and Qlik regression suites passed using the wheel in a disposable Atom checkout; the 0.3.4 compiler matched the retired wrapper's JSON and summary byte for byte on two domain specs. | Done: Atom pins a release containing the replacement and the compiler wrapper is retired. Rerun the domain suites after any further dependency bump. |
| Atom inventory, master snapshots, and syntax validation | Live QIX sheet/field commands and a complete private snapshot reused one socket (53 sheets, 261 fields, 140 reported masters). A seeded transient syntax check passed with zero errors and its second socket was not retained. Fake QRS contract tests pass. | The generic reader is retired in favour of packaged `inspect`/`state.json`; keep Atom's domain snapshot and expression validators until their packaged equivalents cover their checks. Verify QRS on an authorized deployment if consumers need it. |
| Atom frontend writes and recovery | Both policy-bound PEM apply and browser-SSO `qlix dsl apply` were exercised on a disposable app. Browser rehearsal with the 0.3.6 change set verified a persisted title update, private recovery files, a no-op replan, stale-plan refusal before writing, and restoration to byte-identical inspection artifacts. | Done: the 0.3.6 cutover migrated the browser runbooks to the scoped broker and retired the wrapper after the full pre-push gate passed. |
| Atom script deployment/reload | The 0.5.0 manifest workflow verified script save and persistent reload on a disposable app, with [terminal `GetProgress(0)` required before save](examples/RELOAD-PROGRESS.md#live-evidence-through-app-apply). | Atom’s module-specific reload callers remain separate. Verify readiness checks, recovery policy and save ordering before migrating any caller. |
| Atom browser acceptance | The packaged runner passed Atom’s [tracked synthetic review suite](docs/ui-driver-cdp.md#live-consumer-rehearsal) on an authorized disposable app with the optional Chromium driver example. | Disposable smoke complete. Keep browser setup environment-specific and keep Atom’s domain suites and fixtures in Atom. Production dashboard acceptance is separate. |

Do not remove the remaining Atom implementation merely because a wheel builds or installs.

## Atom

1. Configure the package source and regenerate the Python lock with `uv`. Verify a clean sync without local `PYTHONPATH` additions.
2. Put the virtual-proxy URL in Atom deployment configuration. Calls that depended on Atom's implicit default must pass it explicitly; the package intentionally has no deployment-specific default. Keep domain-specific `qlik_frontend.operational` logic in its Atom domain, not in the distributed DSL.
3. Switch callers to `qlix.engine.client`, `qlix.auth.browser`, and `qlix.dsl`. Replace generic CLI invocations with the packaged commands once their flags and output formats are validated. Keep domain validators, script builders, QVS/DSL project assets and application bindings in Atom. Repoint any domain CLI that depends on a helper in an old standalone file before removing that file.
4. Run Atom's data-free gate. On an authorized disposable test environment, verify client authentication, representative inspection, syntax check, and a dry-run plan made from a real snapshot. Verify any workflows that use raw Engine RPC or produce local artifacts, not just imports.
5. Delete superseded implementations and duplicate tests after the callers pass; retain Atom-specific integration and domain regression tests. Search for old imports, CLI names, path setup and docs. Package QRS app discovery emits JSON, whereas the old app listing also wrote CSV; check consumers before treating those surfaces as identical.

## Dotfiles

1. Replace the `home/common.nix` symlink to `bin/qlik` with installation wiring for the pinned package, browser extra and a supported Chromium runtime. If the `qlik` alias is kept, it must only exec `qlix`. Update `skills/qlik/SKILL.md` and the Justfile test target; remove `QLIK_ATOM_ROOT` setup.
2. In your Rex session, verify named connection reuse between terminals, Engine availability, and metadata commands. Brokers have separate profiles; coordinate reuse and shut down the old broker with its own command only when no other terminal needs it. Never copy cookies or remove active browser locks.
3. Remove `bin/qlik` and the duplicated broker lifecycle tests once the installed replacement is working. Keep only a small wiring smoke test if needed.

## Disposable rehearsal (local `0.1.0` wheel)

- `uv run --with` exercised Atom after removing its Engine, browser auth and generic DSL files in an archived copy and remapping 149 Python files. The Qlik-focused data-free suite passed 2,420 tests. One hidden dependency surfaced: one review bundle hashes compiler source files. At cutover, fingerprint the installed `qlix.dsl` resources and distribution version, not absent `python/libs/core/qlik_frontend/*.py` paths.
- An isolated `uv tool install` proved the installed executable works without the Atom checkout and that a thin alias can call it. Tested version, local connection listing and offline compile only; Rex live session reuse was not tested. If official `qlik` is installed alongside this tool, use `qlix` as the entry point rather than shadowing it with an alias.

## Dotfiles live smoke and retirement

The installed `0.1.0` wheel completed interactive browser SSO on WSLg from Rex. A second Rex terminal reused the same named broker to list apps and read sheet metadata. No apps were changed. Dotfiles then removed its broker and duplicate lifecycle tests; its Justfile accepts an approved wheel and verifies the supplied release SHA-256 before handing it to `uv`. The old implementing files' uncommitted changes were backed up privately before removal. At the time of this smoke, the Atom import switch was still only a rehearsal. A later parity run reached the Hub but the Engine socket closed with code 1001 (reported as a likely session limit). The transient syntax check did not run and private snapshot capture was not reached. No automatic retry or persistent app change occurred.

The updated broker subsequently passed the socket reuse and snapshot smoke in Rex: from zero Engine sockets, three metadata commands and a full private snapshot reached one successful open, with the same broker PID. The snapshot was mode `0600`; it was removed after counting metadata. A synthetic transient syntax check with a seeded variable increased the count to two, confirmed success, and left no cached Engine socket. There was no persistent save, reload, or app modification.

No release upload or app deployment is implied by building a wheel.
