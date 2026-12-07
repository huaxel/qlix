# qlix backlog: Qlik BI as code

The goal is to create or update a native Qlik app from Git-tracked **QVS load scripts and sheet YAML**, using one declarative manifest. Add a read-only way for people and agents to discover the data model and its verified business relationships. Keep deployment identities, permission grants, live snapshots, and recovery artifacts outside the authoring repo.

The pitch has prior art. [Prior art](docs/prior-art.md) records what Git-driven Qlik deployment already does, which claims would be false, and why ownership beats snapshotting.

## Unreleased

- `qlix use APP_UUID --profile work`, or `qlix use APP_UUID` under a saved PEM default, remembers one app beside the saved connection, so bare `qlix sheets` and `qlix fields` read it. An explicit UUID or `--app-name` still wins, and a remembered app never changes the transport: browser SSO keeps its app per context inside the broker, and `--context` is refused for a PEM profile instead of being silently ignored. `qlix setup --show` reports the saved app; `qlix setup --clear` forgets it with the saved default. The private `inventory.json` gains an optional `app` key, and a file without it keeps loading, so an existing setup needs no migration.

## Released in [0.5.2](https://pypi.org/project/qlix/0.5.2/)

- `qlix inventory --app UUID` reports what an app already declares: its sheets, master dimensions and measures with their definitions, and its variable definitions. It reads QIX only, so a ready SSO broker or a direct certificate both work. It is metadata only — `rowData: not_read`, `variableValues: not_evaluated`, `objectProperties: not_read` — lists the `engineMethods` it may call, and sorts by ID so two runs over an unchanged app compare equal. Live direct-PEM run on 2026-12-07 (Cadastre, private WIP and its published copy): 5 sheets, 52 dimensions, 13 measures, 7 variables, master `qMetaDef` titles present on all 65 masters, and a repeat run byte-identical. The broker dispatch was then proven live the same day over `--connection` with an already-signed-in `terminal-browser` tab: three apps matched their PEM reports apart from `scope.transport`. A later pair of reports caught real drift in the published copy (6 sheets, 8 variables), which is the point of the command. Published base sheets were visible to that identity; community sheets were not present, so they stay unverified.
- The `qlix setup` default now covers `model` and the broker-only `use`, `inspect`, `script-hash`, `masters`, `script check` and `script plan --app`. Under a PEM default those broker-only commands refuse and name the profile instead of quietly using the `default` broker; an explicit `--connection` or `--profile` still wins. `model` and `inventory` share one resolver, so the two reads cannot disagree about the transport. Deployment commands are unchanged.
- A missing PEM file is reported by name instead of a bare `[Errno 2]`, which keeps a misconfigured `cert_dir` from looking like an Engine failure.
- `qlix setup --show` reports the effective default and whether it came from setup, `QLIK_CONNECTION`, or the built-in `default`; `qlix setup --clear` removes a saved default and succeeds when none is saved.

## Released in [0.5.1](https://pypi.org/project/qlix/0.5.1/)

- `qlix` with no arguments prints the command overview instead of failing with a usage error, and lists starting points for offline checks, browser SSO and PEM.
- `qlix setup` saves one default transport for the read-only `apps`, `sheets` and `fields` commands. It records only an existing PEM profile name or broker name in a private `inventory.json`; it does not connect, sign in, copy certificates, or grant any deployment capability. An explicit `--connection` still wins and a failing connection never falls back to another identity. Other commands, including `qlix use`, are unchanged.
- The reload runbook now records the live `app apply` evidence for terminal `GetProgress(0)` before save, so `CUTOVER.md` no longer lists that rehearsal as pending.

## Released in [0.5.0](https://pypi.org/project/qlix/0.5.0/)

- Compile-time checks for selected native QIX properties, and a live disposable
  QVS-to-browser run of the packaged acceptance runner. [Scope and evidence](docs/native-frontend-contract.md).
- `app plan --explain` adds operator guidance without changing JSON; live
  `dsl apply --json` adds opt-in success and recovery output. [CLI reference](CLI.md).

## Released in [0.4.0](https://pypi.org/project/qlix/0.4.0/)

- Default `app export` and `app adopt` accept a policy-bound browser-SSO
  connection with the existing `read` grant. The [disposable rehearsal](docs/sso-app-commands.md#live-rehearsal-result)
  verified preflight, private export, adoption and refusal of changed local YAML.
  Export inventory opt-ins remain PEM-only. No manifest-based SSO writes or
  broader community-sheet visibility are claimed.
- Offline `app check` adds direct downstream QVD candidates to `qvdLineage`.
  Candidates are informational and do not determine reload order or readiness.

## Earlier releases and cutover

- **Released in [0.3.7](https://pypi.org/project/qlix/0.3.7/):** cross-target QVD candidates in offline `app check`, with explicit `--qvd-prefix` assumptions. See the [roadmap](ROADMAP.md).
- **Released on [PyPI](https://pypi.org/project/qlix/0.3.6/):** Qlikfile and trusted target policy, offline/live preflight, model metadata, guarded PEM deployment phases, app creation and first reload, read-only export and adoption, and the bundled agent guide. [CLI reference](CLI.md).
- **Released in 0.3.3–0.3.4 for the Atom cutover:** `dsl plan` exits `2` on conflicts, broker `inspect` also writes the private full inventory as `state.json`, `dsl compile` adds `--summary`, `--output` and `--indent` (validated inventory, exclusive private file creation), and the export fixture verifier gained `--sheets-only`.
- **Released in 0.3.5–0.3.6:** static QVS lineage, lineage in offline `app check`, published-app master-template inventory fixes, early inspection-conflict counts, and exact numeric equivalence for browser-round-tripped frontend properties.
- **Verified live on disposable apps:** separate and combined PEM deployment, blank-app initialization, browser-SSO frontend apply and restore, no-op replanning, KPI rendering in the PEM pilot, and non-empty export and adoption. Published-app base sheets were exported separately; community-sheet visibility remains unverified. See [the pilot](examples/BI-AS-CODE.md) and QLX-09/10 below.
- **Atom consumer:** `main` locks qlix 0.5.0. The generic live apply wrapper was already retired in the 0.3.6 cutover. The [synthetic PRI browser rehearsal](docs/ui-driver-cdp.md#live-consumer-rehearsal) passed with 0.5.0; production dashboard acceptance was not part of that run. [Cutover criteria](CUTOVER.md).

## Architectural principles

- **Intent vs. authority split:** The tracked `Qlikfile.toml` declares what a target wants to check or deploy; trusted local or CI config resolves connection type, endpoint, app UUID scope, and allowed capabilities. A checkout cannot grant itself access.
- **Unified `target -> policy -> transport` resolver:** Target-aware commands should share one resolver across SSO and PEM. Authorization is independent of transport: trusted policy grants operations on a specific endpoint and app UUID, the adapter separately reports which operations it implements, and Qlik enforces the authenticated identity’s server permissions. Distinguish `denied by policy` from `unsupported by adapter`. Implementing an operation must not grant it, and an unsupported operation must never switch transports automatically.
- **Paired QVS + YAML preflight:** When `app check` compares the tracked `.qvs` digest against the live app script and finds a script change, missing fields or expression errors on the current model are reported as `not_verified` (pending reload) rather than indistinguishable from hard failures on an unchanged script.
- **Explicit, resumable write phases:** Because `script save -> reload` mutates the data model before `frontend apply` can be validated, combined updates run as journaled phases (`script` -> `reload` -> `recheck & frontend`) with a post-reload checkpoint rather than one opaque apply.
- **Locked CLI exit-code and JSON contract:** Lock one convention before new commands ship (`0` pass/no-op, `2` check failure/conflict/drift, `1` runtime/policy/usage error) so `app check`, `model`, `dsl plan`, and `qlix skill` stay consistent.

## Read-only workflow: delivered scope

| ID | Owner | Deliverable and acceptance |
| --- | --- | --- |
| QLX-01 | qlix | **CLI ergonomics.** Preserve default JSON shapes and UUID syntax, and refuse ambiguous exact-name selection. Check `--help` and examples from an installed wheel. |
| QLX-03 | qlix | **Bind connection policy per app target (build with QLX-02).** Implement the unified `target -> policy -> transport` resolver. The tracked file requests a connection name; trusted local or CI config resolves the connection type, endpoint, app UUID scope, and allowed operations. First support read-only preflight with certificate or SSO. Deny missing/unknown policy, unsupported transport capabilities, and target mismatches before connecting. A checkout cannot grant itself access. This policy restricts `qlix`, not the privileges of the underlying credential. |
| QLX-02 | qlix | **Add `Qlikfile.toml`, unified exit codes, and `qlix app check` (build with QLX-03).** Version the manifest; reference a tracked `.qvs` file and sheet YAML. Offline checks require no local credentials. A target check resolves through QLX-03, validates chart structure and supported live-apply features, and checks fields, variables, bookmarks, and expressions where supported. Report `passed`, `failed`, and `not_verified` separately. Compare the tracked QVS digest to the live script so missing fields/expressions caused by an un-reloaded QVS change are explicitly flagged as `not_verified` (pending reload) rather than hard failures on an unchanged script. Lock the exit-code contract (`0` pass, `2` check failure/drift, `1` runtime/policy error). Do not claim syntax, reload, or render acceptance from offline checks. The command cannot persist changes. |
| QLX-04 | qlix | **Expose the observed app model (parallel Phase 1 track).** Add a metadata-only `qlix model` view that preserves table membership and the associations Qlik reports, instead of flattening to field names. Include app identity, visibility/scope, and explicit unknowns. Keep identifiers stable within the snapshot, avoid sampling rows, and do not infer keys or data types the Engine has not established. |
| QLX-05 | Atom | **Explain verified data relationships (parallel Atom track).** Compose existing Atom registry, semantic views, and join catalog with the observed model from QLX-04. Pilot one explicit `(app UUID, model table) → dataset` mapping. Return grain, verified keys, direction/cardinality, required filters, provenance, and sensitivity where known. Distinguish observed associations from verified joins; no verified path means no recommendation. Do not duplicate the registry or expose row values. |
| QLX-12 | qlix | **Inventory what an app declares.** `qlix inventory --app UUID` reports sheets, master dimensions, master measures, and variable definitions through QIX only, so PEM and SSO both work; `masters` stays QRS/broker-only and still refuses on QRS/Engine disagreement. Metadata only: no row data, no evaluated variable value, no object properties, and the report lists its `engineMethods`. Definitions are verbatim and may be sensitive. Sorted by ID for diffing. Deliberately outside `plan`/`apply`, so an inventory read can never become a silent deployment dependency. |
| QLX-13 | qlix | **Object and extension usage (open, not started).** Answering "which charts and extensions does this app use" needs per-object `GetProperties` over every visualization plus a defensible line between a native visualization type and a third-party extension. `extensionMeta` is written for native and extension visualizations alike, so treating its presence as extension usage would be wrong. Out of `inventory` until that distinction can be stated without guessing; the sheet, master-item, and variable report is what ships. |
| QLX-06 | qlix | **Bundle a version-matched agent guide.** Released as package data, exposed by `qlix skill`, and verified offline from an installed wheel without configuration. Cover connection choice, stable JSON/exit contracts, session reuse, secret handling, and write approval. Do not auto-register it in a harness. |

### QLX-05 pilot: lineage is not join equivalence

Atom’s `tc-recettes/mart-builder.qvs` illustrates the distinction: `ClearedByDoc`
reads `DFKKOP`, filters clearing items, and groups by `AUGBL`. It is one row per
clearing document, not a row-for-row alias of `DFKKOP`. The catalog's reviewed
`DFKKOP.AUGBL → DFKKKO.OPBEL` edge applies to the source dataset; the aggregate
must not inherit all the source dataset's joins or cardinalities. This example
is source-code evidence, not a claim that `ClearedByDoc` exists in any live app.

For the first Atom catalog command, consume a saved `qlix model` JSON artifact
and one explicitly reviewed mapping; no connection or estate reads are needed.
Scope the mapping by deployment and app UUID, and match the exact model table ID.
Record whether the mapping is lineage-only or carries a reviewed grain and key
mapping. Keep Atom edges in source direction and keep traps out of recommendations.
A missing mapping, ambiguous canonical dataset, lineage-only relationship, or
unmapped join key must produce **no app-level join recommendation**. Test both a
synthetic key-preserving mapping and a grouped-source negative case like the one
above. Any recommendation must retain the Atom catalog's caveat and provenance.

## Guarded create and update: scope and evidence

Headless deployment reuses the guarded script and frontend workflows without granting writes by default. The separately approved PEM pilot exercised both the individual commands and the combined manifest workflow on disposable apps. Browser SSO can verify rendering; it is not a PEM deployment prerequisite.

| ID | Owner | Deliverable and acceptance |
| --- | --- | --- |
| QLX-07 | qlix | **Plan and apply an update to an existing app.** Read-only `app plan` now combines script and frontend review, deferring sheet review when the script changes. `app apply` executes one explicitly approved phase at a time and resumes only from verified checkpoints; the combined PEM pilot verified all three phases and a no-op replan. The renamed synthetic sheet was also checked in the browser: at a 768 × 540 CSS viewport the chart body had a visible standalone KPI value of `3`, separate from the chart title. This verifies the existing-app pilot, not newly created apps. Combine the existing script and frontend workflows without bypassing their guards, modeled as explicit, journaled resumable phases (`script` → `reload` → `recheck & frontend`) with a post-reload checkpoint. Bind the reviewed plan to endpoint, app UUID, source digests, and observed state. Separate script save, authorized reload, and sheet apply. After reload, recheck fields and reject changes outside the reviewed plan; request a fresh review when the resulting model invalidates the plan. Preserve unmanaged objects and report drift. Journal each phase, including partial or unknown outcomes; do not retry an uncertain write automatically or imply rollback. A verified rerun issues no save or reload. |
| QLX-08 | qlix | **Paired pilot on a disposable app.** The live PEM workflows verified saved QVS, reload, field inventory, sheet apply, no-op replanning and a rendered KPI of 3. Drift refusal, unmanaged-object preservation and injected recovery failures are covered by fake Engine tests; do not infer live failure-injection or browser-SSO apply coverage. No production app or data dependency. |
| QLX-09 | qlix | **Create and initialize an app explicitly.** `app create` records the UUID from a one-shot blank-app creation. Receipt-bound first reload is implemented with a separate UUID-scoped update grant; a subprocess CLI test over loopback mutual TLS proves create → script → first reload → frontend → no-op replan against a fake Engine. Live acceptance passed on 2026-12-04 in a personal workspace app (`cbc3742f-…`): create → script save → receipt-bound first reload → sheet apply (3 creations) → no-op replan → read-only export; Qlik Sense rendered the KPI as 3. Live finding: a never-reloaded app omits `qHasData`/`qIsOpenedWithoutData` from its layout, so the blank check now requires an empty `GetTablesAndKeys` inventory instead of explicit `false` flags. Require its own capability and approval; record the new UUID before initialization. A create-only grant can initialize only that new UUID, not update an existing app by name. Detect and report an uncertain creation result rather than creating a second app. No deletion or publication in this slice. Depends on QLX-03 and the guarded execution contract in QLX-07. |

The permission model for QLX-07 onward should distinguish read, create/initialize, script save, reload, and frontend update. Enforce it at execution as well as planning. An absent app, typo, authorization failure, or drift is not permission to create or delete anything. Test the same policy decisions for PEM and SSO, including read-only and app-scoped write grants. Test adapter support separately; an allowed but unimplemented operation must fail before attempting a write.

## Acceptance status: published visibility and consumer cutover

| ID | Owner | Deliverable and acceptance |
| --- | --- | --- |
| QLX-10 | qlix | **Export before adoption.** First slice: `qlix app export` captures the visible frontend through a policy-bound PEM target, with opt-in variable definitions and bookmark IDs/titles, excluding saved bookmark selections. Default and opt-in exports passed a live read-only PEM smoke on a disposable app (one sheet, one master item, two fields, no variables or bookmarks reported). Live non-empty check passed on the 2026-12-04 acceptance app (one script-created variable, one bookmark; no selection state exported); live Qlik requires `qType: "variable"` in `GetVariables`, which the first slice omitted. `qlix app adopt` (read-only) now writes an ownership baseline only when every declared object already matches; verified live: matching spec adopted to the same baseline as the deploy, an edited spec was refused, and the adopted baseline turned conflicts into reviewed updates. Still to do: check known published/community sheets using the [acceptance fixture](examples/EXPORT-FIXTURE.md). A read-only PEM probe on the published production app `7ffadba7-72d3-4d69-9e3f-7ec8cb46e554` ("BF - Communes V2") initially refused with "Master inventory omits or misclassifies a referenced measure". The cause was not a stale chart reference: the app's saved master visualization `4381d341-2774-4f8f-a86d-073c06335344` keeps short template placeholders (`d1`, `m1`–`m17`) in its hypercube, which never appear in the app-level master lists. Validating a `masterobject` template against those lists refused an ordinary published app, so the reference check now exempts `masterobject` generics while still refusing a real sheet chart that references a missing or misclassified master. With that fix the export returns all five base sheets of that app. Community sheets remain unverified: they are visible only when shared to the connected identity. A passing fixture does not establish global coverage. Record visibility and omissions, including whether base/published and community visibility can be verified. No data rows. Do not claim a complete backup or lossless YAML conversion. Keep ownership adoption separate: establish the mapping and review it before an existing object can be changed. |
| QLX-11 | Atom | **Done.** Six offline wrappers retired in `6e1c20c07`; the three-target Qlikfile and offline manifest gate were preserved. `e723a1d66` pinned published qlix 0.3.6, migrated the browser runbooks and tests, and removed `apply_frontend.py`. Both PEM and brokered browser-SSO rehearsals verified persistence, private recovery files, a no-op replan, stale-plan refusal before writing, and restoration on the disposable app. Atom’s full pre-push gate passed. |

**Not in scope for the first release:** a catalog service, continuous reconciliation, arbitrary JSON-to-DSL conversion, app deletion, automatic publication, or automatic rollback.
