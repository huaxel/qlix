# Acceptance fixture for `qlix app export`

The first disposable-app smoke passed but had no variables or bookmarks. Use a separate, authorized synthetic fixture to test **non-empty inventories** and known sheet visibility. Do not publish an app or a sheet to a shared space just to run this check. Fixture creation, edits and publication are separate from the read-only export and need separate approval.

## Record expected visibility independently

In a test space or stream, use an app with:

- one known base/published sheet and one known approved-to-be-visible community sheet, with distinct IDs recorded from Qlik;
- a non-reserved variable named `vQlxExportFixture`, with exact definition `314159`;
- one bookmark with its ID recorded independently. Use synthetic data for any saved selection.

Record the physical app UUID and the identity that can see both sheets and the bookmark. Verify the sheet categories in Qlik independently; do not infer them from the export. An identity that cannot see the community sheet is a separate test case, not evidence that the object is missing from the app.

## Run the read-only check

Use a trusted local policy granting only `read` on this app UUID and a Qlikfile target named `fixture` targeting it. From the checkout, using the build under test:

```sh
umask 077
work=$(mktemp -d)
qlix app export Qlikfile.toml --target fixture --output "$work/frontend.json" \
  --include-variables --include-bookmarks
python3 scripts/check-export-fixture.py "$work/frontend.json" \
  --app "$APP_ID" --published-sheet "$BASE_SHEET_ID" \
  --community-sheet "$COMMUNITY_SHEET_ID" --bookmark "$BOOKMARK_ID"
```

The verifier reports booleans only. A pass establishes that this identity exported the **known fixture objects**, not that all published/community objects are visible or that the exporter can classify sheets. The export should still report `publishedAndCommunityCoverage: not_verified`. Keep raw artifacts private; retain only the result and fixture scope as evidence.
