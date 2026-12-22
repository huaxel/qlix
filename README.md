# qlix

Edit Qlik Sense load scripts and sheets in Git. Check what you can offline, review what will change, and apply only the approved plan. You can also use qlix to inspect apps without writing to them.

**Try the example from this checkout. No Qlik sign-in required.**

```sh
uv run --locked qlix app check examples/Qlikfile.toml
```

Expect three passed checks and three `not_verified`. The sheet YAML compiles, and qlix can read the script and report its inputs and outputs. No Qlik Engine checked script syntax, ran a reload, or rendered the sheet. See the [one-app pilot](examples/BI-AS-CODE.md) for those next steps.

Already connected? The [CLI reference](CLI.md) shows how to find and inspect apps. For agents, `qlix skill` prints the guide for the installed version.

## Install

Requires Python 3.12+ on Unix.

Install from the package index, choosing the one row that matches how you will
connect. These are alternatives, not steps to run in order:

| Path | Install from the package index | Additional requirement |
| --- | --- | --- |
| Offline commands | `uv tool install qlix` | None |
| Attach to an existing terminal-browser tab | `uv tool install qlix` | `terminal-browser` installed separately and a matching tab |
| Attach to an existing Chrome-family browser (also a `setup` fallback) or read over a direct certificate | `uv tool install 'qlix[direct]'` | Chrome remote debugging and operator approval for the attachment, or an authorized PEM configuration for direct access |
| Start qlix-managed Chromium (Playwright) | `uv tool install 'qlix[browser]'` | The matching managed Chromium and its platform libraries; a display for interactive sign-in |

If you need both Python extras, name them together as one spec:
`uv tool install 'qlix[browser,direct]'`.

The `direct` extra adds the WebSocket transport that `--backend chrome-cdp` and
direct certificate reads use; the `browser` extra adds Playwright for the
qlix-managed browser. The extras enable transports, not access: Qlik permissions
still apply. A `chrome-cdp` attach needs the browser to advertise remote
debugging and an operator to approve any attachment prompt; setup cannot supply
either.

If you install `qlix[browser]`, alone or with `direct`, install the Chromium
build that matches the Playwright in qlix's tool environment:

```sh
bash -c '"$(uv tool dir)/qlix/bin/playwright" install chromium'
```

Do not fetch a separately resolved Playwright or rely on one that happens to be
on `PATH`. Chromium also needs its platform libraries and a graphical display
for interactive sign-in. `QLIK_HEADLESS=1` still launches managed Chromium, but
headless and without an interactive sign-in: it needs a managed profile that is
already authenticated, and fails if the Hub would require a sign-in.

Check `qlix --version` against what you intended to install. When you reinstall,
name the full extras set you want in that one command instead of assuming an
earlier extra is still in place. A shared installation can be backing a broker
other people are using, so coordinate before replacing it; avoid `--force` and
avoid disconnecting a working broker unless that is the change you mean to make.

### Run this checkout

For development, run the source rather than installing a release:

```sh
uv sync --extra browser --extra direct
uv run --extra browser --extra direct qlix --help
```

These read the checked-in lock and run this checkout. They do not install a
published release and do not consume whatever happens to be in `dist/`.

## Start a local project

`qlix init` requires qlix 0.8.0 or later. If `qlix --version` reports an
older release, run these commands from the source checkout instead:

```sh
uv run --locked qlix init sales-demo
uv run --locked qlix app check sales-demo/Qlikfile.toml
```

With qlix 0.8.0 or later installed, run `qlix init sales-demo` and then
`qlix app check sales-demo/Qlikfile.toml` from the same directory.

This creates a `Qlikfile.toml`, a load script with inline sample data, and a
sheet with one KPI. Expect exit code `0` and **3 passed, 0 failed, 3 not
verified** (`status: not_verified`). The local files passed their offline checks;
no Engine syntax check, reload, or render ran. No sign-in or policy is needed,
and no Qlik app or Git repo is created. See
[`qlix init` in the CLI reference](CLI.md#start-a-local-project).

## Connect through the proxy with browser SSO

The walkthrough below uses qlix-managed Chromium, which is what `qlix connect`
defaults to. If you already have the Hub open in a browser tab, use the
[browser attachment guidance](CLI.md#choose-a-connection) instead of starting
Chromium.

```sh
qlix connect default --url https://qlik.example.com/proxy --wait
qlix connections
qlix apps
qlix apps --source qrs
qlix masters --app "$APP_ID" --output ./masters.json
qlix sheets --app "$APP_ID"
qlix fields --app "$APP_ID"
qlix inspect --app "$APP_ID" --output-dir ./inspection
qlix script-hash --app "$APP_ID"
qlix disconnect default
```

### How the broker behaves

The Unix broker owns the browser and serializes Engine calls.

- It keeps SSO alive across CLI invocations until explicit disconnect or the idle timeout (20 minutes by default).
- Repeated metadata commands for the same app reuse that app's Engine socket and document handle. Switching apps or running a transient syntax check closes the old socket first; a syntax-check socket is not retained.
- Failed operations are not replayed.
- `connections` reports `engine_socket_opens` (successful opens for that broker) and `engine_session_cached` (a retained session, not a liveness probe). It reports local broker status, not Engine health.
- Use `--connection NAME` on inspection commands or set `QLIK_CONNECTION`. `use UUID --context NAME` remembers an app for `sheets` and `fields` for the lifetime of the broker; `use UUID --profile NAME` remembers one on disk for a PEM profile, until another `use`, an explicit selector, or `qlix setup --clear`.
- `apps` defaults to Engine `GetDocList`; `--source qrs` uses the session's configured QRS access without opening an Engine socket. `masters` compares the QRS master inventory against QIX and refuses to write a file if they disagree.
- Disconnect affects all users of that named local connection.

### Hold at most one sign-in per host

- The broker, apply commands, and direct `browser_page`/`engine_session` calls all take the same local endpoint lease. A standalone call refuses before browser launch if the broker already owns that endpoint; it does not run through the broker.
- Engine handshakes do not retry automatically. A suspected session-limit refusal leaves `session-limit` visible on the broker and blocks a fresh sign-in to that endpoint in the same local runtime for five minutes — even after disconnect or under another connection name. That cooldown is not confirmation that Qlik freed an upstream slot.
- All qlix processes of one OS user on a host share the lease, sockets, cooldown, and sign-in log in `~/.local/state/qlix/run`. `TMPDIR`, `XDG_RUNTIME_DIR`, and `HOME` do not change it, so agents with sandboxed environments still coordinate. Set `QLIX_RUNTIME_DIR` only to move it, and then for every qlix process on that host.
- Manual browsers and other hosts do not share the lease; each host should hold at most one qlix sign-in against Qlik's per-user session limit.
- `qlix sign-ins [--minutes N]` lists recent sign-ins from this host's log and flags any without a confirmed logout, which may still hold a Qlik slot until the virtual-proxy inactivity timeout. It prints a table when stdout is a terminal and JSON when piped or with `--json`.

### Upgrade or move the runtime directory

This applies before upgrading from a build that stored broker state under `TMPDIR` or `XDG_RUNTIME_DIR`, and before changing `QLIX_RUNTIME_DIR`.

1. In each environment that started a broker, run `qlix disconnect --all` with the old CLI.
2. Verify no connections remain with that CLI, and let standalone applies finish.
3. Wait out any active cooldown before signing in again.

The new CLI cannot see old leases or cooldowns. Do not remove browser locks or retry an upstream slot refusal.

### Sign out of an attached browser

`qlix disconnect work --logout` ends the attached Rex browser's Qlik proxy session. It applies only to `terminal-browser` connections, cannot be combined with `--all`, and requests logout once after attempting to close the Engine socket. `proxy_logout_acknowledged: true` means Qlik returned HTTP 200 or 204; it does not prove a slot is already reusable. The browser tab stays open, and an existing cooldown remains in force. Plain `disconnect`, reconnect, and idle teardown do not sign out an attached tab.

Standalone applies attempt proxy logout before closing an authenticated browser on SIGTERM, SIGHUP, or Ctrl-C; `kill -9` bypasses cleanup.

## Read Engine metadata directly with a client certificate

For Qlik Sense Enterprise on Windows, install the `direct` extra (`qlix[direct]`) for headless QIX reads. Use the approved direct Engine hostname and port (normally 4747), not the browser proxy URL. Ask your administrator for the authorized Qlik user directory and user ID and a QMC platform-independent PEM export containing `root.pem`, `client.pem`, and `client_key.pem`.

```sh
qlix direct --engine-url wss://engine.example.com:4747 \
  --cert-dir "$HOME/.config/qlix/private/engine" \
  --user-directory CORP --user-id approved-job apps
```

Replace `apps` with `sheets --app UUID` or `fields --app UUID`.

- Direct mode verifies the Engine TLS certificate and hostname. It never uses an HTTP proxy, follows redirects, starts a browser, or falls back to SSO.
- It opens one socket per command and exposes only these read commands. It does not support QRS, writes, or named broker connections.
- The server still determines what the asserted Qlik identity can access. The certificate is not itself a read-only credential.
- It does not load PFX bundles or encrypted PEM keys; request a PEM export provisioned under your organization's secret-handling policy.

If the Engine hostname is not locally resolvable, pass `--connect-ip 192.0.2.10` with the IP your administrator supplied. Keep the approved hostname in `--engine-url`: the override changes only the TCP destination, not the TLS or WebSocket hostname, and does not change DNS or the system hosts file.

For repeated use, save a profile in `~/.config/qlix/config.toml` (or `$XDG_CONFIG_HOME/qlix/config.toml`):

```toml
[direct.work]
engine_url = "wss://engine.example.com:4747"
connect_ip = "192.0.2.10" # optional; omit to use DNS
cert_dir = "~/.config/qlix/private/engine"
user_directory = "CORP"
user_id = "approved-job"
```

Put `--profile work` before the command. List apps first, then copy an `id` from
the JSON output:

```sh
qlix direct --profile work apps
qlix direct --profile work apps "$APP_ID"
qlix direct --profile work sheets "$APP_ID"
qlix direct --profile work fields "$APP_ID"
```

With a UUID, `apps` filters the visible app list; it doesn't open the app or
fetch its sheets. In JSON mode, it returns an empty array if the app isn't visible.
`sheets` and `fields` require an app in direct mode. All three commands also
accept `--app UUID`, including on the SSO path.

These commands show a readable table in a terminal and JSON when piped or
redirected. Use `--json` to force JSON (including in scripts that run in a
terminal), or `--table` to force a table. On `apps`, `--match TEXT` filters by a case-insensitive literal name substring.
It works with either connection mode and never selects an app for you.

```sh
qlix direct --profile work apps --match sales --table
qlix direct --profile work sheets "$APP_ID" --table
```

If you know the exact title, you can skip copying the UUID:

```sh
qlix direct --profile work fields --app-name "Sales overview" --table
```

Name lookup is case-insensitive but requires exactly one visible match. It
works for `sheets` and `fields` in both connection modes. If the title is
missing or ambiguous, use `apps --match` and pass the UUID. Direct name lookup
uses a short app-list connection followed by the app connection; a UUID skips
the first connection.

A profile replaces all the connection flags; don't mix the two forms.
It stores only the path to the PEM export, never passwords or keys. Protect the
config against edits by other users so it cannot redirect your connection.

Keep the export out of Git and store the private key in a private directory on the Linux filesystem when using WSL. Direct mode is separate from the SSO broker; the existing `connect` and `--connection` workflow is unchanged. See [Qlik's direct connection documentation](https://help.qlik.com/en-US/sense-developer/May2025/Subsystems/EngineAPI/Content/Sense_EngineAPI/GettingStarted/connecting-to-engine-api.htm).

## Inspect apps without writes

- `qlix inventory --app UUID` reports what the app currently declares: sheets, master dimensions, master measures, and variable definitions, with `counts` and explicit unknowns. It reads QIX only, so it runs over a ready SSO broker or a direct certificate, and it names its own bounds under `scope` (`rowData`, `variableValues`, `objectProperties`, `engineMethods`). Definitions are reported verbatim and can contain sensitive literals. It does not replace `model` (tables, fields, associations) or `app export` (object properties).
- `inspect` captures app structure and master definitions, not data pages, in a new private directory: `app.json` (sheet snapshot), `library.json` (masters), and `state.json` (full generic-object inventory for repair tools). Treat definitions, field names, and embedded literals as sensitive.
- `script-hash` returns a SHA-256 digest, not live script contents.
- `qlix script check candidate.qvs` uses a transient Engine app; it does not reload, save, or open a persistent app. Use `--anchor-app UUID` if the proxy needs an app route and repeat `--seed-zero NAME` for parser defaults that a reload would otherwise assign. It reports a digest, an error count and available positions, not raw Engine diagnostics.
- [`qlix script reload-transient`](CLI.md#disposable-pinned-reload) runs an operator-pinned QA script in a disposable app on a separately opted-in broker.
- Broker requests are capped at 4 MiB including JSON encoding. The broker does not expose arbitrary RPC or export rows.
- Inspection commands never save or reload an app. Writes use separate guarded apply commands. A brokered apply requires a connection explicitly scoped for that write; standalone SSO applies do not use a broker.
- The low-level `qlix.engine.client` library exposes Engine session/RPC methods to Python callers; do not assume those methods are read-only.

### Choose a default connection once

`apps`, `sheets`, `fields`, `model` and `inventory` can use one saved choice instead of
repeating `direct --profile work` or `--connection NAME`:

```sh
qlix setup https://HOST/PROXY/hub/  # reuse a ready connection or attach through a browser
# Or choose an existing connection without signing in:
qlix setup --profile work
qlix setup --connection work
qlix apps --match sales --table
qlix sheets --app-name "Sales overview" --table
```

Setup stores only the chosen name in `$XDG_CONFIG_HOME/qlix/inventory.json`
(mode `0600`). URL setup prefers a matching ready connection, then terminal-browser, then Chrome with local remote debugging enabled; `--connection` and `--profile` do not connect. Neither form
copies certificates or changes deployment policy. An explicit `--connection NAME` or `--profile NAME` overrides
it, and a failure never falls back to another identity. With a PEM default,
`sheets` and `fields` need an app UUID or exact `--app-name`, and `--source qrs`
needs a broker. The same default covers the broker-only `use`, `inspect`,
`script-hash`, `masters`, `script check` and `script plan --app`, which refuse
under a PEM default instead of silently picking another broker. Without setup
these commands keep using the broker named by `QLIK_CONNECTION` (or `default`).
Deployment commands (`app`, `dsl`) are unaffected. `qlix setup --show` reports
the effective default and whether it came from setup, `QLIK_CONNECTION`, or the
built-in `default`; `qlix setup --clear` removes a saved default.

## Load scripts

### 0. Lint a script offline

Start with a local script. No Qlik connection or function catalogue is required:

```sh
qlix script lint candidate.qvs
```

Without a function catalogue, lint skips catalogue-based function name and
argument-count checks. It can still flag `Num#`, `Date#`, `Timestamp#`, or
`Time#` applied to a field that readable QVD metadata already types as numeric
or date. Use `--qvd-source 'lib://LIB/file.qvd=./file.qvd'` to bind a literal
library source to a local QVD, or bind it to a `qlix qvd schema` snapshot.
`status: ok` does not mean every source was verified: check `notes` for
unverified QVD sources, or use `--require-qvd-evidence` to make missing
evidence fail the check. Lint is static analysis, not an Engine syntax check
or a reload.

To add function name and argument-count checks, use an existing catalogue or
capture one with a ready Qlik connection. Only the capture step needs Qlik:

```sh
qlix ref sync --connection work -o qlix-functions.json   # once per Engine build
qlix ref fn 'Num#'                                       # signature, offline
qlix script lint candidate.qvs --ref qlix-functions.json
```

`ref sync` records the Engine's `EngineVersion` and `GetFunctions` answer
without opening an app. With the reference, lint warns about unrecognized
function names and checks argument counts for unambiguous signatures. See the
[CLI reference](CLI.md#check-a-load-script-against-the-installed-engine) for
catalogue and QVD evidence options.

`qlix mcp` exposes function lookup and offline lint, without the CLI's explicit QVD bindings, plus `script_check` and `qvd_schema`, to an MCP client over stdio; all four tools are read-only. `script_check` sends a script to an Engine only when the server was started with both `--connection NAME` and `--script-root DIR` and the file resolves inside that operator-selected root; read-only there means no save or reload, not that nothing is disclosed.

### 1. Report static dependencies offline

```sh
qlix script lineage examples/synthetic-smoke.qvs
```

The report lists every literal table label, QVD/file/SQL input, `STORE` output, `INCLUDE`, and `SET`/`LET` variable, with file and line. Literal `INCLUDE` paths are followed relative to the including file, and a missing or cyclic include is an `issues` entry that exits **2**. A variable or table that nothing in the analyzed files declares lands in `unresolved` and exits **0**, because modules often depend on an app-level prefix or an injected variable; pass `--strict` when the analyzed set is meant to be complete. `--no-follow-includes` analyzes one file only.

This is text analysis, not a QVS compiler: dynamic `$(...)` paths, macros and generated statements are reported as-is and not resolved, `CONNECT` details are redacted, and nothing here validates syntax, data, reload, or rendering.

### 2. Prepare a candidate offline

```sh
qlix script patch original.qvs --manifest changes.json --output candidate.qvs
```

The manifest has a `changes` array with `name`, `before`, and `after` strings. Each `before` must occur exactly once in the original; overlapping edits are refused. The command writes a new owner-only file and prints source and candidate hashes, not script contents. This prepares a candidate; it does not connect, validate, or deploy it.

### 3. Compare with the live script

```sh
qlix script plan candidate.qvs --connection work --app "$APP_ID" --output script-plan.json
```

The private plan binds the endpoint and app ID to the live and candidate SHA-256 digests. `noop` means the UTF-8 bytes match exactly; line-ending differences count as changes. By default the plan does not send the candidate to the Engine. To block review
on syntax errors, add `--check-syntax` with `--app` (SSO), or `--target` (PEM or SSO
with `read` and `script_syntax` policy grants): qlix checks the exact
candidate in a transient app before opening the persistent app for its hash.
A rejection exits **2** and writes no plan. An accepted plan records
`syntaxChecked: true`; apply still rechecks changed scripts. The plan never
reloads, saves, or authorizes deployment.

### 4. Review the text locally

```sh
qlix script diff before.qvs candidate.qvs --output review.diff
```

The diff is private and the JSON summary contains only hashes, a change flag, and the output path. Compare those hashes to the live plan before treating the diff as evidence for that plan.

### 5. Rehearse and apply

`qlix script apply candidate.qvs --review-plan script-plan.json` rehearses offline. Saving requires `--apply --confirm-plan HASH --base-url URL --artifacts-dir EXISTING_DIR`, an exact candidate and target match, a transient syntax check, and a fresh live script comparison. It backs up the old script privately, journals attempts, and reopens the app to verify the script after saving. It does **not** reload, verify the data model, or roll back automatically.

To reuse an existing sign-in, start the broker with `qlix connect NAME --url URL --script-write-app APP_UUID` and pass `--connection NAME` to `script apply`. The script permission is separate from frontend writes. The broker rechecks the exact candidate and reviewed target, then opens and closes each Engine socket in sequence under that one sign-in. Reconnect clears write scopes. This path is covered by fake Engine tests; do not treat it as live acceptance.

A busy broker rejects new apply requests without queuing them. If a reply is lost after the broker accepts a write, inspect the recovery artifacts and live state before retrying; a timeout does not roll back an apply. `qlix disconnect --all` reports brokers with an active guarded write in `busy` and still disconnects the other brokers.

## Frontend DSL

For a Git-tracked app with both a load script and native sheet definitions, see the [BI-as-code pilot](examples/BI-AS-CODE.md).

To reuse one broker sign-in for guarded frontend writes, start it with `qlix connect NAME --url URL --frontend-write-app APP_UUID` (plus browser backend options if needed). A reviewed plan that contains an explicit `retire` action also needs the separate `--frontend-retire-app APP_UUID` scope; a plan with both creates/updates and retirement needs both scopes on that app. Pass `--connection NAME` to `qlix dsl apply` along with all normal live-apply arguments, including `--base-url`, `--confirm-plan`, and `--artifacts-dir`. The broker independently verifies the endpoint, app, and reviewed plan before opening a fresh Engine socket in the existing browser. It then uses the normal live drift check and recovery journal. Reconnect clears the frontend write and retirement scopes. These options do not authorize script saves or reloads.

```sh
qlix dsl schema > frontend.schema.json
qlix dsl compile examples/synthetic-smoke.yaml --check
qlix dsl compile examples/synthetic-smoke.yaml > compiled.json
qlix dsl validate-fields spec.yaml inspection/app.json
qlix dsl validate-expressions spec.yaml --app "$APP_ID"
qlix dsl ui-manifest spec.yaml acceptance.yaml --app "$APP_ID" \
  --base-url https://qlik.example.com/proxy --output acceptance.json
qlix dsl plan spec.yaml --app "$APP_ID" --snapshot inspection/app.json \
  --library inspection/library.json > review.json
qlix dsl apply spec.yaml --app "$APP_ID" --snapshot inspection/app.json \
  --library inspection/library.json --review-plan review.json
```

`dsl compile --check examples/native-contract.yaml` checks both the authored YAML
and a subset of the generated native properties: sheet IDs/types and KPI/native
straight-table IDs, renderer mapping, dimensions, measures, sort order types,
and initial fetch window shapes. The compiler runs these checks regardless of
output mode, including through `app check`. See the
[contract scope and sources](docs/native-frontend-contract.md); passing is not
proof of Engine acceptance or browser rendering.

Since 0.3.4, `dsl compile --summary` prints a validated
sheet and object inventory and `--output PATH` writes JSON to a new private
file. The parent directory must exist. Existing paths, including source aliases,
are refused. These flags can be combined; use `--indent N` to change JSON
indentation. `--check` cannot be combined with `--summary` or `--output`.

Compilation, field auditing, UI manifest generation, planning, and apply preview are offline. `dsl plan` exits 2 when the plan has conflicts (the JSON is still printed); scripts should also check that the JSON status is `reviewable` before passing the plan to apply. `validate-expressions` uses the named broker for metadata-only checks of expressions, fields, variables, and bookmarks. Use `qlix dsl ui-schema` to export the acceptance suite schema. To run a compiled manifest, use `qlix dsl ui-run manifest.json --driver /path/to/trusted-driver.mjs --output report.json` (requires Node.js). See the [example driver for an already authenticated Chromium tab](docs/ui-driver-cdp.md).

The driver is executable local code, not a downloaded manifest dependency. It exports `async withTab({baseUrl, appId}, run)`, supplies an authenticated tab on the intended disposable app's sheet, awaits `run(tab)` once, and owns cleanup. The tab must expose `playwright`, `goto`, `reload`, `getAXState`, and `dev.logs` as used by the packaged runner. Keep driver stdout clear. The CLI writes a new private report and exits nonzero on assertion failure. It does not open a browser, start SSO, or manage Qlik slots on the driver's behalf; use a driver that reuses the authorized browser session. The Chromium driver is a repository example, not built into qlix. CI tests the adapter offline; the example guide records a separate live rehearsal on a disposable app.

### Retire a sheet explicitly

Sheet retirement is never inferred from absence. Remove the sheet from `sheets:` and list its pinned live ID under top-level `retire_sheets:` in the YAML. If a previously owned sheet is omitted without that directive, planning still reports a conflict and no write path reaches it. A retirement target must otherwise be absent from the desired specification and must be owned by the reviewed baseline.

The plan reports a `retire` action with the sheet's descendants to destroy, and blocks on owned-property drift in the sheet or any descendant, live children missing from or added outside the baseline, or live inbound references from objects outside the retiring subtree. Apply journals the full sheet and descendants, destroys them deepest-first with `DestroyObject`, verifies that only the reviewed subtree disappeared, saves, and writes a new baseline with `retire_sheets` cleared. It does not cascade to unowned objects or provide arbitrary object or master deletion. The inbound-reference check covers generic objects and masters only: bookmarks and variables are not scanned, so check for a bookmark saved on the sheet or a variable holding its ID before approving.

A retirement plan needs the separate `frontend_retire` policy capability. A plan that also creates or updates needs `frontend_apply` as well. A pure retirement plan does not require `frontend_apply`. The browser broker equivalent is `--frontend-retire-app APP_UUID`. A completed directive may remain in the YAML: once the sheet is absent and no longer owned, replanning is a no-op.

`dsl apply` defaults to an offline rehearsal against the exact reviewed plan. Only `--apply --confirm-plan HASH --base-url URL --artifacts-dir DIR` enables persistent writes. The endpoint must be the one reviewed by the operator: the plan binds the app ID, not the server. Without `--connection`, live apply opens its own browser session and requires the endpoint lease to be free. That session carries no retirement scope, so a plan with a `retire` action is refused there; use `--connection` with `--frontend-retire-app`, or `qlix app apply` with `frontend_retire`. With `--connection NAME`, it reuses a broker explicitly enabled for frontend writes to that app. Coordinate with other users before ending a shared connection; do not run duplicate sign-ins or concurrent writers. The runtime checks for live drift, journals before mutation, saves and verifies, and writes a new ownership baseline; it does not provide automatic rollback. Start on a disposable app.

The legacy `dsl apply` command uses browser authentication. For policy-scoped PEM apply, use the target-aware workflow below. API-key transports and administrative QRS lifecycle commands are not implemented. The Python-only `qlix.engine.reload.reload_open_document` configures and monitors a full reload on a caller-owned, dedicated Engine session; it does not save, cancel, or retry. It requires positive Engine success, terminal progress, and no reported reload or indexing errors. Qlik documents that `GetProgress(0)` provides reduced information, so missing terminal evidence fails closed. A reload can already have written shared outputs even if no app save occurs. The caller must handle authorization, backups, domain checks, recovery, and saving. The existing transient-only monitor remains separate and can request cancellation of its owned temporary reload.

### Scaffold tracked YAML from a saved export

`qlix app scaffold` generates starter sheet YAML for a **new app** from a saved
`qlix app export` artifact. Default output is not input to `qlix app adopt`: the compiler
assigns new object IDs and adoption requires exact live IDs and properties.
Review and compile the generated YAML before planning any deployment. To bring an
app qlix did not create under Git management, use `qlix app scaffold-sheet`
instead ([CLI guide](CLI.md#bring-existing-objects-under-git-management)).

```sh
qlix app export Qlikfile.toml --target prod --output "$WORK/frontend.json"
qlix app scaffold "$WORK/frontend.json" --output sheet.yaml
qlix dsl compile sheet.yaml --check
```

The command is offline: it reads only that local JSON file, and it never
connects, saves, reloads, or asks for credentials. It converts base sheets with
their cells, `bar`, `line`, `pie`, `kpi`, and `table` objects, chart dimensions
and measures, and plain master dimensions and measures. It always prints a JSON
report (`schemaVersion`, `appId`, `appTitle`, `counts`, `unsupported`,
`outputPath`); `--output` writes the YAML to a new private file and refuses an
existing path.

This conversion is **best effort, not lossless, and not a backup**. Logical DSL
keys replace the live object IDs, chart-level dimensions and measures become
master items, a number format without a preset falls back to `decimal`, and
layout is synthesized when the export has no consistent cell bounds. Anything
that cannot be converted faithfully — containers, master visualization
templates, calculated dimensions, variables, bookmarks, orphan objects, and
charts that reference an unconverted master item — is kept visible as a `TODO`
comment plus an entry in the report's `unsupported` array, with the object ID,
type, title, and reason. Nothing is silently dropped and no expression or master
reference is invented. A scaffold that would not compile is refused instead of
written.

For an app whose supported frontend already uses deterministic qlix IDs, use
`--existing-app LOGICAL_NAME` to recover an adoption candidate. This mode writes
only after the compiled IDs, ownership, and declared properties match the saved
export. Review it and run `app adopt` against the original app to check the live
state. Native IDs and unsupported frontend shapes are not recoverable in this mode.

### Audit an exported app without writes

`qlix app export` writes a private JSON artifact; `qlix app audit` reads one back
offline. No connection, policy, or credential is needed, and nothing in the app
is read again, changed, or saved.

```sh
umask 077
qlix app audit "$WORK/frontend.json"
```

The report separates three finding categories with stable IDs: master
dimensions and measures no exported object references, titles duplicated among
sheets or among master items, and references the export cannot resolve — a
`qLibraryId` the master library omits or lists under another kind, and a
literal or bracketed field name the exported model does not list. `counts`
totals each category, and `unknown` records what the artifact could not settle,
including an incomplete master inventory, a missing model field inventory, an
object with no exported properties, and a `masterobject` master visualization
whose hypercube keeps local template placeholders (`d1`, `m17`). Those
placeholders resolve inside the template rather than against the app-level
master lists, so they are exempt exactly as the export is; without that
exemption an ordinary published app reports false broken references.

Exit **0** when there are no findings, **2** when any finding is present, and
**1** for a missing, unreadable, or invalid export. **0** with a non-empty
`unknown` list is not a clean bill of health: the audit did not look at those
objects, and it only sees what the exporting identity could read. This is an
audit, not a repair or deletion workflow. Keep the report out of Git and do not
treat a finding, or its absence, as permission to destroy an object; explicit
sheet retirement is a separate reviewed action with its own capability, and a
successful `Destroy*` call is not proof of zero inbound references.

## Targets, policy, and read-only preflight

A tracked `Qlikfile.toml` pairs one load script with its sheet YAML per target. It carries intent only: a logical connection name and the tracked sources.

```toml
version = 1

[targets.smoke]
connection = "work"
script = "synthetic-smoke.qvs"
sheets = "bi-as-code.yaml"
```

`qlix app check Qlikfile.toml` validates every target offline and needs no credentials: files must exist inside the Qlikfile directory, the sheet YAML must compile, each tracked digest is reported, and every target's script gets a static lineage section in `lineage.<target>`. That section lists literal tables, QVD/file/SQL inputs, `STORE` outputs and `INCLUDE`s. A missing or cyclic literal include fails the check, because the tracked target cannot load as written, and so does an unterminated string, bracket or block comment, because it hides the rest of the script from analysis. Includes that resolve outside the Qlikfile directory are reported as `external` and are not read. Variables or tables that only the app-level prefix supplies are reported as unresolved references and never fail it. It deliberately does not claim Qlik script syntax, reload, or render acceptance.

The offline report also includes `qvdLineage`: `groups` of QVD `STORE` and
`FROM` references keyed by exact, case-sensitive `lib://` path and logical
connection, with the target, file, and line for each reference. A
`cross-target-candidate` has one producer target and at least one other
consumer target. `multiple-producer-targets`, `same-target-only`, and `unmatched`
are informational, not check failures. Dynamic, wildcard, and non-library QVD
paths are listed in `excluded`; scripts with missing or structurally failed
lineage are listed in `incompleteTargets` and do not contribute references.
This does not resolve library aliases, inspect files, evaluate script control
flow, or establish a safe reload order. `unmatched` means no counterpart was
found in the analyzed targets, not that a QVD is missing.
The `impact` summary lists direct downstream target candidates per producer.
It deduplicates targets, excludes self-reads and ignores assets with multiple
producer targets. Inspect `groups` for the underlying paths and source sites.

For a known path variable you can supply a scenario explicitly:

```sh
qlix app check Qlikfile.toml \
  --qvd-prefix 'producer.vMart=lib://Shared Data/marts/' \
  --qvd-prefix 'consumer.vMart=lib://Shared Data/marts/'
```

Each assumption applies to one exact target and variable, and expands only a
single leading `$(variable)` followed by a literal relative path. The report
records `assumedPrefixes` and the `originalPath` of each expanded reference.
This does not evaluate QVS assignments or change any other check. It cannot be
combined with `--target`.

`qlix app check Qlikfile.toml --target smoke` adds a live, read-only preflight. A trusted policy must first resolve the target: transport, endpoint, app UUID scope, and capabilities. The command refuses before connecting when the target is unknown, the requested connection or app is outside its scope, the read operation is not granted or supported, or the policy could be granted by the checkout.

- Policy lives in `$XDG_CONFIG_HOME/qlix/policy.toml`, or at the absolute path in `QLIX_POLICY_FILE` for CI. A policy inside the Qlikfile's directory or Git worktree is refused.
- SSO targets name an existing broker connection and its exact endpoint. The receiving broker re-checks that endpoint before opening an Engine session, so a reconnect between requests cannot redirect the check.
- Direct targets name a `[direct.NAME]` profile or carry inline `engine_url`/`cert_dir`/`user_directory`/`user_id`/`connect_ip` settings. Every direct operation — reads included — requires `root.pem`, `client.pem` and `client_key.pem` to exist outside the tracked directory and the checkout, and to be owner-writable only; a checkout cannot name its own credentials.
- Target-aware adapters implement `read`; the direct adapter also implements the guarded `script_save`, `reload`, `frontend_apply`, and separate `frontend_retire` workflows below. Grants are independent of adapter support. Start with `read` and grant additional operations only where intended. `app check` never saves, reloads, or otherwise mutates the app. Transport identifies how to connect, not what an identity may do: trusted policy limits `qlix`, and Qlik enforces its own permissions. The [backlog](BACKLOG.md#architectural-principles) describes how guarded writes will extend this boundary.

See [the example manifest](examples/Qlikfile.toml) and [example policy](examples/policy.example.toml).

The JSON report separates three buckets. Read them instead of inferring from the exit code alone:

- **passed** — a check that succeeded, such as a compiled sheet structure or a present bookmark.
- **failed** — a definite problem: tracked versus stored script drift, a missing bookmark, an expression syntax error or dangerous field reference, or an offline file/structure failure.
- **not_verified** — coverage that cannot be established read-only. Missing fields, variables, and bad-field expression findings land here under any script digest, because a matching stored script does not prove the last reload used it, and a differing script means a reload is pending. Script syntax, reload, and rendering also stay here.

Exit codes are locked for target-aware commands: `0` no definite failure or no-op, `2` check failure or drift, `1` runtime, policy, or usage error. `0` with `status: not_verified` means nothing failed but some checks did not run or could not verify the result; `status: passed` requires both the `failed` and `not_verified` lists to be empty. Out-of-scope access is therefore a `1`, never a `2`, and a usage error in `qlix app` exits `1` instead of argparse's default `2`. Legacy `script check`, `dsl validate-fields`, and `dsl validate-expressions` keep their current exit behaviour until they migrate to this contract.

### Plan and save a load script over PEM

Use a trusted direct target scoped to the intended app. Grant `read` to plan, and add `script_save` only if that app may be changed. Keep the referenced direct profile and PEM files outside the checkout. The script path must match the one in the target manifest.

```sh
qlix script plan examples/synthetic-smoke.qvs --qlikfile examples/Qlikfile.toml \
  --target smoke --output "$WORK/script-plan.json"
qlix script apply examples/synthetic-smoke.qvs --review-plan "$WORK/script-plan.json"
```

Only after reviewing the plan and authorizing the save, repeat the apply command with `--qlikfile examples/Qlikfile.toml --target smoke --apply --confirm-plan HASH --artifacts-dir "$WORK"`. This rechecks the grant, endpoint, app UUID, and live script hash; validates syntax in a transient app; and saves and verifies the reviewed script. It does **not** reload data, modify sheets, or retry an uncertain save. Keep recovery artifacts private. The guarded PEM script save and subsequent no-op script plan were verified on a disposable app using the synthetic fixture.

### Reload a saved script over PEM

First generate a fresh `script plan` for the same target. It must report `noop`; review the saved QVS and authorize the reload separately. The `reload` grant allows running that script and saving the resulting data model, not changing the script or sheets. A QVS reload can write external outputs before any app save, so review those effects first. Use an app with no competing writers.

```sh
qlix app reload examples/Qlikfile.toml --target smoke \
  --review-plan "$WORK/noop-script-plan.json" --confirm-plan HASH --artifacts-dir "$WORK"
```

This is a live command, not a preview. It checks the current script digest, waits for terminal reload evidence, checks declared fields and a changed reload time before saving, then verifies both after reopening. It journals attempted and acknowledged phases. It cannot roll back or automatically retry an uncertain reload or save. The guarded PEM reload and reopen check were also verified on a disposable app using the synthetic QVS fixture.

### Plan and apply sheets over PEM

Use `read` to capture a private frontend review after reload. It binds the app UUID, endpoint, saved-script digest, reload time, snapshots, and compiled plan. Keep the review outside Git: it can contain sensitive object definitions.

```sh
qlix app frontend-plan examples/Qlikfile.toml --target smoke --output "$WORK/frontend-review.json"
```

Inspect the `plan` and confirm only the intended actions. After approving that exact review, grant `frontend_apply` (or `frontend_retire` for a pure retirement plan; see [Retire a sheet explicitly](#retire-a-sheet-explicitly)) and run:

```sh
qlix app frontend-apply examples/Qlikfile.toml --target smoke \
  --review-plan "$WORK/frontend-review.json" --confirm-plan HASH --artifacts-dir "$WORK"
```

Use the outer `reviewHash`, not the nested `planHash`. The existing runtime rechecks live state, preserves unmanaged objects, and journals before writes. The command reopens the app and emits `baseline.json` only if a fresh plan is a no-op. Use that file with `frontend-plan --baseline` on the next run. This does not edit the load script, reload, or publish; verify the rendered KPI separately. On the disposable synthetic app, the PEM pilot saved one measure, one sheet, and one KPI; a fresh plan was a no-op, and the Engine returned the KPI value and formatted text `3`. Qlik Sense also displayed `3` in the browser at a usable viewport; a cramped split initially gave the chart body zero height.

### Plan the whole app without writes

```sh
qlix app plan examples/Qlikfile.toml --target smoke \
  --baseline "$WORK/baseline.json" --output "$WORK/app-plan.json"
```

Omit `--baseline` for a new managed frontend. The private plan binds the endpoint, app UUID, source digests, and observed state. It contains the script plan and, where possible, a frontend review. If the script differs, sheet review is deferred until the script has been saved and the resulting model inspected after an authorized reload. A matching saved script and reload timestamp do not prove which script produced the model; `no_changes_observed` means the script and frontend compare unchanged, not that reload provenance was verified. Missing declared fields or frontend conflicts are `blocked` (exit 2). The command uses only a read grant; possessing the outer plan hash does not authorize a write.

### Apply a combined plan one phase at a time

Create a private empty run directory outside Git (`RUN=$(mktemp -d)` with `umask 077`). For a QVS change, start with the reviewed `script` phase. Each invocation runs **one** phase and requires that phase's policy grant and the exact outer hash of its own `app plan` review:

```sh
qlix app apply examples/Qlikfile.toml --target smoke --phase script \
  --review-plan "$WORK/app-plan.json" --confirm-plan HASH --run-dir "$RUN"
```

1. After the script save is verified, produce a fresh plan. The saved script must compare `noop`. Review and authorize `--phase reload` separately, using the same run directory. QVS can write external outputs during reload.
2. After the reload is verified, produce another fresh plan and review its sheet changes. Use `--phase frontend` with that plan and the same run directory. It must reflect the reload recorded by this run. For a sheet-only change to the current model, start with `frontend` in a new run directory; it cannot change the script or reload.

Keep `run.json`, phase journals, and reviews private. Resume only from a **verified** phase; a run left `started` requires inspection and manual reconciliation, not a retry. There is no rollback or automatic continuation. The combined execution was also verified live on a disposable app: a comment-only script change, a separately approved reload, and a sheet title update. Replanning found no changes; the Engine still returned the synthetic KPI value `3`.

## Consumer cutover

`qlix` owns generic connection, Engine/QRS client, and frontend delivery code. Atom keeps deployment URLs and app bindings, QVS/DSL assets, and domain validation. Dotfiles keeps installation and shell/Rex wiring plus personal defaults, not a second broker. Dotfiles retired its implementation after a live two-terminal SSO and metadata smoke test; installation consumes a verified wheel. Atom installs a pinned qlix release and has retired its offline compiler, diff, inspection, schema and generic live-apply wrappers; its module-specific reload callers remain separate. Do not replace either with an absolute checkout path. See [the capability crosswalk](CAPABILITIES.md) for what has moved and how it compares with Qlik's tools, and [the cutover checklist](CUTOVER.md) for switching consumers.

## Provenance and release gate

- Connection broker and lifecycle test patterns: Dotfiles `bin/qlik` and `scripts/tests/qlik-cli.test.py` from the local worktree based on `8a15e10` (including uncommitted broker lifecycle changes).
- Engine client, browser auth, frontend DSL and examples: Project Atom `qlik/tools/`, `python/libs/core/qlik_frontend/`, and `qlik/specs/` at `96805840f` (local extraction). Domain-specific operations and production fixtures are not part of this package.
- License: [MIT](LICENSE), selected by the owner of the extracted code. `qlix` is an independent project, not an official Qlik product.
- Before a PyPI upload: verify the exact release artifacts, confirm package-name acceptance and branding, and get explicit release approval. Browser SSO and read-only inventory were smoke-tested on one client-managed deployment. The guarded PEM script save, reload, and frontend apply were also smoke-tested on a disposable synthetic app. See [RELEASE.md](RELEASE.md).
