"""CLI arguments and local app filtering shared by the read-only commands."""

from argparse import ArgumentParser, ArgumentTypeError, Namespace
from typing import Any
from uuid import UUID

from .progress import PROGRESS_MODES
from .terminal import terminal_text

INVENTORY_HELP = {
    "apps": "List visible apps, optionally filtered by UUID",
    "sheets": "List sheets in an app",
    "fields": "List field names in an app",
}


def _nonempty_name(value: str) -> str:
    if not value.strip():
        raise ArgumentTypeError("app name must not be blank")
    return value


def add_app_selector(
    parser: ArgumentParser, *, required: bool = False, allow_name: bool = False
) -> None:
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("app_uuid", nargs="?", type=UUID, metavar="APP_UUID", help="app UUID")
    group.add_argument("--app", type=UUID, metavar="APP_UUID", help="app UUID (named option)")
    if allow_name:
        group.add_argument(
            "--app-name",
            type=_nonempty_name,
            metavar="NAME",
            help="exact visible app name (case-insensitive; must be unique)",
        )


def selected_app(args: Namespace) -> UUID | None:
    return getattr(args, "app", None) or getattr(args, "app_uuid", None)


def add_inventory_options(parser: ArgumentParser, command: str) -> None:
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--table", action="store_true", help="force a readable table")
    output.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    parser.add_argument(
        "--progress",
        choices=PROGRESS_MODES,
        help="slow-read feedback on stderr: auto (interactive), plain (also in logs), or never; overrides QLIX_PROGRESS",
    )
    cache_group = parser.add_mutually_exclusive_group()
    cache_group.add_argument(
        "--cache-ttl",
        type=float,
        default=None,
        metavar="SECONDS",
        help="reuse private local metadata cache up to SECONDS old (overrides QLIX_CACHE_TTL; default: 0)",
    )
    cache_group.add_argument(
        "--no-cache",
        action="store_true",
        help="bypass local metadata cache even when QLIX_CACHE_TTL is set",
    )
    if command == "apps":
        parser.add_argument(
            "--match", metavar="TEXT", help="filter by a case-insensitive name substring"
        )


def filter_apps(
    rows: list[dict[str, Any]], app: UUID | None, match: str | None = None
) -> list[dict[str, Any]]:
    app_id = str(app) if app is not None else None
    needle = match.casefold() if match is not None else None
    return [
        row
        for row in rows
        if (app_id is None or str(row.get("id", "")).casefold() == app_id)
        and (needle is None or needle in str(row.get("name") or "").casefold())
    ]


def exact_app_id(rows: list[dict[str, Any]], name: str) -> UUID:
    needle = name.casefold()
    matches = [row for row in rows if str(row.get("name") or "").casefold() == needle]
    if not matches:
        raise ValueError("No visible app has that exact name. Use apps --match to find its UUID.")
    if len(matches) != 1:
        raise ValueError(
            "More than one visible app has that name. Use apps --match and pass a UUID."
        )
    app_id = matches[0].get("id")
    if isinstance(app_id, str):
        try:
            return UUID(app_id)
        except ValueError:
            pass
    raise ValueError("The matching app did not return a valid UUID.")


def _cell(value: Any) -> str:
    return terminal_text("" if value is None else str(value))


def inventory_table(command: str, rows: list[Any]) -> str:
    if command == "fields":
        return "\n".join(("FIELD", *map(_cell, rows)))
    label, key = ("APP", "name") if command == "apps" else ("SHEET", "title")
    cells = [("ID", label), *((_cell(row["id"]), _cell(row.get(key))) for row in rows)]
    width = max(len(item_id) for item_id, _ in cells)
    return "\n".join(f"{item_id:<{width}}  {name}".rstrip() for item_id, name in cells)
