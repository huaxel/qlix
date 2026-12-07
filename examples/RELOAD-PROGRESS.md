# Disposable persistent reload-progress acceptance

The Python helper `qlix.engine.reload.reload_open_document` is used by the
manifest reload workflow. The steps below describe how to test the helper
directly for a custom caller, which owns its own save and readiness policy.
Obtain explicit approval for script save, reload, and any later save or
restoration. Use a disposable app with a known UUID, synthetic sources, and
no `STORE`, shared outputs, reload tasks, or competing operators. Back up the
original script and record its digest and the app's reload state privately.

1. Save a reviewed synthetic script through the guarded script-only workflow
   and verify its digest by reopening the app. Make the expected synthetic
   fields explicit. Do not reuse the script-save approval for reload.
2. Under the approved reload scope, open that UUID in a dedicated Engine
   session. Invoke the helper once. `GetProgress(0)` is not request-ID scoped;
   don't share the session with another reload, save, or progress reader.
   Record sanitized `(finished, error_count)` observations and the helper
   outcome, not raw Engine logs, script text, or credentials.
3. Require a successful helper return and a final `(True, 0)`: `DoReloadEx`
   success alone is not enough. Confirm no earlier errors, indexing failure,
   or memory failure. Assert the expected fields/readiness on the open app.
   The helper does not save. Save only if separately approved and after the
   caller's checks; if saved, reopen and verify persistence before claiming it.
4. If progress is missing, malformed or nonterminal, or the connection is
   lost, stop. Do not save or retry. Inspect server status and any outputs
   independently. A local timeout does not cancel server work; even without
   an app save, scripts containing `STORE` can have side effects. Keep the
   journal and use a separately reviewed recovery procedure if needed.

Record the wheel revision, app scope, checkpoints and outcome outside Git.
This fixture does not establish readiness or save ordering for any Atom module.

## Live evidence through `app apply`

In the [synthetic Atom PRI rehearsal](../docs/ui-driver-cdp.md#live-consumer-rehearsal),
the published qlix 0.5.0 wheel's receipt-bound reload phase returned `verified`
and `saved: true`. That phase calls `reload_open_document` before saving. The
helper only returns after successful `DoReloadEx`, terminal `GetProgress(0)`
and no reported progress errors. The manifest phase then checked the fixture's
fields and verified script, reload time, and fields after reopening the app.
The CLI did not expose a sanitized progress timeline; terminal success follows
from the executed success checks, not a separately captured RPC trace. This
verifies the manifest caller, not Atom's module-specific reload integration.
