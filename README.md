# qlix

A standalone CLI and Python library for the Qlik Sense Engine API (QIX), plus a declarative YAML DSL for frontend apps. It needs no Project Atom checkout, Dotfiles install, or organization-specific endpoint.

- **Read** apps, sheets, fields, script hashes, and app structure snapshots.
- **Compare and apply** load scripts and frontend specs against reviewed, hash-bound plans.
- **Connect** through browser SSO behind a proxy, or headless with a client certificate.

This is a private alpha. It has not been published to PyPI.

## Install

Requires Python 3.12+ on Unix.

```sh
uv build
uv tool install 'qlix[browser]' --find-links ./dist
uv tool run --from 'qlix[browser]' --find-links ./dist playwright install chromium
```

The `browser` extra is only needed for live commands. Chromium needs its platform libraries and a graphical display for interactive sign-in. The existing browser profile can be reused with `QLIK_HEADLESS=1` if sign-in does not require interaction.

## Connect through the proxy with browser SSO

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
- Use `--connection NAME` on inspection commands or set `QLIK_CONNECTION`. `use UUID --context NAME` remembers an app for `sheets` and `fields` for the lifetime of the broker.
- `apps` defaults to Engine `GetDocList`; `--source qrs` uses the session's configured QRS access without opening an Engine socket. `masters` compares the QRS master inventory against QIX and refuses to write a file if they disagree.
- Disconnect affects all users of that named local connection.

### Hold at most one sign-in per host

- The broker, apply commands, and direct `browser_page`/`engine_session` calls all take the same local endpoint lease. A standalone call refuses before browser launch if the broker already owns that endpoint; it does not run through the broker.
- Engine handshakes do not retry automatically. A suspected session-limit refusal leaves `session-limit` visible on the broker and blocks a fresh sign-in to that endpoint in the same local runtime for five minutes — even after disconnect or under another connection name. That cooldown is not confirmation that Qlik freed an upstream slot.
- All qlix processes of one OS user on a host share the lease, sockets, cooldown, and sign-in log in `~/.local/state/qlix/run`. `TMPDIR`, `XDG_RUNTIME_DIR`, and `HOME` do not change it, so agents with sandboxed environments still coordinate. Set `QLIX_RUNTIME_DIR` only to move it, and then for every qlix process on that host.
- Manual browsers and other hosts do not share the lease; each host should hold at most one qlix sign-in against Qlik's per-user session limit.
- `qlix sign-ins [--minutes N]` lists recent sign-ins from this host's log and flags any without a confirmed logout, which may still hold a Qlik slot until the virtual-proxy inactivity timeout.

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

Run `qlix direct --profile work apps`. A profile replaces all the connection flags; app and operation arguments still belong on the command line. The profile stores only the path to the PEM export, never passwords or keys. Protect the config against edits by other users so it cannot redirect your connection.

Keep the export out of Git and store the private key in a private directory on the Linux filesystem when using WSL. Direct mode is separate from the SSO broker; the existing `connect` and `--connection` workflow is unchanged. See [Qlik's direct connection documentation](https://help.qlik.com/en-US/sense-developer/May2025/Subsystems/EngineAPI/Content/Sense_EngineAPI/GettingStarted/connecting-to-engine-api.htm).

## Inspect apps without writes

- `inspect` captures app structure and master definitions, not data pages, in a new private directory. Treat definitions, field names, and embedded literals as sensitive.
- `script-hash` returns a SHA-256 digest, not live script contents.
- `qlix script check candidate.qvs` uses a transient Engine app; it does not reload, save, or open a persistent app. Use `--anchor-app UUID` if the proxy needs an app route and repeat `--seed-zero NAME` for parser defaults that a reload would otherwise assign. It reports a digest and error count, not raw Engine diagnostics.
- Broker requests are capped at 4 MiB including JSON encoding. The broker does not expose arbitrary RPC or export rows.
- Persistent writes are disabled unless a connection is explicitly scoped as described below.
- The low-level `qlix.engine.client` library exposes Engine session/RPC methods to Python callers; do not assume those methods are read-only.

## Load scripts

### 1. Prepare a candidate offline

```sh
qlix script patch original.qvs --manifest changes.json --output candidate.qvs
```

The manifest has a `changes` array with `name`, `before`, and `after` strings. Each `before` must occur exactly once in the original; overlapping edits are refused. The command writes a new owner-only file and prints source and candidate hashes, not script contents. This prepares a candidate; it does not connect, validate, or deploy it.

### 2. Compare with the live script

```sh
qlix script plan candidate.qvs --connection work --app "$APP_ID" --output script-plan.json
```

The private plan binds the endpoint and app ID to the live and candidate SHA-256 digests. `noop` means the UTF-8 bytes match exactly; line-ending differences count as changes. The plan does not check syntax, authorize deployment, reload, or save.

### 3. Review the text locally

```sh
qlix script diff before.qvs candidate.qvs --output review.diff
```

The diff is private and the JSON summary contains only hashes, a change flag, and the output path. Compare those hashes to the live plan before treating the diff as evidence for that plan.

### 4. Rehearse and apply

`qlix script apply candidate.qvs --review-plan script-plan.json` rehearses offline. Saving requires `--apply --confirm-plan HASH --base-url URL --artifacts-dir EXISTING_DIR`, an exact candidate and target match, a transient syntax check, and a fresh live script comparison. It backs up the old script privately, journals attempts, and reopens the app to verify the script after saving. It does **not** reload, verify the data model, or roll back automatically.

To reuse an existing sign-in, start the broker with `qlix connect NAME --url URL --script-write-app APP_UUID` and pass `--connection NAME` to `script apply`. The script permission is separate from frontend writes. The broker rechecks the exact candidate and reviewed target, then opens and closes each Engine socket in sequence under that one sign-in. Reconnect clears write scopes. This path is covered by fake Engine tests; do not treat it as live acceptance.

A busy broker rejects new apply requests without queuing them. If a reply is lost after the broker accepts a write, inspect the recovery artifacts and live state before retrying; a timeout does not roll back an apply. `qlix disconnect --all` reports brokers with an active guarded write in `busy` and still disconnects the other brokers.

## Frontend DSL

To reuse one broker sign-in for guarded frontend writes, start it with `qlix connect NAME --url URL --frontend-write-app APP_UUID` (plus browser backend options if needed). Pass `--connection NAME` to `qlix dsl apply` along with all normal live-apply arguments, including `--base-url`, `--confirm-plan`, and `--artifacts-dir`. The broker independently verifies the endpoint, app, and reviewed plan before opening a fresh Engine socket in the existing browser. It then uses the normal live drift check and recovery journal. Reconnect clears the write scope. This option does not authorize script saves or reloads.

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

Compilation, field auditing, UI manifest generation, planning, and apply preview are offline. `validate-expressions` uses the named broker for metadata-only checks of expressions, fields, variables, and bookmarks. Use `qlix dsl ui-schema` to export the acceptance suite schema. To run a compiled manifest, use `qlix dsl ui-run manifest.json --driver /path/to/trusted-driver.mjs --output report.json` (requires Node.js).

The driver is executable local code, not a downloaded manifest dependency. It exports `async withTab({baseUrl, appId}, run)`, supplies an authenticated tab on the intended disposable app's sheet, awaits `run(tab)` once, and owns cleanup. The tab must expose `playwright`, `goto`, `reload`, `getAXState`, and `dev.logs` as used by the packaged runner. Keep driver stdout clear. The CLI writes a new private report and exits nonzero on assertion failure. It does not open a browser, start SSO, or manage Qlik slots on the driver's behalf; use a driver that reuses the authorized browser session. This integration is tested offline, not live.

`dsl apply` defaults to an offline rehearsal against the exact reviewed plan. Only `--apply --confirm-plan HASH --base-url URL --artifacts-dir DIR` enables persistent writes. The endpoint must be the one reviewed by the operator: the plan binds the app ID, not the server. Without `--connection`, live apply opens its own browser session and requires the endpoint lease to be free. With `--connection NAME`, it reuses a broker explicitly enabled for frontend writes to that app. Coordinate with other users before ending a shared connection; do not run duplicate sign-ins or concurrent writers. The runtime checks for live drift, journals before mutation, saves and verifies, and writes a new ownership baseline; it does not provide automatic rollback. Start on a disposable app.

Direct certificate/API-key transports and administrative QRS lifecycle commands are not implemented outside the read-only `qlix direct` mode described above. The Python-only `qlix.engine.reload.reload_open_document` configures and monitors a full reload on a caller-owned, dedicated Engine session; it does not save, cancel, or retry. It requires positive Engine success, terminal progress, and no reported reload or indexing errors. Qlik documents that `GetProgress(0)` provides reduced information, so missing terminal evidence fails closed. A reload can already have written shared outputs even if no app save occurs. The caller must handle authorization, backups, domain checks, recovery, and saving. The existing transient-only monitor remains separate and can request cancellation of its owned temporary reload.

## Consumer cutover

`qlix` owns generic connection, Engine/QRS client, and frontend delivery code. Atom keeps deployment URLs and app bindings, QVS/DSL assets, and domain validation. Dotfiles keeps installation and shell/Rex wiring plus personal defaults, not a second broker. Dotfiles retired its implementation after a live two-terminal SSO and metadata smoke test; installation consumes a verified wheel. Atom still has its original implementation until a pinned build is available for reproducible installation and its caller migration is complete. Do not replace either with an absolute checkout path. See [the capability crosswalk](CAPABILITIES.md) for what has moved and how it compares with Qlik's tools, and [the cutover checklist](CUTOVER.md) for switching consumers.

## Provenance and release gate

- Connection broker and lifecycle test patterns: Dotfiles `bin/qlik` and `scripts/tests/qlik-cli.test.py` from the local worktree based on `8a15e10` (including uncommitted broker lifecycle changes).
- Engine client, browser auth, frontend DSL and examples: Project Atom `qlik/tools/`, `python/libs/core/qlik_frontend/`, and `qlik/specs/` at `96805840f` (local extraction). Domain-specific operations and production fixtures are not part of this package.
- License: [MIT](LICENSE), selected by the owner of the extracted code. `qlix` is an independent project, not an official Qlik product.
- Before a PyPI upload: verify the exact release artifacts, confirm package-name acceptance and branding, and get explicit release approval. Browser SSO and read-only inventory were smoke-tested on one client-managed deployment; live writes were not tested. See [RELEASE.md](RELEASE.md).
