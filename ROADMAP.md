# qlix roadmap

## Unreleased: a remembered app for a PEM default

`qlix use APP_UUID --profile work`, or `qlix use APP_UUID` under a saved PEM
default, stores the app beside the saved connection, so `qlix sheets` and
`qlix fields` need no selector. Precedence is unchanged: an explicit UUID or
`--app-name` wins, and a remembered app never turns a broker read into a PEM
read. Browser SSO keeps remembering an app per context inside the broker, and
`--context` is refused for a PEM profile instead of being ignored.
`qlix setup --show` reports the saved app; `qlix setup --clear` removes it with
the saved default.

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
