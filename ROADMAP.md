# qlix 0.4.0 roadmap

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
