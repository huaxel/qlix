# Qlik BI as code: one-app pilot

Track **both** the data model and the frontend. Neither the live app nor a raw inspection snapshot is the source of truth for the parts this project manages.

| Tracked file | Responsibility |
| --- | --- |
| [`synthetic-smoke.qvs`](synthetic-smoke.qvs) | Qlik load script. Creates three inline rows with `SmokeStep` and `SmokeValue`. No external sources or stored outputs. |
| [`bi-as-code.yaml`](bi-as-code.yaml) | A native Qlik sheet and master measure. Its KPI evaluates `Sum(SmokeValue)` and should render **3** after the script has run. |
| This Markdown page | Expected result and deployment procedure. Qlik does not render this Markdown. |

## Check the tracked sources offline

From the repository root with `qlix` installed:

```sh
qlix dsl compile examples/bi-as-code.yaml --summary
```

Expect one sheet (`pilot`), one master measure, and one KPI (`total`). The
`expected: 3` text comes from the KPI title; the compiler does not calculate
it, check QVS syntax, or reload data.

From the same directory, run the fake-Engine test with the checkout's locked dependencies:

```sh
uv run --locked --extra browser --extra direct pytest -q \
  tests/test_frontend_runtime.py -k checked_in_dashboard
```

Expect one passing test. With a synthetic field inventory, it creates the
managed sheet, changes its title, verifies a no-op on replay, and detects a
manual title edit. It does not execute QVS or render a KPI.

## Demo: adopt one sheet, preserve its neighbor

Run this from the source checkout without Qlik credentials:

```sh
uv run --locked --extra browser --extra direct pytest -q \
  tests/test_app_adopt.py -k adopted_baseline_turns_conflicts
```

The fake Engine starts with the pilot sheet and an unrelated sheet. The test
adopts the matching pilot objects, then changes only the pilot title in the
spec. Without the baseline the plan conflicts; with it the plan updates one
title, leaves the neighboring sheet untouched, and replans to three no-ops
after the save. In an alternate run, a manual title edit lands between review
and apply. The same reviewed plan is refused before a save, mutation, or
recovery checkpoint.

This test demonstrates the ownership and drift checks against a fake Engine.
The separate [live browser-SSO rehearsal](../docs/sso-app-commands.md#live-rehearsal-result)
verified read-only adoption and refusal of a changed local spec; it did not
apply a change.

## Live PEM pilot result

The three separate guarded PEM actions worked on one authorized disposable app: the script was saved and verified, reload persisted `SmokeStep` and `SmokeValue`, and frontend apply created one master measure, sheet, and KPI. The subsequent script and frontend plans were no-ops. The Engine calculated `3`, and Qlik Sense displayed `3` in the browser at a usable viewport. No publication or changes to unmanaged objects were planned. A second pass using `app plan` and `app apply` also verified the combined workflow: save a comment-only QVS change, reload, review and save a sheet title change, then replan with no changes. The Engine still returned `3`; the browser session expired before the renamed sheet could be checked visually.

See the README for [PEM script save](../README.md#plan-and-save-a-load-script-over-pem), [reload](../README.md#reload-a-saved-script-over-pem), and [sheet apply](../README.md#plan-and-apply-sheets-over-pem). The steps below describe the separate browser-SSO workflow.

## Run on an authorized disposable app

Use a new private artifact directory outside the checkout (`umask 077; WORK=$(mktemp -d)`). Keep live snapshots, plans, backups, and baselines out of Git. Use the same physical app UUID and proxy URL throughout, and verify both before writes. Do not reuse a shared or production app.

1. **Review the load script.** With an authenticated SSO connection, run `qlix script check examples/synthetic-smoke.qvs --connection work` for a transient syntax check. Make a separate review plan with `qlix script plan examples/synthetic-smoke.qvs --connection work --app "$APP_ID" --output "$WORK/script-plan.json"` and inspect the planned script change. Use [the guarded script workflow](../README.md#load-scripts) to save only after approving that exact plan. Saving the script does **not** reload the app.
2. **Reload through Qlik’s approved workflow.** This is separate from saving and requires its own authorization. Wait for a successful reload. Inspect the app with `qlix inspect --connection work --app "$APP_ID" --output-dir "$WORK/pre"`. Check the spec against the post-reload fields with `qlix dsl validate-fields examples/bi-as-code.yaml "$WORK/pre/app.json"`.
3. **Review the sheet plan.** Run the commands below. Expect a reviewable plan for one new master measure, sheet, and KPI, not changes to other sheets. Require both exit 0 and a JSON `status` of `reviewable` before proceeding.

   ```sh
   qlix dsl plan examples/bi-as-code.yaml --app "$APP_ID" \
     --snapshot "$WORK/pre/app.json" --library "$WORK/pre/library.json" \
     > "$WORK/frontend-plan.json"
   qlix dsl apply examples/bi-as-code.yaml --app "$APP_ID" \
     --snapshot "$WORK/pre/app.json" --library "$WORK/pre/library.json" \
     --review-plan "$WORK/frontend-plan.json"
   ```

4. **Save and verify separately.** After explicit approval, follow the [guarded frontend apply](../README.md#frontend-dsl) workflow with the exact plan hash. Open the sheet in Qlik and verify the KPI reads **3**. Re-inspect into a new directory, then run `dsl plan` against those new snapshots with `--baseline` pointing to the verified apply run's `baseline.json`. Expect only no-ops for managed entities. Retain the reviewed evidence privately.

For an existing app, inspect and review first. Observing an existing object does not establish ownership. This pilot adds a new managed sheet with its own IDs; it does not convert arbitrary live objects into YAML or claim them automatically.
