# Disposable persistent reload-progress acceptance

This is a runbook, not evidence of a live pass. The Python helper
`qlix.engine.reload.reload_open_document` is not the manifest reload workflow.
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
