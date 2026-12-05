# Acceptance fixture for `qlix app export`

Non-empty variable and bookmark inventories were verified separately on an unpublished synthetic app. The remaining check is whether export includes two independently known **published and community sheets**. Prefer an existing, authorized test app; do not create or publish sheets just for this check. Fixture creation, edits and publication need separate approval.

## Record expected visibility independently

Use a test app with one known base/published sheet and one community sheet that the export identity is authorized to see. Record the app UUID, the identity, and both distinct sheet IDs. Verify the sheet categories in Qlik independently; do not infer them from the export. An identity that cannot see the community sheet is a separate test case, not evidence that the object is missing from the app.

## Run the read-only check

Use a trusted local policy granting only `read` on this app UUID and a Qlikfile target named `fixture` targeting it. From the checkout, using the build under test:

```sh
umask 077
work=$(mktemp -d)
qlix app export Qlikfile.toml --target fixture --output "$work/frontend.json" &&
  python3 scripts/check-export-fixture.py "$work/frontend.json" \
    --app "$APP_ID" --published-sheet "$BASE_SHEET_ID" \
    --community-sheet "$COMMUNITY_SHEET_ID" --sheets-only
```

The verifier reports booleans for both sheet IDs, app binding, and scope. A pass establishes that this identity exported the **known fixture sheets**, not that all published/community objects are visible or that the exporter can classify sheets. The export must still report `publishedAndCommunityCoverage: not_verified`. Keep raw artifacts private; retain only the result and fixture scope as evidence.

To recheck the full synthetic fixture, use an authorized test app that also has a non-reserved `vQlxExportFixture` variable with definition `314159` and a synthetic bookmark whose ID is known independently. Export to a fresh path with `--include-variables --include-bookmarks` and pass `--bookmark "$BOOKMARK_ID"` to the verifier instead of `--sheets-only`. This is not required for the sheet-visibility check.
