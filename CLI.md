# CLI quick reference

Use `qlix --version` and `qlix COMMAND --help` to check your installed build. This reference describes the source checkout. `qlix` is not Qlik's official `qlik` CLI.

## Choose a connection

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
| `app check [QLIKFILE] [--target NAME]` | JSON report with `passed`, `failed`, and `not_verified` checks. Offline by default; `--target` uses [trusted policy](README.md#targets-policy-and-read-only-preflight). |
| `app plan [QLIKFILE] --target NAME --output FILE` | Read-only summary and private combined app review. Exit **2** when blocked; otherwise inspect the phase statuses. |
| `app apply [QLIKFILE] --target NAME --phase PHASE` | Execute one [separately approved phase](README.md#apply-a-combined-plan-one-phase-at-a-time), with an exact review hash and private run directory. |
| `inspect` (SSO only) | JSON summary pointing to a new directory containing `app.json` and `library.json` |
| `dsl compile` | Compiled JSON; silent on successful `--check` |
| `dsl plan` / `dsl apply` without `--apply` | JSON plan |
| Successful live `dsl apply` | A text summary with the recovery directory, not JSON |

## Exit status and automation

- Invalid command syntax normally exits **2**. Handled config or connection failures normally exit **1** and report to stderr.
- `app check` reserves **2** for a definite check failure or drift and uses **1** for runtime, policy, or usage errors. **0** means no definite failure, not that every check passed: always inspect `status` and `not_verified`.
- `dsl plan` can exit **0** with `"status": "conflicts"`. Require `status == "reviewable"` in the JSON before considering apply. `dsl apply` in preview mode exits **2** for a matching but conflicting plan and **1** for a handled failure such as a changed reviewed plan.
- `dsl validate-fields`, `dsl validate-expressions`, and `script check` can print a JSON report and still exit **1** when validation fails. `dsl ui-run` exits **1** for a failing report.
- A lost reply from a write is not a rollback. Inspect recovery artifacts and live state before retrying. Do not retry session-limit refusals in a loop.
