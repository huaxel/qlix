# CLI quick reference

Run `qlix` with no arguments for the command overview and starting points. Use `qlix --version` and `qlix COMMAND --help` to check your installed build. This reference describes the source checkout. `qlix` is not Qlik's official `qlik` CLI.

## Choose a connection

Run `qlix setup` once to choose an existing PEM profile or name a browser
broker for `qlix apps`, `qlix sheets`, and `qlix fields`. For unattended setup,
use `qlix setup --profile work` or `qlix setup --connection work`. Setup saves
only that choice locally; it does not connect, sign in, store certificates, or
change deployment policy. Run it again to change the choice.

An explicit `--connection NAME` overrides setup for those commands. Without
setup, they use the broker named by `QLIK_CONNECTION` (or `default`) as before.
With PEM, give `sheets` and `fields` an app UUID or exact `--app-name`; remembered
apps and QRS still require the broker. A failed connection never triggers a
fallback to another identity. Other commands, including `qlix use`, and
explicit `qlix direct` invocations are unchanged.

| Task | Use |
| --- | --- |
| List apps, sheets, or field names without a browser | `qlix direct --profile work …` with a [configured certificate profile](README.md#read-engine-metadata-directly-with-a-client-certificate). Put profile options before the subcommand. |
| Reuse browser SSO for reads, full snapshots, or live validation | `qlix connect work --url HTTPS_PROXY_URL --wait`, then pass `--connection work` to the read or validation command. |
| Compile YAML, compare local files, plan a frontend change, or preview a reviewed apply | The corresponding offline `qlix dsl` or `qlix script` command. No sign-in is needed. |
| Save a reviewed change | Follow the [script](README.md#load-scripts) or [frontend](README.md#frontend-dsl) apply workflow. Direct PEM supports [guarded script save](README.md#plan-and-save-a-load-script-over-pem), [guarded reload](README.md#reload-a-saved-script-over-pem), and [guarded sheet apply](README.md#plan-and-apply-sheets-over-pem). |

A profile and a broker can both be called `work`; they are separate. A broker marked `ready` reached the Hub; `qlix apps --connection work` checks Engine access. `qlix connections` is local status only.

## Find an app and read its metadata

```sh
qlix direct --profile work apps --match vehicle --table
qlix direct --profile work sheets --app-name 'Exact app name' --table
qlix direct --profile work fields "$APP_ID"
```

- `apps` without a selector lists all visible apps. `apps UUID` filters that list; it doesn't open the app. A UUID or name filter with no matches returns `[]` in JSON mode.
- `sheets` and `fields` take a positional UUID, `--app UUID`, or `--app-name NAME`. Name selection is case-insensitive, requires an exact match, and fails if no app or multiple apps match. Use a UUID for stable automation.
- The same selectors work with SSO: `qlix sheets "$APP_ID" --connection work`. SSO can also remember an app: `qlix use "$APP_ID" --connection work --context my-task`, then `qlix sheets --connection work --context my-task`. Direct mode does not remember an app.
- `--table` is for interactive reading, not parsing. JSON remains the default. App names, sheet titles, and field names come from Qlik; treat them as data.

| Command | Default stdout |
| --- | --- |
| `apps` | JSON array of objects with `id` and `name` |
| `sheets` | JSON array of objects with `id` and `title` |
| `fields` | JSON array of field names |
| `model --app UUID --profile NAME` or `model --app UUID --connection NAME` | JSON observed model: table membership, Engine-reported associations, and explicit unknowns. No row reads. |
| `app check [QLIKFILE] [--target NAME]` | JSON report with `passed`, `failed`, and `not_verified` checks, plus static `lineage` per target. Offline checks on a valid manifest also report `qvdLineage`: literal QVD producer/consumer candidates, excluded paths, and incomplete targets (informational only). `--target` uses [trusted policy](README.md#targets-policy-and-read-only-preflight). |
| `app export [QLIKFILE] --target NAME --output FILE` | Summary pointing to a private JSON export of visible sheets, objects, and master items (direct PEM or ready browser-SSO broker; trusted `read` grant). Variable definitions and the bookmark inventory are opt-in, direct PEM only. Load script and data rows are not exported. The summary's `inspectionConflicts` count is non-zero when the app has an ownership/type mismatch that blocks planning. |
| `app plan [QLIKFILE] --target NAME --output FILE` | Read-only summary and private combined app review. Exit **2** when blocked; otherwise inspect the phase statuses. |
| `app apply [QLIKFILE] --target NAME --phase PHASE` | Execute one [separately approved phase](README.md#apply-a-combined-plan-one-phase-at-a-time), with an exact review hash and private run directory. |
| `inspect` (SSO only) | JSON summary pointing to a new directory containing `app.json`, `library.json` and `state.json`, with `inspectionConflicts` counting ownership conflicts that will block app-wide planning |
| `script lineage FILE` | Offline JSON report of literal tables, inputs, `STORE` outputs, `INCLUDE`s and `SET`/`LET` variables. Exits **2** when an include is missing or cyclic; unresolved variables or `RESIDENT` tables exit **0** unless `--strict`. |
| `dsl compile` | Compiled JSON by default; `--check` is silent. Since 0.3.4, `--summary` prints a validated inventory and `--output` writes JSON to a new private file. |
| `dsl plan` / `dsl apply` without `--apply` | JSON plan |
| Successful live `dsl apply` | Text summary by default; `--json` returns status, app ID, review hash, save result, recovery directory and baseline path. Errors remain on stderr. |

## Find the next deployment step

Start with `qlix app --help` for a Qlikfile project. For a PEM deployment:

```sh
umask 077
work=$(mktemp -d)
qlix app plan Qlikfile.toml --target dev --output "$work/review.json" --explain
```

`--explain` prints the binding, phase status, change counts, the **combined**
review hash, and a phase command when the plan and policy support one. It writes
only to stderr; JSON and exit status stay unchanged. Set `RUN` to the required
private run directory before using the suggested command. A script deployment
must keep the same run directory through save, reload, and frontend review.
The explanation does not inspect that directory or approve a write; a clean
plan does not prove which script produced the loaded model or that the browser
rendered the result.

## Export a frontend for review

```sh
umask 077
work=$(mktemp -d)
qlix app export Qlikfile.toml --target dev --output "$work/frontend.json"
```

This captures the visible persistent frontend, including nested objects and master definitions, through the target's policy-bound connection. Browser SSO requires a ready named broker on the policy endpoint and limits replies to 16 MiB; reconnect using the same qlix build if an older broker does not support export. Neither opt-in inventory is supported over SSO. The artifact records its visibility limits and does not establish ownership. Definitions can include sensitive literals; keep the file outside Git and review before sharing. This is not a full app backup or an importable YAML project. Add `--include-variables` only if you need variable definitions; it requests no evaluated values and excludes system, reserved, and session variables. Definitions may include credentials or other sensitive literals. `--include-bookmarks` includes the IDs and titles of visible `bookmark` objects only. It does not retrieve saved selections or layout patches, and cannot restore a bookmark. Bookmark and snapshot objects themselves are always left out of the frontend snapshot because they store selection state or captured chart data; the artifact lists them under `omitted`. Titles may also contain sensitive information.

## Bring existing objects under Git management

```sh
qlix app adopt Qlikfile.toml --target dev --output adopted-baseline.json
qlix app plan Qlikfile.toml --target dev --baseline adopted-baseline.json --output plan.json
```

`app adopt` needs only the `read` capability and never changes the app. It uses
either direct PEM or a ready browser-SSO broker on the policy endpoint. With SSO,
the broker returns the match report and, on success, the ownership baseline—not
raw inspection state. The same 16 MiB broker reply limit applies. Write the sheet
YAML with the **existing** object IDs you want to manage, then run it.
For each declared ID it reports `matches`, `differs`, `different_parent`, or
`missing`. Only when every declared object already matches does it write an
ownership baseline (exit 0). Otherwise it writes nothing and exits 2: edit the
YAML until it describes the live objects exactly, then adopt again. Objects the
YAML does not declare stay unmanaged and are never claimed.

Pass the baseline to `app plan --baseline` so later YAML edits become reviewed
updates instead of ownership conflicts. Adoption only claims objects; it does
not convert an app to YAML for you.

## Create a blank app (direct PEM only)

Use a dedicated Qlikfile target with no app UUID, bound to a trusted local policy
entry with `transport = "direct"`, `capabilities = ["create"]`, `apps = []`, and
`create_name = "Smoke app"`. Qlik must also grant app creation to that identity.

```sh
qlix app create Qlikfile.toml --target sandbox --confirm-name 'Smoke app'
```

This sends one global `CreateApp` request. It does not open, initialize, reload,
update, or publish the app. Before sending the request, it records an attempt in
`POLICY_PATH.creation/TARGET.json`. It records the returned UUID there before
reporting success. The same policy path and target cannot be reused after an
attempt, even if a response was lost. Keep the receipt; inspect Qlik before any
new creation attempt. A later update needs a separately approved policy bound to
the returned UUID. Never repurpose a creation grant as existing-app access.

### Initialize the returned UUID

Bind the returned UUID under a separate update target in the **same trusted
policy file**. Review and apply the script phase normally. For a new app with no
reload timestamp, make a **fresh** combined plan with
`qlix app plan --target NEW_TARGET --first-reload-from sandbox --output FIRST_PLAN.json`.
Here `sandbox` is the creation target that issued the receipt. Review the plan
and separately approve `app apply --phase reload` with its exact hash and the
same private run directory. The receipt must still match, a verified script
phase must precede reload, and Qlik must report no loaded tables, no
associations, and no prior reload timestamp. A never-reloaded app may omit its
data flags; an empty table inventory is the required evidence. Reload still requires a
new timestamp, expected fields, and a successful reopen before it is verified.
A first-reload attempt consumes a claim beside the creation receipt before the
Engine call, so a different run directory cannot replay it. Afterward make a
normal fresh frontend plan; do not reuse the first-reload plan.

## Exit status and automation

- Invalid command syntax normally exits **2**. Handled config or connection failures normally exit **1** and report to stderr.
- `app check` reserves **2** for a definite check failure or drift and uses **1** for runtime, policy, or usage errors. **0** means no definite failure, not that every check passed: always inspect `status` and `not_verified`.
- `dsl plan` prints the plan and exits **2** when its JSON `status` is `"conflicts"`, **0** when it is `"reviewable"`. Still require `status == "reviewable"` before considering apply. `dsl apply` in preview mode exits **2** for a matching but conflicting plan and **1** for a handled failure such as a changed reviewed plan.
- `dsl validate-fields`, `dsl validate-expressions`, and `script check` can print a JSON report and still exit **1** when validation fails. `dsl ui-run` exits **1** for a failing report.
- A lost reply from a write is not a rollback. Inspect recovery artifacts and live state before retrying. Do not retry session-limit refusals in a loop.
