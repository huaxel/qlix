# Design: policy-bound browser SSO app reads

**Implemented and rehearsed on one disposable app.** The target-aware browser
path supports `app check --target`, default `app export`, and `app adopt`.
Export and adoption also passed broker subprocess tests against a fake Engine.
Adoption compares
inside the broker and returns only the report and, on a full match, the projected
ownership baseline. Both replies are capped at 16 MiB. Export inventory opt-ins
still use direct PEM. Legacy `inspect` and browser `dsl apply` are not substitutes
for manifest-policy enforcement.

## Read path

1. Resolve the manifest target through trusted policy before transport work.
   Require `read`, one explicit resolved app UUID and the configured named
   broker and canonical endpoint. A checkout cannot grant scope. Distinguish
   policy refusal from an unsupported operation; never fall back to PEM.
2. Reuse the target-aware read adapter. Verify readiness and endpoint using
   broker status. At dispatch, the receiving broker independently checks the
   expected endpoint again and requires the explicit UUID rather than using a
   remembered app. Bind the response to the requested endpoint and UUID; reject
   inconsistent replies. The broker supplies the signed-in identity; its Hub
   readiness is not proof of Engine access or of a particular username.
3. Use narrow read-only export and adoption operations, not a document handle
   or generic RPC. Do not pipe the legacy `inspect` reply through: it includes raw state.
   Reuse capture/validation and project only the data the command needs before
   sending a reply. Export must drop bookmark/snapshot objects and leave off
   data rows and script text. Initially refuse the two export inventory opt-ins
   over SSO before broker dispatch. Use a documented response-size limit or
   bounded transfer; on incomplete replies, fail without writing an artifact.
4. Reuse the existing export schema, visibility limits, and exact-match
   adoption comparator. Adoption writes a baseline only on a full match and
   never changes Qlik. Keep exclusive private artifact writes; on timeout,
   inconsistent or oversized replies, and comparison failures, do not write
   partial artifacts. Do not include raw replies in public errors.

## Proof before release

- Compare both transports' policy decisions and equivalent artifact content;
  distinguish endpoint metadata from frontend parity. Test denied grants and
  scope before dispatch, and broker readiness, endpoint rebinding, implicit
  app refusal and wrong reply identity before an Engine open or artifact write
  as applicable. Exercise the receiving handler, not just a mocked client.
- Assert no Engine mutation, raw state or saved selections in the browser read
  path. Cover invalid/oversized replies, private exclusive output, and
  adoption match vs mismatch. Verify current PEM flags and legacy broker
  workflows remain unchanged.
- From the packaged CLI, rehearse SSO preflight, export and adoption on one
  authorized disposable app. Compare matched and changed specs; document the
  visibility actually observed. Do not claim community coverage from this run.

## Live rehearsal result

The checked candidate wheel on 2026-12-06 ran all three reads through one
browser-SSO broker on the disposable synthetic acceptance app (`cbc3742f-…`).
The trusted fixture policy granted only `read` for that app. Preflight found a
matching script digest, 8 passed checks, no failures and 2 `not_verified` checks
(script syntax and rendering). Default export returned one sheet and one master item
with no ownership conflicts. Adoption matched all three declared objects and
wrote a private baseline. Changing only the title in a local YAML copy returned
exit 2 and created no baseline. The original preflight report and export were
byte-identical before and after. No app was changed, reloaded or published.
Community-sheet visibility was not tested.

## Later: frontend-only SSO writes

Require both a trusted policy `frontend_apply` grant for that endpoint/UUID
and the broker's existing app-scoped write permission; a plan containing an
explicit `retire` action instead requires the separate `frontend_retire` grant
(and both grants when a plan also creates or updates). Preserve exact reviewed
hashes, stale-plan refusal, journaling and explicit phase approval; keep script
save/reload unsupported on this target-aware adapter. Do not ship write parity
without a separate disposable apply-and-restore and a test for unknown outcomes.
