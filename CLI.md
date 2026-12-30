# CLI quick reference

Run `qlix` with no arguments for the command overview and starting points. Use `qlix --version` and `qlix COMMAND --help` to check your installed build. The overview groups commands by task — Connect, Read app metadata, Start, author and deliver, Offline helpers — so a command that exists is never missing from `--help`; one without a declared section appears under "Other commands". This reference describes the source checkout. `qlix` is not Qlik's official `qlik` CLI.

A close typo suggests the command it probably meant, at any depth, without
running it: `qlix scirpt` → `script`, `qlix app chek` → `check`. A name with no
close match keeps argparse's full choice list instead of guessing.

Runtime failures read as prose, not JSON, whenever both stdout and stderr are a
terminal: this applies to every command, because the deciding question is where
the output goes, not which command ran. A known next step is named — a missing
`Qlikfile.toml` points at `qlix init`, a missing policy says where it must live
and that `README.md` describes its contents, a missing direct profile says to add
the table to `$XDG_CONFIG_HOME/qlix/config.toml` (`~/.config` by default) or to
inline its keys in the policy target, and a missing PEM credential says to
export it outside the checkout. Redirecting either stream, or passing `--json` on
a command that offers it, returns the stable JSON error contract instead.

Successful reads are human-readable on a terminal for `apps`, `sheets`, `fields`,
`init`, `app check`, `use`, `connections`, `sign-ins`, `disconnect`,
`setup --show`, `cache`, `script lint`, `ref fn` and `qvd schema`; everything else
prints JSON, with `--json` forcing it there too. Interactive styling respects
`NO_COLOR` and `TERM=dumb`, and exit codes are unchanged.

## Exit codes

- `0` — command succeeded, check passed, or state was already up to date.
- `1` — runtime, policy, configuration, or validation error (including `app`
  CLI usage errors, so a typo cannot masquerade as a check failure).
- `2` — check failed, drifted, or conflicted (`app check`, `script lint`,
  `script plan` syntax rejection, `script lineage` issues, `dsl plan` conflicts),
  or argparse usage error on non-`app` commands.

## Shell completion

Load completion for the current shell using the installed `qlix` you trust:

```bash
# Bash: generate once, then add the source line to ~/.bashrc
qlix completion bash > ~/.qlix-completion.bash
source ~/.qlix-completion.bash
```

```zsh
# Zsh (or add to ~/.zshrc, after compinit)
autoload -Uz compinit && compinit
source <(qlix completion zsh)
```

Nushell: save the adapter with `qlix completion nushell | save qlix-completion.nu`,
then import it from `config.nu` (use the actual path to the saved module):

```nu
use /path/to/qlix-completion.nu qlix-complete
# If you already have an external completer, call qlix-complete $spans in
# that closure and keep your existing fallback when the result is null.
$env.config.completions.external.completer = {|spans| qlix-complete $spans }
```

Completion suggests subcommands, flags, and fixed option values such as
`--phase frontend`. It does not read local profiles, start a broker, or
contact Qlik. When it has no suggestion, the shell can fall back to file
completion.

## Start a local project

`qlix init [DIR]` creates `Qlikfile.toml`, `load.qvs`, and `sheets.yaml`. Omit
`DIR` to use the current directory. The starter loads three inline values and
defines one KPI for their sum. The command prints a JSON summary and exits **1**
on a filesystem error. It checks all three paths before writing and never
overwrites an existing file. Run `qlix app check` in the project directory to
check the result offline.

The manifest's `configure-me` connection is a placeholder for a logical name
in a separately trusted policy. `init` needs no policy or sign-in, makes no Qlik
calls, and does not initialize Git. Use `app scaffold` to derive sheet YAML
from an export, or `app create` to create a live Qlik app.

## Choose a connection

For browser SSO, paste your Qlik URL: `qlix setup https://HOST/PROXY/hub/`.
Setup first reuses a ready qlix connection for the same server and virtual proxy.
If none exists, it looks for a matching terminal-browser tab, then attaches to a
local Chrome, Chromium, Brave or Edge that advertises remote debugging through a
`DevToolsActivePort` file in its profile directory (Chrome offers that toggle at
`chrome://inspect/#remote-debugging`). Setup prints `selected candidate: <browser label>`
before attaching: the label names the browser family that supplied the endpoint, or
the explicit `QLIX_CHROME_CDP_URL` override, and is not proof of the profile or the
identity holding your Qlik session. Setup refuses with override
guidance when several of them are running. A browser started with
`--remote-debugging-port` is used only when you point `QLIX_CHROME_CDP_URL` at its
loopback `ws://` or `http://` endpoint; qlix does not probe 9222 or other
conventional ports unless you set that variable.
Paste the Hub URL from the tab you want, including a path like `/hub/my/work`.
Chrome setup prefers a unique exact URL match, then a lone tab for that server
and proxy. If no tab matches or several remain, qlix opens the pasted Hub URL
in a new tab instead of guessing. Approve Chrome’s attachment prompt and finish
sign-in in the new tab if needed.
Setup stops on an attachment error instead of disconnecting an existing broker or
trying another identity. A connection for the same server and virtual proxy that is
not ready also stops setup, naming its state and reason.
Cookies and certificate keys stay in the browser.
A new connection is named `default` when that name is free, otherwise after the
server and virtual proxy; setup never rebinds a connection serving another endpoint.

To choose a backend explicitly, pass `--backend terminal-browser`, `--backend chrome-cdp`
(requires the `direct` extra for WebSockets), or `--backend playwright` (managed browser).
`--backend chrome-cdp` selects a browser again, even when a `chrome-cdp` broker already
holds the name; because connection status reports no CDP endpoint, setup stops instead of
assuming that broker attached to the same Chrome. Re-run without `--backend` to reuse it, or
disconnect it deliberately and connect the browser you want.

Which extra to install for each of these backends is in the
[install by backend](README.md#install) matrix. A backend whose extra is missing is
refused before a broker starts, naming the extra and `--backend terminal-browser`; it is
never left running in `sign-in-failed` waiting to be disconnected.

Bare `qlix setup` prompts for the URL or an existing PEM profile. To save only a
preference without connecting, use `qlix setup --profile work` or
`qlix setup --connection work`.

`qlix setup --show` prints the connection those commands will actually use and
where it came from: `setup` for a saved choice, `environment` for
`QLIK_CONNECTION`, or `builtin` for the implicit `default` broker.
`qlix setup --clear` removes a saved default, including a remembered app;
clearing one that is already absent succeeds, so it is safe in a script.

The saved default applies to `apps`, `sheets`, `fields`, `model` and `inventory`, and to the
broker-only `inspect`, `script-hash`, `masters`, `script check` and
`script plan --app`. An explicit `--connection NAME` or `--profile NAME` always
wins. Under a PEM default, a broker-only command refuses rather than quietly
using another broker:

```sh
$ qlix setup --profile work
$ qlix script-hash --app APP_UUID
{"error": "qlix script-hash needs a browser broker, but the default connection is PEM profile 'work'. Pass --connection NAME."}
```

Without setup these commands keep using the broker named by `QLIK_CONNECTION`
(or `default`). QRS still requires the broker. A failed connection never
triggers a fallback to another identity. Deployment commands (`app`, `dsl`) and
explicit `qlix direct` invocations are unaffected.

| Task | Use |
| --- | --- |
| List apps, sheets, or field names without a browser | `qlix direct --profile work …` with a [configured certificate profile](README.md#read-engine-metadata-directly-with-a-client-certificate). Put profile options before the subcommand. |
| Reuse browser SSO for reads, full snapshots, or live validation | `qlix connect work --url HTTPS_PROXY_URL --wait`, then pass `--connection work` to the read or validation command. |
| Compile YAML, compare local files, plan a frontend change, or preview a reviewed apply | The corresponding offline `qlix dsl` or `qlix script` command. No sign-in is needed. |
| Save a reviewed change | Follow the [script](README.md#load-scripts) or [frontend](README.md#frontend-dsl) apply workflow. Direct PEM supports [guarded script save](README.md#plan-and-save-a-load-script-over-pem), [guarded reload](README.md#reload-a-saved-script-over-pem), and [guarded sheet apply](README.md#plan-and-apply-sheets-over-pem). |

A profile and a broker can both be called `work`; they are separate. A broker marked `ready` reached the Hub; `qlix apps --connection work` checks Engine access. `qlix connections` is local status only.

`--wait` polls quietly while you sign in, and after one second tells the terminal
so it does not look hung: `[1.3s] waiting for 'work' to finish sign-in; complete it
in the browser (up to 300s, Ctrl-C then `qlix connections` to check)`. That line is
stderr-only and appears only when stderr is a terminal; `QLIX_PROGRESS=never`
silences it.

## Find an app and read its metadata

```sh
qlix direct --profile work apps --match sales --table
qlix direct --profile work sheets --app-name 'Exact app name' --table
qlix direct --profile work fields "$APP_ID"
```

- `apps` without a selector lists all visible apps. `apps UUID` filters that list; it doesn't open the app. A UUID or name filter with no matches returns `[]` in JSON mode.
- `sheets` and `fields` take a positional UUID, `--app UUID`, or `--app-name NAME`. Name selection is case-insensitive, requires an exact match, and fails if no app or multiple apps match. Use a UUID for stable automation.
- The same selectors work with SSO: `qlix sheets "$APP_ID" --connection work`. SSO can also remember an app: `qlix use "$APP_ID" --connection work --context my-task`, then `qlix sheets --connection work --context my-task`. A PEM profile can remember one too: `qlix use "$APP_ID" --profile work`, then `qlix sheets` (or `qlix sheets --profile work`) reads that app until an explicit selector or `qlix setup --clear`.
- `apps`, `sheets`, and `fields` show a table when stdout is a terminal and JSON when piped or redirected, including under `direct`. Use `--json` to force JSON or `--table` to force a table. App names, sheet titles, and field names come from Qlik; treat them as data.
- Reads still running after one second show a single status line on stderr with
  the SSO connection or PEM profile, never the URL, app, or credentials. The
  default (`--progress auto`) requires both streams to be terminals and is silent
  with `--json`. Use `--progress plain` for logs or `--progress never` to disable;
  the flag overrides `QLIX_PROGRESS`. Fast reads have no progress line.
- Metadata caching is **off by default** (`0` seconds) so no app, sheet, or field
  names are written to disk unless you opt in with `--cache-ttl SECONDS` or
  `QLIX_CACHE_TTL`. Pass `--no-cache` to bypass the cache for one command. Cached
  entries are stored in user-only files (`0600`) under `$XDG_CACHE_HOME/qlix/metadata`
  with hashed filenames. Inspect or wipe them anytime with `qlix cache status`,
  `qlix cache prune [--max-age SECONDS]`, or `qlix cache clean`.

| Command | Default stdout |
| --- | --- |
| `apps` | JSON array of objects with `id` and `name` |
| `sheets` | JSON array of objects with `id` and `title` |
| `fields` | JSON array of field names |
| `model --app UUID --profile NAME` or `model --app UUID --connection NAME` | JSON observed model: table membership, Engine-reported associations, and explicit unknowns. No row reads. |
| `inventory --app UUID --profile NAME` or `inventory --app UUID --connection NAME` | JSON of what the app declares: sheets, master dimensions, master measures, and variable definitions, with `counts` and explicit unknowns. No row reads, no evaluated variable value, no object properties. |
| `app check [QLIKFILE] [--target NAME]` | JSON report with `passed`, `failed`, and `not_verified` checks, plus static `lineage` per target. Offline checks on a valid manifest also report `qvdLineage`: literal QVD producer/consumer candidates, excluded paths, and incomplete targets (informational only). `--target` uses [trusted policy](README.md#targets-policy-and-read-only-preflight). |
| `app scaffold-sheet EXPORT_JSON --app NAME (--sheet ID_OR_TITLE \| --all) [--declare] --output FILE` | Offline: turn a saved `app export` artifact into sheet YAML that pins each live sheet ID. By default every live cell is declared `unmanaged`, so the specification adopts immediately. With `--declare` it also proposes a declaration for each object it can reproduce, verified by compiling it and comparing with the export; anything else stays unmanaged with a reason. No connection, credential, or write. Promote an object yourself by moving its ID into `objects` with its real type and position. |
| `app scaffold EXPORT_JSON [--existing-app LOGICAL_NAME or --adopt] [--output FILE]` | JSON report (`schemaVersion`, `appId`, `appTitle`, `counts`, `unsupported`, `outputPath`) for a starter sheet YAML built from a saved `app export` file. Offline; best effort, not lossless, not a backup. `--existing-app` adds `frontendMatchesExport: true` on success. `--output` writes a new private file (mode 0600) and refuses an existing path. Exit **1** for a missing/unreadable file, malformed JSON, unknown export schema version, existing output, bad arguments, or refusal of the existing-app match. |
| `app audit EXPORT_JSON` | JSON audit of one local `app export` artifact: unused master items, duplicate titles, unresolved references, and what the artifact cannot support. Offline, read-only, advisory. |
| `app export [QLIKFILE] --target NAME --output FILE` | Summary pointing to a private JSON export of visible sheets, objects, and master items (direct PEM or ready browser-SSO broker; trusted `read` grant). Variable definitions and the bookmark inventory are opt-in, direct PEM only. Load script and data rows are not exported. The summary's `inspectionConflicts` count is non-zero when the app has an ownership/type mismatch that blocks planning. |
| `app plan [QLIKFILE] --target NAME --output FILE` | Read-only summary and private combined app review. Exit **2** when blocked; otherwise inspect the phase statuses. |
| `app apply [QLIKFILE] --target NAME --phase PHASE` | Execute one [separately approved phase](README.md#apply-a-combined-plan-one-phase-at-a-time), with an exact review hash and private run directory. |
| `inspect` (SSO only) | JSON summary pointing to a new directory containing `app.json`, `library.json` and `state.json`, with `inspectionConflicts` counting ownership conflicts that will block app-wide planning |
| `script lineage FILE` | Offline JSON report of literal tables, inputs, `STORE` outputs, `INCLUDE`s and `SET`/`LET` variables. Exits **2** when an include is missing or cyclic; unresolved variables or `RESIDENT` tables exit **0** unless `--strict`. |
| `script reload-transient FILE --connection NAME --endpoint URL --anchor-app UUID --sha256 HEX [--expect EXPR=VALUE]` | Reload an operator-pinned script in a disposable QA session app. No save or persistent document open. |
| `dsl compile` | Compiled JSON by default; `--check` is silent. Since 0.3.4, `--summary` prints a validated inventory and `--output` writes JSON to a new private file. |
| `dsl plan` / `dsl apply` without `--apply` | JSON plan, including any explicit `retire` action and its descendants |
| `retire_sheets` (sheet YAML) | Explicit pinned sheet IDs to retire. Requires the separate `frontend_retire` capability (plus `frontend_apply` when the same plan creates or updates), refuses drift, unowned children and live inbound references, and never treats an omitted sheet as deletion. See [Retire a sheet explicitly](README.md#retire-a-sheet-explicitly). |
| Successful live `dsl apply` | Text summary by default; `--json` returns status, app ID, review hash, save result, recovery directory and baseline path. Errors remain on stderr. |

## Inventory what an app already declares

```sh
umask 077
qlix inventory --app "$APP_ID" --connection work > inventory.json
```

`inventory` reads what the app currently contains before anyone changes it: its
sheets, its master dimensions and measures with their definitions, and its
variable definitions. It runs over a ready SSO broker or a direct certificate,
so it also covers PEM: `masters` reaches master items through QRS on a broker
and refuses when QRS and the Engine disagree, while `inventory` reads QIX only.

The report is metadata only and names its own bounds under `scope`:
`rowData: not_read`, `variableValues: not_evaluated`, `objectProperties:
not_read`, plus the exact `engineMethods` list it may call. Definitions are
reported verbatim and can contain credentials or other sensitive literals, so
keep the file out of Git. Sheet, dimension, measure, and variable order is
sorted by ID so two runs over an unchanged app compare equal.

It is not a substitute for `model` (tables, fields, and associations) or for
`app export` (object properties and ownership). Use all three together when you
are deciding how to improve an existing app: `inventory` for what it declares,
`model` for what the data looks like, `app export` for how the sheets are built.

Live evidence (2026-12-07, personal PEM profile, client-managed Qlik Sense): one
app reported 5 sheets, 52 master dimensions, 13 master measures, and 7
variables, and a repeat run produced a byte-identical file. Every master carried
a `qMetaDef` title and every dimension its `qFieldDefs`, so display names need no
second read. The published copy of that app returned the same five sheet titles
at 12:04 and the same counts, which is visibility evidence for that identity only:
community sheets were not present, so their coverage stays unverified.

The broker dispatch of `inventory` is proven live (2026-12-07) over
`--connection` against `https://qlik.example.com/proxy`: reports for the
work-in-progress app, its published copy and a second app were byte-identical to the
PEM reports from the same day apart from `scope.transport`, so the two transports
agree object for object. A repeat over three apps opened three Engine sockets,
one per app switch, and kept a cached session between calls. That run used
`--backend terminal-browser` against a tab already signed in; two earlier
Playwright attempts launched a headed browser on the same build, logged the SSO
prompt, and ended at the 15-minute `sign-in-failed` / `TimeoutError` boundary with
`engine_socket_opens: 0`, so no Qlik session was consumed. A graphical window that
nobody is watching produces no sign-in; an attached tab that is already
authenticated does.

The two published-copy reports also show what `inventory` is for: the 12:04 PEM
report had 5 sheets and 7 variables, and the 16:55 runs over both transports
returned 6 sheets and 8 variables, adding a language sheet and a language
variable. Comparing two reports is how a change like that shows up.

Scale observed on the same host: an app with 1,245 variables produced a 160 KB
report, of which 33 KB was definitions, so the JSON is readable but not small.
1,213 variables carried `qIsScriptCreated`; the other 32 omitted the flag, and
`inventory` omits `scriptCreated` for those rather than inferring one. Master and
sheet IDs are not always UUIDs; a sheet created in the client came back as
`shtBbb`.

The 0.5.2 wheel was also built and installed into a clean environment:
`qlix inventory --help` and the bundled `qlix skill` expose the command offline,
and a PEM run from that installed wheel matched the source-checkout report for
that published app byte for byte (same sha256), so the packaged artifact
and the checkout agree.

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
private run directory before using the suggested command. For reviewable frontend
updates, the explanation names each entity and distinguishes YAML edits from
changes introduced by compiling the old YAML with the current compiler.

`app plan`, `app apply`, `app reload`, `app export`, and `app adopt` also print elapsed-time stage messages on stderr as
they run. `--progress auto` (default) shows them only on a terminal. Use
`--progress plain` for CI logs or `--progress never` to suppress progress, not
errors or the requested `--explain` output. Set `QLIX_PROGRESS` to any of these
three modes to choose a default for a shell session or CI job. An explicit
`--progress` overrides it, including `--progress auto`. During `app apply --phase script`,
progress shows the syntax check, backup, readback, save and reopen checks
without printing script text. Direct exports report object counts as children are
discovered; brokered exports show the request and artifact-writing stages, not
an object count during the broker read. Adoption reports how many declared entities
failed to match and how many unmanaged entries were missing, or confirms the
local ownership baseline was written. During a reload, existing Engine
progress polls report running/finished and an error count, never raw diagnostic
text. During `app apply --phase frontend`, progress distinguishes planned entities
from individual writes that passed readback; a sheet can require more than one
write. Reopen verification is reported separately. A finished reload poll is not proof of success: save and verification follow. A script deployment
must keep the same run directory through save, reload, and frontend review.
If the endpoint is busy, `app apply` leaves the previous phase intact; retry in
the same run directory once the endpoint is free. For the reload phase, qlix
checks the reviewed script and model marker (or blank model), configures the
Engine session, then checks them again before asking it to run the script.
A setup refusal or drift found there leaves the verified script phase intact.
Resolve the refusal or review the changed state before explicitly trying again;
there is no automatic retry. These reads are not a server-side lock.
If a phase has **started** but not verified, inspect the run and its phase
directory instead of replaying it. A local write can fail after the phase
directory or `started` record is installed but before its journal exists.
Do not clear those records to force a retry.

Direct frontend apply checks the reviewed script digest and reload marker after
reading the initial inventory and again before each persistent object write and
save. If initial checks fail, `app apply --phase frontend` leaves the prior run
record intact. Once backup starts, inspect the phase rather than replaying it.
In a failed `journal.json`, a `not-sent` object entry means that particular
write was withheld; it says nothing about earlier entries. An `attempted` entry
without readback is uncertain. If a final check prevented `DoSave`,
`saveAttempted` is false. These checks do not lock out other Qlik writers.

For a direct frontend apply, `reopen-unverified` means same-session readback
passed, not that the reopened app matched. Check `saved` to see whether a save
was acknowledged. Legacy `dsl apply` verifies in the writing session only.

Direct frontend apply with an explicit `retire` action also checks that the
retiring sheet's full subtree still matches the reviewed plan before each
`DestroyObject`, journals the intended targets, and verifies after destruction
that only those reviewed objects disappeared. A retirement failure is journaled
like any other frontend attempt; there is no rollback. Only top-level sheets
with no unowned children or live inbound references are retirable, and the plan
requires the separate `frontend_retire` grant. The reference check covers generic
objects and masters; bookmarks and variables are not scanned. Legacy `dsl apply`
refuses a retirement unless `--connection` names a broker started with
`--frontend-retire-app`.

For all four writers (script, reload, frontend, and variable creation), only
`DoSave`'s empty result (`{}`) acknowledges a save. If the reply is lost or
unrecognized, the app may already have been saved. Inspect it before retrying.

An inconclusive name lookup is not evidence that an object is missing.
`app create-variables` stops before creating any variable if it cannot settle
every name. A reload that cannot confirm a required field stops before save;
if the field check fails on reopen, the save stays acknowledged but unverified.

A suspected session-limit refusal also starts a five-minute local cooldown for
new PEM sessions to the same Engine endpoint, including reads.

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

**Upgrading a 0.5.2 baseline:** the first property edit plans the entire frontend
with the current compiler. Review compiler-generated changes (including other
objects) as well as your edit before confirming the plan hash. The upgrade must
keep the same entities, parents, references and sheet cell order. Successful
apply returns a current baseline; use it for subsequent plans. A verified no-op preserves the original baseline and performs
no Engine write. Keep the original qlix version and reviewed artifacts available;
do not edit the baseline to bypass a refusal. Re-adoption of older compiler
payloads may also be blocked. Sheets with hidden/non-cell children are reported
as planning conflicts until apply can safely handle them, even when those children
are declared unmanaged.

Pass the baseline to `app plan --baseline` so later YAML edits become reviewed
updates instead of ownership conflicts. Adoption only claims objects; it does
not convert an app to YAML for you.

## Scaffold tracked YAML from a saved export

```sh
qlix app scaffold "$work/frontend.json" --output sheet.yaml
```

The input is the local JSON artifact written by `app export`; the output is a
starter sheet YAML the offline compiler accepts. The command is offline: no
connection, broker, credential, or Engine call, and it never saves or reloads.

Supported: base sheets with their cells, `bar`, `line`, `pie`, `kpi`, and
`table` objects, chart dimensions and measures, and master dimensions and
measures backed by one plain field or a literal expression. The conversion is
**best effort, not lossless, and not a backup**: logical keys replace live object
IDs by default, so the default YAML is a new-app starter, not input to `app adopt`; for an app
qlix did not create, use `app scaffold EXPORT_JSON --adopt --output sheet.yaml`.
This mode pins IDs, mirrors referenced masters and keeps inline members inline.
Objects it cannot reproduce stay unmanaged; the report counts references and
unmanaged objects. Review the YAML and run `app adopt` before planning edits.
Chart-level dimensions and measures become master items, a number format
with no DSL preset falls back to `decimal`, and layout is synthesized when the
export carries no consistent cell bounds.

Default stdout is a JSON report. `--output` writes a new private file (mode
`0600`) and refuses an existing path; the report names the path and never dumps
the YAML.

```json
{
  "schemaVersion": 1,
  "appId": "00000000-0000-4000-8000-000000000012",
  "appTitle": null,
  "counts": {"sheets": 1, "objects": 4, "dimensions": 2, "measures": 3, "unsupported": 8},
  "unsupported": [
    {
      "objectId": "bar-2",
      "objectType": "barchart",
      "title": "Revenue by short region code",
      "reason": "references master dimension dim-calc-master that is not converted"
    }
  ],
  "outputPath": "sheet.yaml"
}
```

`appTitle` is `null` because the export artifact does not carry the app name.
`outputPath` is `null` without `--output`. Exit **0** means a scaffold was
produced, `TODO`s allowed; **1** means a runtime or usage error (missing or
unreadable file, malformed JSON, unknown export `schemaVersion`, existing
output, bad arguments). A generated file that the offline compiler would reject
is refused rather than written.

Anything that cannot be converted faithfully stays visible: a `TODO` comment in
the YAML plus an `unsupported` entry with object ID, type, title, and reason.
That covers containers and other nested objects, master visualization templates
(`masterobject`), calculated dimensions, drill-down and cyclic dimensions,
unsupported chart types and shapes, orphan objects, inspection conflicts,
variables, and bookmarks. A chart that references a master item which was not
itself converted is reported as the referrer. Skipped charts do not leave behind
generated master items. Expressions and master references
are never invented, and bookmark selection state is never emitted.

### Recover a supported existing qlix spec

```sh
qlix app scaffold "$work/frontend.json" --existing-app LOGICAL_NAME --output sheet.yaml
```

Supply the original logical DSL `app:` name. This mode preserves deterministic
qlix IDs, not arbitrary native Qlik IDs. It refuses to write if the export has
unsupported frontend objects, ownership conflicts, synthesized layout or masters,
or if compiled IDs, ownership, or declared properties differ from the export.
A successful report adds `frontendMatchesExport: true`. This compares a saved export,
not the live app, and does not create an ownership baseline. Review the YAML,
point the original Qlikfile target at it, and run `app adopt` against the
original app. Adoption still checks the current live objects independently.
Optional bookmark and variable metadata is not carried into the spec.

## Audit an export for unused masters and broken references

```sh
qlix app audit "$WORK/frontend.json"
```

This reads one artifact from `qlix app export` and prints a JSON report. It needs
no connection, no policy, and no credentials, and it never deletes, repairs,
renames, or saves anything. Findings are advisory.

| Category | Reports |
| --- | --- |
| `unusedMaster` | A master dimension or measure that no exported sheet, chart, list box, or template references. |
| `duplicateTitle` | The same title on two or more sheets, or on two or more master items. Sheets and masters are grouped separately, and comparison ignores case and repeated whitespace. |
| `brokenReference` | A `qLibraryId` the exported master library omits or lists under another kind, or a literal or bracketed field name the exported model does not list. |

Each finding carries a stable `id`, a `code`, the object `objectId`/`objectType`,
its `title` where the export records one (master item titles are not chart labels), the `property` path of an unresolved
reference, and a `reason`. `counts` gives per-
category totals, and `unknown` lists everything the artifact could not settle:
an incomplete master inventory, a missing model field inventory, an object with
no exported properties, and a `masterobject` master visualization whose
hypercube keeps local template placeholders (`d1`, `m17`) that never appear in
the app-level master lists. Those placeholders are exempt, so an ordinary
published app is not reported as broken. A non-empty `unknown` means the
audit could not verify part of the app. A `status` of `no_findings` means no
findings within the audited scope; it is not an all-clear.

Read the scope first. The export contains only objects the connected identity
can read, so a sheet or master shared to someone else is outside the audit.
Within sheet and master expressions only simple bracketed field names are checked.
Expressions with set analysis, expansions, or comments are skipped. Bare
identifiers are not interpreted. These limits are listed under `unknown`.

The audit does not delete. Do not treat a finding, or the absence of one, as
permission to destroy an object: explicit sheet retirement is a separate reviewed
action with its own capability, and a successful `Destroy*` call is not proof of
zero inbound references. The export also cannot see what it was not allowed to
read. Repair the app through a reviewed plan, not from this report.

The report goes to stdout only and may contain object titles. Redirect it with a
restrictive umask; do not commit it.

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
A first reload consumes a claim beside the creation receipt immediately before
`DoReloadEx`, not during session setup. A different run directory cannot replay
that attempt. A crash between recording it and sending the request is still
uncertain: do not clear the claim. After a verified reload, make a fresh frontend
plan; do not reuse the first-reload plan.

## Create missing document variables (direct PEM only)

```sh
qlix app create-variables Qlikfile.toml --target dev --payload variables.json
```

The trusted local policy target needs `transport = "direct"`, exactly one app in
`apps`, the `variable_create` capability, and `variable_create_sha256` set to the
lowercase SHA-256 of the **exact file bytes** reviewed by the operator. The
Qlikfile itself cannot grant permission. The payload must identify that same app:

```json
{
  "targetAppId": "00000000-0000-0000-0000-000000000001",
  "variables": [{"name": "vLanguage", "definition": "FR"}]
}
```

Supply 1–64 unique names. Definitions are passed as text, not evaluated or
printed by the CLI. This command never updates an existing variable or reloads
the app. It takes the same local endpoint lease as direct script, reload, and
frontend writes, before opening the app. A busy refusal creates nothing; retry
once the other writer finishes. Once admitted, it checks all names before
creation and saves once, after reading back the requested definitions. It reports
`created` only after a fresh session on the same app reads back every requested
name and exact definition. A variable marked as script-created does not count.
The lease is held through that check. If the save is acknowledged but the check
fails, inspect the app; the command does not retry or undo the write. Writers on
other hosts or outside qlix do not share the lease and can still change the app.

## Catch malformed sheet formulas before planning

`qlix dsl compile SHEETS.yaml --check` rejects empty expressions, mismatched
parentheses/braces, unterminated quotes, bracketed field names or block
comments, and missing operands such as `Sum(Amount) +`. The offline check also
covers explicit listbox title formulas. Diagnostics name the YAML property
(e.g. `measures.total.expression`) and give positions relative to the formula
body when possible, without echoing the formula. `dsl plan` uses
the same compiler, so these failures also stop plan generation.

This is not a grammar or a type checker. Formulas containing `$(...)` are left
to the Engine because expansion can change their syntax. Use
`qlix dsl validate-expressions SHEETS.yaml --app UUID --connection NAME` against
the intended model for the Engine verdict, including function and field checks.

### Require Engine validation before frontend review

```sh
qlix dsl plan SHEETS.yaml --app UUID --snapshot app.json --library library.json \
  --check-expressions https://HOST/PROXY --connection work
```

This explicit mode first plans offline. If the result is reviewable, it sends
that same YAML to the named broker for validation against the intended app.
The broker must match the specified endpoint before opening an app. If the
Engine rejects a formula, or a required field, variable or bookmark is missing,
qlix prints `expressions_rejected` with property locations and exits **2**
without emitting a plan hash. On acceptance, the same deterministic diff is
still derived from the supplied snapshots (`offlineOnly: true`). The plan
does not record that the live gate ran and is not a receipt for a future
reload or apply. The broker must run a build that supports the option.

For a policy-bound PEM target, the equivalent opt-in checks are:

```sh
qlix app frontend-plan Qlikfile.toml --target dev --check-expressions --output frontend.json
qlix app plan Qlikfile.toml --target dev --check-expressions --output combined.json
```

The sheet-only command writes no review when formulas or dependencies fail.
A successful sheet-only review does not record whether the gate was used.
The combined command puts the result in `frontendChecks` and blocks the
frontend phase on rejection. If the tracked script differs from the saved
script, or no reload marker is available, the combined command defers the
check rather than validating against a stale or unavailable model. Both
commands refuse to use results if the observed script or reload marker changes
while validating. No syntax check here reloads the app or verifies browser
rendering.

## Check a load script against the installed Engine

`qlix ref sync` records what the connected Engine reports for its own script
functions, so later checks work offline:

```sh
qlix ref sync --connection work -o qlix-functions.json
qlix ref fn 'Num#'
qlix ref fn Abs          # not listed: suggests fAbs
qlix script lint load.qvs --ref qlix-functions.json
```

`ref sync` calls the Global `EngineVersion` and `GetFunctions` methods, opens no
app, and writes a deterministic JSON file recording the engine version, the sync
date, and each function's name, group and signature. Commit the file if the
project wants the check reproducible. `ref fn` and `script lint` read it without a connection: `--ref`, else
`$QLIX_FUNCTIONS`, else `qlix-functions.json` in the working directory. Both
print a readable summary when stdout is a terminal and JSON when piped,
redirected, or invoked with `--json`. The lint report's `referenceSource`
records which one was used (`argument`, `environment`, `working_directory` or
`none`). Without a reference the unknown-function and arity checks do not run,
so a clean report is `not_verified`, never `ok`; `ref fn` refuses instead.

If another machine has already captured the native `GetFunctions` response,
import the full successful JSON-RPC response or its `result` object offline:

```sh
qlix ref import get-functions.json --engine-version VERSION --output qlix-functions.json
```

Supply the version from the same Engine capture. The resulting reference
records the capture SHA-256 but not the raw response or endpoint. The version
is operator-supplied, not verified by qlix; the import timestamp is not the
capture time. Only function names, groups and signatures are imported.

`script lint` reports three things:

- a function the reference does not list (warning, with the nearest name). The
  Engine catalogue omits some script-only functions (`QvdCreateTime` and the
  other QVD metadata functions, `Exists`, file functions), so qlix carries a
  small documented list and never treats an unknown name as an error;
- an argument count outside the signature's bounds (error) for simple,
  unambiguous signatures. Overloads, complex signature notation, and calls
  whose arguments contain `$(...)` are not checked for arity. `SUB` and `CALL`
  names are not treated as built-in functions;
- `Num#`, `Date#`, `Timestamp#` or `Time#` applied to a field a readable QVD
  header already types as numeric or date (error) — the case that silently
  yields nulls.

For a script that loads from Qlik libraries, bind each literal source to a
local copy of the QVD explicitly:

```sh
qlix script lint load.qvs \
  --qvd-source 'lib://Finance Data/archive/orders.qvd=./fixtures/orders.qvd'
```

Repeat `--qvd-source` for additional files. Matching is exact and applies only
to literal `FROM ... (qvd)` clauses. The supplied local header is evidence about
that copy, not proof it matches the server file. qlix never opens the Qlik library
or decodes QVD records. An unmapped library QVD is a `qvd_source_unverified`
note, not a type finding. SQL and dynamic sources are not resolved. QVD field names are matched case-sensitively. For
`RESIDENT`, lint carries forward only unchanged fields or aliases from an
immediately preceding simple load whose table identity is clear. For stacked
`LOAD` statements, lint starts at the innermost source and carries only
unchanged fields and unambiguous aliases to the next layer. It does not infer a
result type for a calculated field, a duplicate output, or a dynamic field
list. This is text analysis, not a QVS parser; it does not replace `script check`
or a reload.
`--warn-only` downgrades every finding to a warning; `--strict` exits 2 on
warnings too, and when no function reference was found.

To check a standalone loader and its local modules without a Qlikfile:

```sh
qlix script lint load.qvs --follow-includes --ref qlik-functions.json
```

The default still checks one file. With `--follow-includes`, the lint follows
literal includes beneath the loader's directory, once per file. `status` and
`findings` describe the loader itself; `includes` contains per-file results and
`scope.status` is the overall verdict used for the exit code. Missing or cyclic
local includes are failures (`lineageIssues`); dynamic and outside-directory
includes remain `not_verified`. `--warn-only` also downgrades lineage findings
in this standalone mode. Files are linted separately rather than expanded into
a single script.

If a QVD path starts with one directory variable, specify its effective
value explicitly. For a `FROM [$(vRoot)orders.qvd] (qvd)` clause:

```sh
qlix script lint load.qvs \
  --qvd-prefix 'vRoot=lib://Finance Data/archive/' \
  --qvd-source 'lib://Finance Data/archive/orders.qvd=orders.schema.json'
```

This substitutes only the leading variable and looks up the resulting URI in
explicit local bindings. It doesn't evaluate `SET`/`LET`, fetch the library
file, or expand the rest of the script. Supply the actual effective prefix for
the environment being checked. The report records both the assumption and
where it was used; the type findings are conditional on that assumption.
In offline `app check --lint-scripts`, use the existing target-qualified form,
for example `--qvd-prefix 'dev.vRoot=lib://Finance Data/archive/'`.

### Replay type checks without moving the QVD

On the machine that can read the QVD, export its header-derived field types:

```sh
qlix qvd schema /data/orders.qvd --output orders.schema.json
```

Then use the JSON on the machine running the lint:

```sh
qlix script lint load.qvs \
  --qvd-source 'lib://Finance Data/archive/orders.qvd=orders.schema.json'
```

The `qlix/qvd-schema` file contains field names and types only: no rows, symbol
values, table name, record count, source path or connection details. Field
names can still be sensitive; share the snapshot only with authorized users.
`--output` writes a new private `.json` file and refuses to overwrite an existing
file. `app check --lint-scripts` accepts the same snapshot in a target-scoped
binding. Refresh the snapshot when the real QVD schema changes; the lint does
not compare the snapshot with the live file.

### Gate all tracked scripts and sheets in CI

```sh
qlix app check Qlikfile.toml --lint-scripts --lint-ref qlix-functions.json \
  --qvd-source 'dev=lib://Finance Data/archive/orders.qvd=./fixtures/orders.qvd'
```

This adds each target's script lint to the normal manifest, sheet compile and
lineage checks. It lints the main script and each local `INCLUDE` already
resolved by lineage within the Qlikfile directory, once per target. The
included files have separate reports under `scriptLint.<target>.includes`,
with positions relative to each file; `scope` reports the number of files
checked and the combined lint status. No type information flows across
includes. Dynamic and external includes remain unverified, and automatically
resolved local QVD paths cannot leave that directory. Explicit QVD bindings
are scoped by the target name, even if two targets
use the same library URI. `--lint-ref` is optional and explicit: without it,
function lookup and arity are not verified. See `scriptLint` for per-target
findings. Errors fail the check (exit **2**); warnings and unverified QVD
sources are reported separately and do not fail it. A lint error blocks any
requested `--target` live preflight before qlix resolves credentials. This
option does not run Engine script syntax validation or prove a reload.

For repeatable CI runs, add `lint_evidence = "lint-evidence.toml"` at the
top level of `Qlikfile.toml`, before its target tables. Put the inputs in that
file:

```toml
version = 1
reference = "qlix-functions.json"

[targets.dev.prefixes]
vRoot = "lib://Finance Data/archive/"

[targets.dev.qvds]
"lib://Finance Data/archive/orders.qvd" = "orders.schema.json"
```

```sh
qlix app check Qlikfile.toml
```

The manifest entry enables script lint and makes missing QVD evidence or
unchecked includes fail the check. It cannot be overridden by CLI evidence
flags. The evidence file must be inside the Qlikfile directory and accepts
only catalogue and schema JSON paths relative to its own
directory; absolute paths and symlinks that escape it are refused. It does not
accept QVD data files, endpoints, credentials or grants. Target names must
exist in the Qlikfile; a selected live target loads only its own QVD schemas.
Choose either the file or individual `--lint-ref`, `--qvd-source` and
`--qvd-prefix` options, not both. The report records the config file's
SHA-256, not an attestation that the snapshots match the live files. Each
script lint report also records `reference.sha256` for the catalogue it read
and `qvdInputs` with a line, evidence kind and SHA-256 for each metadata input.
For a schema snapshot, the digest covers the exact JSON bytes; for a local QVD,
it covers just the XML prefix before the NUL terminator, never the records.

For an ad hoc check without a manifest entry, pass `--lint-scripts` and add
`--require-qvd-evidence` to make missing evidence fail. For standalone `script
lint`, the same option implies `--follow-includes` and is incompatible with
`--warn-only`. Missing, unreadable or unresolved metadata for recognized
`FROM ... (qvd)` clauses is reported as `qvd_evidence_missing` and exits **2**.
An unchecked include also blocks this mode, because it could hide a QVD load.
This requires readable metadata, not proof of every field's type or of the
snapshot matching a live source.

When metadata is missing, `qvdEvidence` provides a deduplicated checklist:
`missingPrefixes` identifies a variable for `--qvd-prefix`, and
`missingBindings` identifies a literal URI for `--qvd-source`. Each entry
includes its occurrence count and first reported file/line. In `app check`
this checklist is per target and includes locally resolved include files.
`otherMissingOccurrences` counts loads still requiring manual inspection, such
as complex expansions or unavailable local files. The checklist does not infer
prefix values or copy QVD records.

Use `interpretationCalls` to prioritize missing metadata: it counts direct
`Num#`, `Date#`, `Timestamp#` and `Time#` calls on fields of the `LOAD` that directly reads the QVD. The `notes` include the call positions; calls on unresolved
paths also count in `otherInterpretationCalls`. These are **checks waiting for
metadata**, not conversion errors. The report does not include formula text or
field values.

CI can also require the Engine verdict without creating a deployment plan:

```sh
qlix app check Qlikfile.toml --target dev --lint-scripts --check-script-syntax
```

This explicit live mode requires `read` and `script_syntax` in trusted policy
for the selected PEM or browser-SSO target. For SSO, use a ready broker that
supports the command; it verifies the policy endpoint and app route before
opening an Engine connection. qlix does the offline checks first, then
verifies the exact tracked QVS in a transient app. A rejection is reported
under `scriptSyntax` and exits **2** without opening the persistent app. On
acceptance qlix continues with normal live preflight. `scriptSyntax.scriptSha256`
hashes the exact script bytes checked, while the tracked-script comparison
ignores a UTF-8 BOM and normalizes line endings. These digests can differ.
Script planning, brokered `script-hash`, reload checks, and frontend reviews use
that same BOM-stripped LF content digest for stored-script comparisons; explicit
syntax readback still checks the exact bytes sent. Neither step reloads or saves
the app, and a successful syntax check does not verify reload or browser
rendering.

### Require Engine syntax acceptance before script review

```sh
qlix script plan candidate.qvs --app UUID --connection work --check-syntax --output plan.json
```

This explicit mode sends the exact candidate to the broker's Engine for
`CheckScriptSyntax` in a temporary session app. qlix first reads the script back
from that app and compares it exactly, including line endings. If the readback
is missing, ambiguous or different, checked planning exits **1** without a plan.
Guarded script apply also stops before opening the persistent app. A clean
check means the Engine reported no syntax errors, not that a reload will succeed.
On syntax rejection, qlix reports `syntax_rejected` with an error count and available positions, exits
**2**, does not open the persistent app, and writes no plan. On acceptance,
qlix reads the target script hash and binds `syntaxChecked: true` into the plan
hash. `script apply` still checks changed scripts before saving. Without the
flag, planning sends only the target identifier, not the script.

When reusing an SSO connection, the running broker performs the check. Script
checks (including MCP), checked plans and script saves sent through that
connection require a broker that supports exact script readback. Brokered
`dsl apply --connection` likewise requires a broker running the updated build.
An older broker refuses the request before calling the Engine;
qlix does not reconnect or retry it. Reconnect the named broker with the updated
build when ready. Unchecked, hash-only planning and ordinary reads still work
with the older broker.
If a save request loses its reply, inspect the app and journal before retrying.

To bind the plan to a Qlikfile target instead (PEM or SSO):

```sh
qlix script plan load.qvs --qlikfile Qlikfile.toml --target dev \
  --check-syntax --output plan.json
```

The target's trusted policy must grant both `read` and `script_syntax`. The
latter permits staging the candidate in a separate transient Engine app only;
it neither grants `script_save` nor permits a reload. SSO checks the policy
endpoint and app UUID in the receiving broker. For PEM, the certificate files
must be outside the tracked workspace and accessible only by their owner. This
adds SSO planning only; it does not change `script apply` routing or write
permissions.

For a combined review, use `app plan --check-script-syntax` with the same
policy grants. A syntax rejection exits **2** before the persistent app is
opened and no combined plan is written. On acceptance the nested `scriptPlan`
records `syntaxChecked: true`. You can combine this with `--check-expressions`:
changed scripts get syntax-checked now, but frontend validation stays deferred
until the subsequent plan can inspect the loaded model.

Both `script check` and checked planning preserve the Engine's numeric
coordinates in `syntaxLocations` when available (`qTabIx`, `qLineInTab`,
`qColInLine`, `qTextPos`, `qErrLen` and optional `qSecondaryFailure`). These are
QIX coordinates, not editor line numbers: `qLineInTab` is relative to the script
section. The report lists at most 50 locations and never includes raw
messages, script excerpts or section names.

## Expose read-only tools to an agent over MCP

```sh
qlix mcp --ref qlix-functions.json
```

`qlix mcp` serves newline-delimited JSON-RPC on stdin/stdout and exposes four
read-only tools: `ref_fn`, `script_lint`, `script_check` (the Engine's
`CheckScriptSyntax` in a transient app; no save, no reload, no persistent app),
and `qvd_schema` (QVD XML header only). Configure an MCP client with command
`qlix`, arguments `["mcp"]`, and the working directory that holds
`qlix-functions.json`, or pass `--ref` explicitly. Tool execution problems come
back as `isError` results; protocol problems as JSON-RPC errors.

Live syntax checking is a separate operator decision, made when the server
starts:

```sh
qlix mcp --ref qlix-functions.json --connection work --script-root ./scripts
```

`--connection NAME` names the broker whose Engine runs the check; a tool call
cannot override it. `--script-root DIR` names the only directory `script_check`
may submit from. A call must name a file inside that root, either relative to
`--script-root` or as an absolute path that resolves inside it; a symlink counts
only when its final target stays inside the root. Anything else, including a
missing file, a non-regular file, or a sibling directory that merely shares a
name prefix, comes back as `isError` before the file is read or sent. Both flags
are required together: giving only one, a blank `--script-root`, or a root that
is not an existing directory exits **1** before the server reads stdin. Choose a
stable, operator-controlled directory that holds only scripts approved for that
Engine.

`script_check` sends the full script text to that Engine, but neither saves nor
reloads the app. Read-only here means no persistent Engine change, not that no
data leaves the machine. The `--script-root` rule covers only `script_check`:
`ref_fn`, `script_lint` and `qvd_schema` use the server process’s filesystem
permissions, so run the server only with a trusted local client and do not treat
the root as a workspace sandbox. It also does not isolate a check from another
process that can change or rename files inside the root while the check runs.

## Exit status and automation

- Invalid command syntax normally exits **2**. Handled config or connection failures normally exit **1** and report to stderr.
- `app check` reserves **2** for a definite check failure or drift and uses **1** for runtime, policy, or usage errors. **0** means no definite failure, not that every check passed: always inspect `status` and `not_verified`.
- `app audit` exits **0** when it reports no findings, **2** when any finding is present, and **1** for a missing, unreadable, or invalid export artifact. **0** with a non-empty `unknown` list means nothing was found among the objects it could read, not that the app is clean.
- `dsl plan` prints the plan and exits **2** when its JSON `status` is `"conflicts"`, **0** when it is `"reviewable"`. Still require `status == "reviewable"` before considering apply. `dsl apply` in preview mode exits **2** for a matching but conflicting plan and **1** for a handled failure such as a changed reviewed plan.
- `dsl validate-fields`, `dsl validate-expressions`, and `script check` can print a JSON report and still exit **1** when validation fails. `dsl ui-run` exits **1** for a failing report.
- `script lint` exits **2** when a finding is an error, or with `--strict` when only warnings remain or no function reference was found; otherwise **0**, so check `status` (`not_verified` without a reference). `--warn-only` downgrades errors and exits **0**. `ref fn` exits **0** whether or not the name is listed: check `found`. `ref sync` refuses to overwrite a file that is not a qlix function reference.
- A lost reply from a write is not a rollback. Inspect recovery artifacts and live state before retrying. Do not retry session-limit refusals in a loop.

## Disposable pinned reload

With separate operator approval, review the exact UTF-8 QA script and compute
its lowercase SHA-256. Start a dedicated `qlix connect NAME --url URL` with
`--transient-reload-anchor UUID --transient-reload-sha256 HEX` and the appropriate
browser options. Both startup flags are required; script and frontend write grants
do not enable this command. The anchor is a route only, never opened as a document.
Do not disconnect or replace an existing broker without approval.

Use `qlix script reload-transient FILE --connection NAME --endpoint URL --anchor-app UUID --sha256 HEX`.
The client validates the exact script bytes against the supplied digest, and the
broker independently checks its startup pin, endpoint and anchor before opening
an isolated Engine socket. It creates a fresh `SessionApp_`, verifies exact script
readback, and watches the reload finish. Optional `--expect EXPR=VALUE` splits at
the last `=` and checks the exact string returned by `Evaluate` in that session app.
Success reports the digest, reload completion, the matched expectation (or null),
and `persisted: false`. Use a non-sensitive expectation and an approved script:
**no app save does not mean no side effects**. Qlik scripts can access external
connections and write outputs. Review those effects before granting the digest.
Failure exits **1**; verify uncertain results before retrying. `script check`
remains syntax-only.
