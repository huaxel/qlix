# qlix roadmap

## 0.8.0: a terminal-first CLI and verifiable delivery (released)

Every command that prints a result now writes for people on a terminal and keeps
the JSON contract when piped or passed `--json`, with `NO_COLOR` and `TERM=dumb`
honoured. `--help` groups commands by task and `qlix completion SHELL` prints
offline completion, so a command that exists is easy to find. `qlix init` writes a
synthetic starter project, and `--version`/`--help` no longer load the broker
runtime. Broker and Engine work hardened rather than widened: a backend whose
optional extra is missing is refused before a broker starts, direct PEM writers
are leased at the policy boundary, and readback verification and phase
transitions are stricter. This roadmap tracks the current direction only, so no
sections are recorded for 0.6.0 and 0.7.0; their user-facing changes are listed
in [the backlog](BACKLOG.md).

## 0.5.3: Hub setup and remembered PEM apps (released)

`qlix use APP_UUID --profile work`, or `qlix use APP_UUID` under a saved PEM
default, stores the app beside the saved connection, so `qlix sheets` and
`qlix fields` need no selector. Precedence is unchanged: an explicit UUID or
`--app-name` wins, and a remembered app never turns a broker read into a PEM
read. Browser SSO keeps remembering an app per context inside the broker, and
`--context` is refused for a PEM profile instead of being ignored.
`qlix setup --show` reports the saved app; `qlix setup --clear` removes it with
the saved default.

Other changes since 0.5.2 — `qlix setup` from a Hub URL,
`--progress` stage messages, the `app plan --explain` update causes,
`app scaffold --adopt`, and reload diagnostics that now report uncertainty — are
listed in the [0.5.3 release notes](BACKLOG.md#released-in-053).

## 0.5.2: one transport decision everywhere (released)

The saved default reaches `model` and the broker-only reads, and a PEM default now
refuses a broker-only command instead of silently using another broker.

`qlix inventory --app UUID` lists sheets, master dimensions, master measures, and
variable definitions over QIX alone, so it works with a direct certificate and a
ready SSO broker. It closes the read gap left by `masters`, which needs QRS, a
broker, and agreement between QRS and the Engine. Definitions only: no row data,
no evaluated variable value, and no object properties. Extending the report to
object or extension usage would need per-object properties plus a maintained
notion of which visualization types are native, so it stays out until that can be
stated without guessing.

## 0.5.1: first-run CLI ergonomics (released)

Bare `qlix` now prints the overview, and `qlix setup` saves one default connection for the read-only `apps`, `sheets` and `fields` commands. Setup is a local name only: no certificate copying, no grants, no automatic fallback. Extending the saved default to `model`, `inspect`, `masters` and `script-hash`, and a remembered app for PEM `sheets`/`fields`, remained open; 0.5.2 covers the first part.

## 0.5.0: make a Qlik change reviewable and verifiable (released)

Start with [the paired QVS and frontend fixture](examples/native-contract.Qlikfile.toml).
The operator should find the workflow from `app --help`, understand what the
plan will change, and distinguish offline checks, Engine readback, and a
rendered result. The combined plan hash still requires explicit approval.

| Priority | Release evidence |
| --- | --- |
| Discoverable CLI | `app plan --explain` reports binding, phase status and a conditional apply command; legacy JSON and exit codes stay fixed. `dsl apply --json` is opt-in. The explain walkthrough ran read-only on a title change in local YAML. |
| Native frontend contract | Compile-time checks enforce a documented QIX subset for sheets, KPIs and native straight tables; compiler corruption tests fail before deployment. This is not a full renderer schema. |
| QVS and real browser proof | A disposable app passed script save, first reload, frontend readback, five no-ops, and the packaged browser KPI/table suite. A deliberately wrong header failed. QVS parsing, reload and rendering remain separate kinds of evidence. |

[Published 0.5.0](https://pypi.org/project/qlix/0.5.0/) passed the artifact and
Atom offline checks. After Atom adopted it, the packaged runner also passed its
[synthetic PRI suite on a disposable app](docs/ui-driver-cdp.md#live-consumer-rehearsal)
using the optional repository driver. Automatic promotion, scheduling, extra
chart coverage and broader write parity were outside this release.

## 0.4.0 roadmap (historical)

[Published 0.4.0](https://pypi.org/project/qlix/0.4.0/) met the core
[read-only SSO rehearsal](docs/sso-app-commands.md#live-rehearsal-result).

**Release goal:** Adopt an existing Qlik app into Git management without a PEM
certificate. A browser-SSO operator should be able to check a target, export
its visible frontend, and establish an ownership baseline without writing to
Qlik. The manifest declares intent; trusted policy and Qlik still grant access.

## Starting point

[0.3.7 is published](https://pypi.org/project/qlix/0.3.7/). It added offline QVD
candidates and explicit path assumptions. PEM export/adoption and both frontend
write workflows have disposable-app evidence. Browser `app check --target`
has fake-Engine coverage; that is not a live check. The legacy browser
`inspect` and `dsl apply` already exist and stay supported. Atom's frontend
cutover is complete; its reload and browser acceptance work is separate.

## Required, in order

| Milestone | Outcome | Acceptance |
| --- | --- | --- |
| 1. Pin compatibility | Characterize the published manifest, artifact, exit-code and command contracts touched by this work. | Reject regressions in PEM and legacy SSO behavior, existing exit codes, and artifact schemas; additions are explicit and documented. No CLI cleanup for its own sake. |
| 2. Add policy-bound SSO export and adoption | Both use the same target-aware read boundary as preflight. Use the existing `read` grant, a ready named broker, the expected endpoint, and an explicit authorized UUID. Keep opt-in variable/bookmark inventories PEM-only initially. | Fake transport and receiving-broker tests show scope and endpoint checks, no fallback or Engine writes, a sanitized private export, and a baseline only on a full match. PEM behavior remains unchanged. |
| 3. Prove the packaged workflow | On one authorized disposable app, run live browser preflight, export, and adoption with matching and changed specs. | Save private evidence for app/identity scope, visibility and omissions, match/refusal, and no server writes. Community visibility is not implied. Without this evidence, don't call the core ready. |
| 4. Release | Test the candidate wheel and existing Atom offline workflow, then publish only with separate approval. | Full qlix gate, reproducible artifact digests, Atom data-free checks, and docs matching observed evidence. No consumer cutover implied by publication. |

See the [SSO read design](docs/sso-app-commands.md) for boundaries and tests.

## Adopting an app qlix did not create (proposed)

Adopting an existing production app is blocked by object identity, not by chart
types. Both decisions and their open questions are in
[adoption decisions](docs/adoption-decisions.md).

| Milestone | Outcome | Acceptance |
| --- | --- | --- |
| QLX-12 Library references (implemented offline) | A spec entry names an existing master by `library_id` plus a declared mirror of its definition; referencing objects compile with that ID and the master is never written. | Done: compile omits the master and emits the declared ID, a drifted or missing mirror is a plan conflict in `referenceConflicts`, and the baseline lists references separately with tampering refused. Remaining: per-object property reconciliation and a live rehearsal. |
| QLX-14 Scaffold adoption mode (delivered offline) | Extend `app scaffold` with `--adopt`: pin live IDs, reference existing library items with mirrors, inline non-library members, declare unsupported objects unmanaged. | Delivered as `app scaffold --adopt`, sharing the object converter with `app scaffold-sheet --declare`; `app scaffold-sheet` remains the per-sheet route (Koios 42/42 sheets adopt read-only with a no-op plan). `--adopt` has offline evidence only: no live adopt run. [Plan](docs/scaffold-reconciliation.md). |
| QLX-13 Unmanaged declarations (implemented) | A sheet declares objects it does not manage, by ID and type, without expressing their properties. | Done: compile emits nothing, adopt preserves live cells in live order and requires every declaration to exist, a nested child follows its parent, and an undeclared live child still conflicts. Live read-only evidence on sheet `nhFXTP`: adopt `adoptable`, plan `no_changes_observed`. Remaining: write rehearsal, export-generated entries. |

Neither implies arbitrary JSON-to-DSL conversion, and extension objects stay
out of the compiler; the [non-goal](docs/adoption-decisions.md#non-goal-extension-objects-as-opaque-json)
records why.

## Parallel and conditional

- **Offline QVD impact:** direct downstream candidates from unambiguous groups
  are useful in review; retain the source evidence and all exclusions. This
  cannot establish dependencies on unobserved producers, file existence,
  readiness, or reload order. No scheduler or automatic reloads.
- **Atom acceptance:** persistent reload progress and a real trusted browser
  driver are independent, separately authorized runs. No wrapper removal
  until behavior is verified; Atom retains readiness and save-order decisions.
  See the [reload rehearsal](examples/RELOAD-PROGRESS.md) and [cutover](CUTOVER.md).
- **Community export:** optional [known-sheet fixture](examples/EXPORT-FIXTURE.md).
  Keep coverage unverified until there is an authorized app with both sheet
  types visible to the identity.
- **Manifest-based SSO frontend writes:** stretch only. Requires a separate
  decision and a disposable proof of app scope, exact-plan confirmation,
  stale-plan refusal, private recovery, no-op replanning and restoration.
  No new write grants or automatic fallback as part of the read work.

**Out of scope:** Qlik Cloud auth, app deletion/publication, automatic rollback
or retry, catalog service, lossless export-to-DSL, or continuous reconciliation.
