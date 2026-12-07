# Run browser acceptance with a dedicated Chromium tab

The [example CDP driver](../examples/ui-driver-cdp.mjs) connects the packaged
runner to one already authenticated tab. It does not launch a browser, sign in,
copy credentials, or open the Hub to look for apps. Use a dedicated test tab
and an authorized disposable app. CDP can control the browser: keep the port
bound to loopback, don't forward it, and don't share the configuration.

1. Open a sheet in analysis mode in the authorized app and confirm that it
   actually renders in the tab. Use a desktop-sized CSS viewport; a cramped
   pane or high zoom can leave chart bodies with zero height. The driver does
   not override viewport or zoom. For terminal-browser in Rex,
   `terminal-browser ls --all --json` exposes the browser's `cdpPort` and the
   selected tab's `targetId`. Use the intended dedicated pane and tab, not
   whichever happens to be active.
2. In a private directory outside the checkout (`umask 077; WORK=$(mktemp -d)`),
   save `cdp.json` with these four fields, replacing every example value. The
   app and proxy must exactly match the manifest; the port must be local.

   ```json
   {
     "baseUrl": "https://example.invalid/proxy",
     "appId": "00000000-0000-0000-0000-000000000001",
     "cdpPort": 9222,
     "targetId": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
   }
   ```

3. Compile the UI manifest as usual, then use an absolute path to a vetted
   local Playwright JS module compatible with the browser. The browser extra
   already includes one through the Python Playwright distribution. From this
   checkout, for example:

   ```sh
   export QLIX_CDP_CONFIG="$WORK/cdp.json"
   QLIX_PLAYWRIGHT_MODULE=$(uv run --locked --extra browser python -c \
     'import pathlib, playwright; print(pathlib.Path(playwright.__file__).parent / "driver/package/index.js")')
   export QLIX_PLAYWRIGHT_MODULE
   qlix dsl ui-run "$WORK/ui.json" --driver examples/ui-driver-cdp.mjs \
     --output "$WORK/report.json"
   ```

The driver requires a plain analysis URL in the configured app (no query or
fragment, and a sheet ID starting with a letter or underscore, as required by
the runner). Its `withTab` adapter checks direct navigation and browser refresh
against that scope. A suite can still click Qlik controls and change selection state:
review its actions and cleanup before running it. This example does not grant
Qlik access or sandbox the browser; it relies on a trusted driver, reviewed
suite and tab used exclusively for this task. It collects timestamps of
page/console errors without collecting their messages. On completion it removes
its listeners and disconnects Playwright, leaving the tab available (verified
with the Playwright module bundled by `qlix` 0.5.0's browser dependency).
The runner's observation hook waits for rendering; it does not collect an
accessibility tree.

A report proves only the assertions that ran. A `destination_readiness` failure
can be a viewport issue; check the dedicated tab before retrying. Do not retry
a session-limit refusal. Keep the report and configuration private.

## Live consumer rehearsal

On 2026-12-07, qlix 0.5.0 and this driver ran Project Atom's tracked synthetic
PRI apartment-review suite on a fresh, authorized disposable app. The guarded
script save, first reload and frontend apply verified before the browser run.
At a 1024 × 700 CSS viewport, the suite verified three KPI values, the synthetic
label `DEMO-A`, two table headers, and cleanup after a browser refresh. The
private plan was byte-identical before and after the browser run, with all 19
managed items unchanged. The viewport was prepared separately on the dedicated
tab. No existing app, production data, or app publication was involved. This
is not live acceptance of the production PRI dashboard.
