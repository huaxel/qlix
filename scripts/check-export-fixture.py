"""Check a private Qlik export against independently recorded fixture IDs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import UUID


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--app", required=True, type=UUID)
    parser.add_argument("--published-sheet", required=True)
    parser.add_argument("--community-sheet", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--bookmark", help="Check the full synthetic fixture, including this bookmark"
    )
    mode.add_argument(
        "--sheets-only", action="store_true", help="Check a default export without opt-in metadata"
    )
    args = parser.parse_args()
    if args.published_sheet == args.community_sheet:
        parser.error("The two fixture sheet IDs must be different.")

    try:
        bundle = json.loads(args.export.read_bytes())
        snapshot = bundle["snapshot"]
        scope = bundle["scope"]
        app = str(args.app)
        sheets = {sheet["id"] for sheet in snapshot["sheets"]}
        omitted = scope["omitted"]
        checks = {
            "format": bundle["kind"] == "qlix/frontend-export" and bundle["schemaVersion"] == 1,
            "app_binding": all(
                str(UUID(part["appId"])) == app
                for part in (bundle["target"], snapshot, bundle["library"])
            ),
            "published_fixture_visible": args.published_sheet in sheets,
            "community_fixture_visible": args.community_sheet in sheets,
            "coverage_not_claimed": scope["publishedAndCommunityCoverage"] == "not_verified",
        }
        if args.sheets_only:
            checks["opt_in_metadata_omitted"] = all(
                key in omitted and key not in bundle for key in ("variables", "bookmarks")
            )
        else:
            variables = bundle["variables"]
            bookmarks = bundle["bookmarks"]
            checks.update(
                variable_definition=[
                    row["definition"] for row in variables if row["name"] == "vQlxExportFixture"
                ]
                == ["314159"],
                bookmark_visible=any(row["id"] == args.bookmark for row in bookmarks),
                bookmark_metadata_only=(
                    "bookmarkSelections" in omitted
                    and all(set(row) == {"id", "title"} for row in bookmarks)
                ),
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print(json.dumps({"error": "Invalid or incomplete export fixture artifact."}))
        return 1
    print(json.dumps(checks, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
