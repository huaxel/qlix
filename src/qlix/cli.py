"""Manage local Qlik SSO connections, inspect apps, and compile frontend specs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import Any, Never
from uuid import UUID

from . import broker_cli
from .completion import SCRIPTS
from .exit_codes import EXIT_CHECK_FAILED, EXIT_ERROR
from .inventory_cli import (
    INVENTORY_HELP,
    add_app_selector,
    add_inventory_options,
    exact_app_id,
    filter_apps,
    inventory_table,
    selected_app,
)
from .progress import PROGRESS_MODES, Progress


class _VersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> Never:
        from . import __version__

        print(__version__)
        raise SystemExit(0)


COMMAND_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Connect",
        ("connect", "reconnect", "connections", "sign-ins", "disconnect", "setup", "direct"),
    ),
    (
        "Read app metadata",
        (
            "apps",
            "sheets",
            "fields",
            "use",
            "model",
            "inventory",
            "inspect",
            "script-hash",
            "masters",
        ),
    ),
    ("Start, author and deliver", ("init", "app", "dsl", "script")),
    ("Offline helpers", ("ref", "qvd", "mcp", "skill", "completion", "cache")),
)

_FALLBACK_HELP_WIDTH = 80


def _help_width() -> int:
    """Match argparse: terminal width minus two.

    The import is local and costs nothing at runtime because argparse has already
    loaded shutil; keeping it out of the module header keeps --version unchanged.
    """
    from shutil import get_terminal_size

    columns = get_terminal_size((_FALLBACK_HELP_WIDTH, 24)).columns
    return max(columns - 2, 1)


def _wrap_words(text: str, width: int) -> list[str]:
    """Greedy wrap. Hand-rolled because importing textwrap costs ~18ms on the --help path."""
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        if len(current) + 1 + len(word) <= width:
            current = f"{current} {word}"
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _grouped_help(text: str, short: dict[str, str]) -> str:
    """Replace argparse's flat COMMAND list with task sections; keep everything else."""
    start = text.find("positional arguments:\n")
    if start == -1:
        return text
    end = text.find("\noptions:\n", start)
    if end == -1:
        return text
    limit = _help_width()
    listed = {name for _, members in COMMAND_SECTIONS for name in members}
    sections = (*COMMAND_SECTIONS, ("Other commands", tuple(n for n in short if n not in listed)))
    width = max((len(name) for name in short), default=0)
    blocks: list[str] = []
    for title, members in sections:
        present = [name for name in members if name in short]
        if not present:
            continue
        lines = [f"{title}:"]
        for name in present:
            prefix = f"  {name:<{width}}  "
            chunks = _wrap_words(short[name], max(limit - len(prefix), 1))
            lines.append(prefix + chunks[0])
            lines.extend(" " * len(prefix) + chunk for chunk in chunks[1:])
        blocks.append("\n".join(lines))
    return text[:start] + "\n\n".join(blocks) + "\n" + text[end:]


class _RootParser(argparse.ArgumentParser):
    command_choices: dict[str, argparse.ArgumentParser]

    def format_help(self) -> str:
        text = super().format_help()
        subparsers = next(
            (action for action in self._actions if isinstance(action, argparse._SubParsersAction)),
            None,
        )
        if subparsers is None:
            return text
        short = {
            action.dest: action.help or "" for action in getattr(subparsers, "_choices_actions", ())
        }
        return _grouped_help(text, short)


def _parser() -> _RootParser:
    parser = _RootParser(
        prog="qlix",
        description="Inspect Qlik Sense apps and manage QVS and sheet YAML from Git.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Start here:\n"
            "  qlix init [DIR]                  start a local Qlik project\n"
            "  qlix setup                       pick the default connection (once)\n"
            "  qlix app check Qlikfile.toml     check a Qlikfile target offline\n"
            "  qlix dsl compile SHEET --check   check one sheet YAML offline\n"
            "  qlix connect --help              browser SSO\n"
            "  qlix direct --help               PEM metadata\n\n"
            "Run qlix COMMAND --help for options and examples."
        ),
    )
    parser.add_argument(
        "--version", action=_VersionAction, nargs=0, help="show the installed version and exit"
    )
    commands = parser.add_subparsers(
        dest="op", metavar="COMMAND", required=True, parser_class=argparse.ArgumentParser
    )
    init = commands.add_parser(
        "init",
        help="start a local Qlik project (offline)",
        description=(
            "Create Qlikfile.toml, load.qvs and sheets.yaml with synthetic starter data. "
            "Refuses to overwrite existing files; does not initialize Git or contact Qlik."
        ),
        epilog="Then run qlix app check from the project directory (offline).",
    )
    init.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=Path("."),
        metavar="DIR",
        help="project directory (default: current directory)",
    )
    init.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    broker_cli.add_commands(commands)
    setup = commands.add_parser(
        "setup",
        help="choose the default connection for read-only commands",
        description=(
            "Paste your Qlik HTTPS URL to reuse an existing session without launching Playwright "
            "(checks ready qlix connections, terminal-browser tabs, and "
            "Chrome remote debugging in order). Pass --backend to choose one explicitly. "
            "--profile and --connection only save a preference. --show reports its source; "
            "--clear removes a saved default."
        ),
    )
    setup_choice = setup.add_mutually_exclusive_group()
    setup_choice.add_argument(
        "url",
        nargs="?",
        metavar="URL",
        help="Qlik server or Hub URL of an existing session",
    )
    setup_choice.add_argument("--profile", help="existing PEM profile name")
    setup_choice.add_argument("--connection", help="browser SSO broker name")
    setup_choice.add_argument(
        "--show", action="store_true", help="print the effective default and its source"
    )
    setup_choice.add_argument(
        "--clear", action="store_true", help="remove the saved default connection"
    )
    setup.add_argument(
        "--backend",
        choices=broker_cli.BACKENDS,
        default=None,
        help="explicit browser backend when setting up a URL",
    )
    setup.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    commands.add_parser("skill", help="print this build's bundled agent guide (offline)")
    completion = commands.add_parser("completion", help="print offline shell completion setup")
    completion.add_argument("shell", choices=SCRIPTS)
    cache = commands.add_parser(
        "cache",
        help="inspect or clear the private local metadata cache (offline)",
    )
    cache_ops = cache.add_subparsers(dest="cache_op", required=True)
    cache_status = cache_ops.add_parser("status", help="show cache location, size, and default TTL")
    cache_status.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    cache_clean = cache_ops.add_parser("clean", help="delete all cached metadata entries")
    cache_clean.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    cache_prune = cache_ops.add_parser("prune", help="delete expired or unreadable cache entries")
    cache_prune.add_argument(
        "--max-age",
        type=float,
        default=86400.0,
        metavar="SECONDS",
        help="remove entries older than SECONDS (default: 86400)",
    )
    cache_prune.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    direct = commands.add_parser(
        "direct",
        help="read Engine metadata using a PEM client certificate",
        description="Read Engine metadata using a PEM certificate. Put connection flags before the command.",
        epilog="Examples: qlix direct --profile work apps; qlix direct --profile work sheets APP_UUID",
    )
    direct.add_argument(
        "--profile", help="named connection in config.toml, instead of individual connection flags"
    )
    direct.add_argument("--engine-url", help="direct wss://HOST:PORT endpoint")
    direct.add_argument(
        "--connect-ip", help="TCP destination IP; keep the engine URL hostname for TLS"
    )
    direct.add_argument("--cert-dir", type=Path, help="directory with the QMC PEM export")
    direct.add_argument("--user-directory")
    direct.add_argument("--user-id")
    direct_ops = direct.add_subparsers(dest="direct_op", required=True)
    for name, summary in INVENTORY_HELP.items():
        requires_app = name != "apps"
        description = summary + (
            ". Supply APP_UUID, --app APP_UUID, or --app-name NAME." if requires_app else "."
        )
        command = direct_ops.add_parser(name, help=summary, description=description)
        add_app_selector(command, required=requires_app, allow_name=requires_app)
        add_inventory_options(command, name)
    for name, summary in (
        ("inspect", "capture a private frontend snapshot through a browser broker"),
        ("script-hash", "read the live load-script digest through a browser broker"),
        ("masters", "capture master items through a browser broker"),
    ):
        live = commands.add_parser(name, help=summary)
        live.add_argument("--app", type=UUID, required=True)
        live.add_argument(
            "--connection", help="SSO broker name (overrides the saved default connection)"
        )
        if name == "inspect":
            live.add_argument("--output-dir", type=Path, required=True)
        if name == "masters":
            live.add_argument("--output", type=Path, required=True)

    model = commands.add_parser(
        "model",
        help="report the observed app model (metadata only)",
        description=(
            "Read table membership and the associations the Engine reports, without "
            "reading rows. Use --connection for an SSO broker, or direct certificate "
            "settings (--profile or the explicit flags)."
        ),
        epilog=(
            "Output is stable JSON: tables, fields, and associations are sorted, "
            "identifiers derive from Qlik names, and facts the Engine has not "
            "established are reported as unknown."
        ),
    )
    model.add_argument("--app", type=UUID, required=True)
    model.add_argument("--connection", help="SSO broker connection name")
    model.add_argument("--profile", help="named direct connection in the local qlix config.toml")
    model.add_argument("--engine-url", help="direct wss://HOST:PORT endpoint")
    model.add_argument(
        "--connect-ip", help="TCP destination IP; keep the engine URL hostname for TLS"
    )
    model.add_argument("--cert-dir", type=Path, help="directory with the QMC PEM export")
    model.add_argument("--user-directory")
    model.add_argument("--user-id")

    inventory = commands.add_parser(
        "inventory",
        help="list sheets, master items and variables (metadata only)",
        description=(
            "Report the sheets, master dimensions, master measures and variable "
            "definitions one app currently declares. Read-only: no row data, no "
            "evaluated variable value and no object properties."
        ),
        epilog=(
            "Works through an SSO broker or a direct certificate, like model. Use it "
            "before changing an existing app; use qlix model for the data model and "
            "qlix app export for frontend object properties."
        ),
    )
    inventory.add_argument("--app", type=UUID, required=True)
    inventory.add_argument("--connection", help="SSO broker connection name")
    inventory.add_argument(
        "--profile", help="named direct connection in the local qlix config.toml"
    )
    inventory.add_argument("--engine-url", help="direct wss://HOST:PORT endpoint")
    inventory.add_argument(
        "--connect-ip", help="TCP destination IP; keep the engine URL hostname for TLS"
    )
    inventory.add_argument("--cert-dir", type=Path, help="directory with the QMC PEM export")
    inventory.add_argument("--user-directory")
    inventory.add_argument("--user-id")

    script = commands.add_parser("script", help="load-script preparation and validation")
    script_ops = script.add_subparsers(dest="script_op", required=True)
    patch = script_ops.add_parser("patch", help="apply reviewed literal edits offline")
    patch.add_argument("source", type=Path)
    patch.add_argument("--manifest", required=True, type=Path)
    patch.add_argument("--output", required=True, type=Path)
    diff = script_ops.add_parser("diff", help="write a private unified diff of two local scripts")
    diff.add_argument("before", type=Path)
    diff.add_argument("candidate", type=Path)
    diff.add_argument("--output", type=Path, required=True)
    script_plan = script_ops.add_parser(
        "plan", help="compare candidate to live script without writing"
    )
    script_plan.add_argument("file", type=Path)
    script_target = script_plan.add_mutually_exclusive_group(required=True)
    script_target.add_argument("--app", type=UUID, help="app UUID for broker planning")
    script_target.add_argument("--target", help="policy-bound Qlikfile target (PEM or SSO)")
    script_plan.add_argument(
        "--qlikfile", type=Path, help="manifest for --target (default: Qlikfile.toml)"
    )
    script_plan.add_argument("--connection", help="SSO broker connection (with --app)")
    script_plan.add_argument(
        "--check-syntax",
        action="store_true",
        help="require a transient Engine syntax check before writing the plan",
    )
    script_plan.add_argument("--output", type=Path, required=True)
    script_apply = script_ops.add_parser(
        "apply", help="preview or explicitly save a reviewed script"
    )
    script_apply.add_argument("file", type=Path)
    script_apply.add_argument("--review-plan", type=Path, required=True)
    script_apply.add_argument(
        "--apply", action="store_true", help="enable a persistent script save"
    )
    script_apply.add_argument("--confirm-plan", help="exact reviewed planHash")
    script_apply.add_argument(
        "--base-url", help="reviewed target endpoint, required for live apply"
    )
    script_apply.add_argument("--artifacts-dir", type=Path, help="existing recovery directory")
    script_apply.add_argument("--connection", help="reuse an explicitly script-enabled broker")
    script_apply.add_argument("--target", help="policy-bound direct Qlikfile target for live apply")
    script_apply.add_argument(
        "--qlikfile", type=Path, help="manifest for --target (default: Qlikfile.toml)"
    )
    lineage = script_ops.add_parser(
        "lineage", help="report static tables, inputs, outputs and variables offline"
    )
    lineage.add_argument("file", type=Path)
    lineage.add_argument(
        "--no-follow-includes",
        action="store_true",
        help="analyze only this file, without following literal INCLUDE paths",
    )
    lineage.add_argument(
        "--strict",
        action="store_true",
        help="exit 2 when a variable or resident table is not satisfied by the analyzed files",
    )
    script_lint = script_ops.add_parser(
        "lint", help="lint a load script offline against a function reference"
    )
    script_lint.add_argument("file", type=Path)
    script_lint.add_argument(
        "--ref",
        type=Path,
        help="function reference file (default: $QLIX_FUNCTIONS or qlix-functions.json)",
    )
    script_lint.add_argument(
        "--qvd-source",
        action="append",
        default=[],
        metavar="LIB_URI=QVD_OR_SCHEMA",
        help="bind a literal lib:// source to a local QVD or schema JSON; repeat as needed",
    )
    script_lint.add_argument(
        "--qvd-prefix",
        action="append",
        default=[],
        metavar="VARIABLE=LIB_URI/",
        help="assume one directory for a leading variable in a QVD path; repeat as needed",
    )
    script_lint.add_argument(
        "--follow-includes",
        action="store_true",
        help="also lint literal local includes below the main script directory",
    )
    lint_mode = script_lint.add_mutually_exclusive_group()
    lint_mode.add_argument(
        "--warn-only", action="store_true", help="report every finding as a warning"
    )
    lint_mode.add_argument(
        "--require-qvd-evidence",
        action="store_true",
        help="fail on missing QVD metadata or unchecked includes (implies --follow-includes)",
    )
    script_lint.add_argument(
        "--strict",
        action="store_true",
        help="exit 2 when only warnings are found or no function reference was used",
    )
    script_lint.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    script_check = script_ops.add_parser("check", help="syntax check in a transient app")
    script_check.add_argument("file", type=Path)
    script_check.add_argument(
        "--connection", help="SSO broker name (overrides the saved default connection)"
    )
    script_check.add_argument("--anchor-app", type=UUID, help="proxy route only; never opened")
    script_check.add_argument(
        "--seed-zero",
        action="append",
        default=[],
        metavar="NAME",
        help="set a numeric parser default only in the transient app; repeat as needed",
    )

    transient_reload = script_ops.add_parser(
        "reload-transient", help="reload an operator-pinned script without saving the app"
    )
    transient_reload.add_argument("file", type=Path, help="exact reviewed script")
    transient_reload.add_argument("--connection", required=True, help="opted-in QA broker name")
    transient_reload.add_argument("--endpoint", required=True, help="exact approved QA endpoint")
    transient_reload.add_argument("--anchor-app", type=UUID, required=True, help="route only")
    transient_reload.add_argument("--sha256", required=True, help="exact startup SHA-256 pin")
    transient_reload.add_argument("--expect", metavar="EXPR=VALUE", help="optional result check")

    ref = commands.add_parser(
        "ref", help="sync and query the Engine's script-function reference (offline lookup)"
    )
    ref_ops = ref.add_subparsers(dest="ref_op", required=True)
    ref_sync = ref_ops.add_parser(
        "sync", help="read GetFunctions and write a versioned reference file"
    )
    ref_route = ref_sync.add_mutually_exclusive_group()
    ref_route.add_argument("--connection", help="SSO broker name")
    ref_route.add_argument("--profile", help="PEM profile name")
    ref_sync.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("qlix-functions.json"),
        help="reference file to write (default: qlix-functions.json)",
    )
    ref_import = ref_ops.add_parser(
        "import", help="convert a saved GetFunctions JSON reply offline"
    )
    ref_import.add_argument("capture", type=Path)
    ref_import.add_argument(
        "--engine-version", required=True, help="version of the engine that supplied the capture"
    )
    ref_import.add_argument("-o", "--output", type=Path, default=Path("qlix-functions.json"))
    ref_fn = ref_ops.add_parser("fn", help="show a function signature and nearest names")
    ref_fn.add_argument("name")
    ref_fn.add_argument(
        "--ref",
        type=Path,
        help="function reference file (default: $QLIX_FUNCTIONS or qlix-functions.json)",
    )
    ref_fn.add_argument("--json", action="store_true", help="force JSON even in a terminal")

    qvd = commands.add_parser("qvd", help="inspect local QVD header metadata")
    qvd_ops = qvd.add_subparsers(dest="qvd_op", required=True)
    qvd_schema = qvd_ops.add_parser("schema", help="export field names and types without records")
    qvd_schema.add_argument("file", type=Path)
    qvd_schema.add_argument(
        "-o", "--output", type=Path, help="write a new private schema JSON file"
    )
    qvd_schema.add_argument("--json", action="store_true", help="force JSON even in a terminal")

    mcp = commands.add_parser(
        "mcp",
        help="serve read-only qlix tools over MCP stdio (ref_fn, script_lint, script_check, qvd_schema)",
    )
    mcp.add_argument("--ref", type=Path, help="function reference file for ref_fn and script_lint")
    mcp.add_argument("--connection", help="SSO broker name for script_check")
    mcp.add_argument(
        "--script-root",
        metavar="DIR",
        help="directory that script_check may read scripts from (required with --connection)",
    )

    dsl = commands.add_parser("dsl", help="frontend authoring, validation, and delivery")
    operations = dsl.add_subparsers(dest="dsl_op", required=True)
    compile_cmd = operations.add_parser("compile")
    compile_cmd.add_argument("spec", type=Path)
    compile_mode = compile_cmd.add_mutually_exclusive_group()
    compile_mode.add_argument("--check", action="store_true", help="validate without JSON output")
    compile_mode.add_argument("--summary", action="store_true", help="print a validated inventory")
    compile_cmd.add_argument("-o", "--output", type=Path, help="write JSON to a new private file")
    compile_cmd.add_argument("--indent", type=int, default=2, help="JSON indentation (default: 2)")
    operations.add_parser("schema")
    operations.add_parser("ui-schema", help="print the UI acceptance suite JSON Schema")
    ui_run = operations.add_parser(
        "ui-run", help="run a compiled suite through an explicit local browser driver"
    )
    ui_run.add_argument("manifest", type=Path)
    ui_run.add_argument(
        "--driver", type=Path, required=True, help="trusted local ES module exporting withTab"
    )
    ui_run.add_argument("--output", type=Path, required=True, help="new private report path")
    for name in ("plan", "apply"):
        review = operations.add_parser(name)
        review.add_argument("spec", type=Path)
        review.add_argument("--app", type=UUID, required=True)
        review.add_argument("--snapshot", type=Path, required=True)
        review.add_argument("--library", type=Path, dest="library_snapshot")
        review.add_argument("--baseline", type=Path)
        if name == "plan":
            review.add_argument(
                "--check-expressions",
                metavar="BASE_URL",
                help="require live expression and dependency checks on this Qlik endpoint",
            )
            review.add_argument("--connection", help="SSO broker for --check-expressions")
        if name == "apply":
            review.add_argument("--review-plan", type=Path, required=True)
            review.add_argument("--apply", action="store_true", help="enable persistent writes")
            review.add_argument("--confirm-plan", help="exact reviewed planHash")
            review.add_argument("--base-url", help="required for live apply")
            review.add_argument("--connection", help="reuse an explicitly write-enabled broker")
            review.add_argument("--artifacts-dir", type=Path, help="required for live apply")
            review.add_argument(
                "--json", action="store_true", help="print a JSON live success result"
            )
    fields = operations.add_parser("validate-fields")
    fields.add_argument("spec", type=Path)
    fields.add_argument("inventory", type=Path)
    fields.add_argument("--require-semantic-contracts", action="store_true")
    expressions = operations.add_parser("validate-expressions")
    expressions.add_argument("spec", type=Path)
    expressions.add_argument("--app", type=UUID, required=True)
    expressions.add_argument("--connection", default=os.getenv("QLIK_CONNECTION") or "default")
    manifest = operations.add_parser("ui-manifest")
    manifest.add_argument("spec", type=Path)
    manifest.add_argument("suite", type=Path)
    manifest.add_argument("--base-url", required=True)
    manifest.add_argument("--app", type=UUID, required=True)
    manifest.add_argument("--output", type=Path, required=True)

    app = commands.add_parser(
        "app",
        help="check or perform an explicitly authorized operation on a Qlikfile target",
        description=(
            "Qlikfile workflow: check offline, then add --target for live preflight. "
            "For PEM deployments, use plan --explain and apply one separately approved phase. "
            "For browser-SSO frontend writes, use inspect and dsl plan/apply with a write-scoped broker."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Adopt an existing app:\n"
            "  1. export (live read): save the visible frontend to JSON.\n"
            "  2. Choose one offline route, then review the generated YAML:\n"
            "     scaffold --adopt        propose YAML for the whole export\n"
            "     scaffold-sheet --sheet  start with one sheet by ID or exact title\n"
            "  3. Point your Qlikfile at the reviewed YAML. Run adopt (live read) to\n"
            "     compare it with Qlik and save a local ownership baseline on a match."
        ),
    )
    app_ops = app.add_subparsers(dest="app_op", required=True)
    app_check = app_ops.add_parser(
        "check", help="offline manifest checks, or a read-only live preflight with --target"
    )
    app_check.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    check_options = app_check.add_mutually_exclusive_group()
    check_options.add_argument(
        "--target",
        help="Qlikfile target to preflight live through trusted policy (needs no writes)",
    )
    check_options.add_argument(
        "--qvd-prefix",
        action="append",
        default=[],
        metavar="TARGET.VAR=lib://.../",
        help="assume a directory for one target's QVD lineage and lint (offline, repeatable)",
    )
    app_check.add_argument(
        "--check-script-syntax",
        action="store_true",
        help="with a policy-bound target, require a transient QVS syntax check",
    )
    app_check.add_argument(
        "--lint-scripts", action="store_true", help="add offline lint for each selected script"
    )
    app_check.add_argument(
        "--require-qvd-evidence",
        action="store_true",
        help="with --lint-scripts, fail on missing QVD metadata or unchecked includes",
    )
    app_check.add_argument(
        "--lint-config",
        type=Path,
        help="versioned TOML evidence config for --lint-scripts",
    )
    app_check.add_argument(
        "--lint-ref", type=Path, help="versioned function reference for --lint-scripts"
    )
    app_check.add_argument(
        "--qvd-source",
        action="append",
        default=[],
        metavar="TARGET=LIB_URI=QVD_OR_SCHEMA",
        help="bind a literal QVD source for one target's lint; repeat as needed",
    )
    app_check.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    app_scaffold_sheet = app_ops.add_parser(
        "scaffold-sheet",
        help="scaffold one live sheet from an export as an adoptable specification",
        description=(
            "Read a local 'qlix app export' artifact and write sheet YAML that pins the "
            "live sheet ID and declares every live object unmanaged, so the specification "
            "adopts immediately and nothing is described that qlix cannot express. "
            "Offline: no connection, credential, Engine call, or app write."
        ),
        epilog=(
            "With --declare the scaffold also proposes a declaration for every object it "
            "can reproduce, verified by compiling it against the export; anything else "
            "stays unmanaged. Promote an object yourself by moving its ID from "
            "'unmanaged' into 'objects' with its real type and position."
        ),
    )
    app_scaffold_sheet.add_argument("export", type=Path, metavar="EXPORT_JSON")
    app_scaffold_sheet.add_argument("--app", required=True, help="logical app name for the spec")
    choose = app_scaffold_sheet.add_mutually_exclusive_group(required=True)
    choose.add_argument("--sheet", help="live sheet ID or exact title")
    choose.add_argument("--all", action="store_true", help="scaffold every visible sheet")
    app_scaffold_sheet.add_argument(
        "--declare",
        action="store_true",
        help="also declare every object the compiler can reproduce exactly",
    )
    app_scaffold_sheet.add_argument(
        "--output", type=Path, required=True, help="new private YAML file"
    )
    app_create = app_ops.add_parser(
        "create", help="create one blank app under a dedicated policy grant"
    )
    app_create.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_create.add_argument("--target", required=True)
    app_create.add_argument(
        "--confirm-name", required=True, help="exact name from trusted creation policy"
    )
    app_export = app_ops.add_parser(
        "export", help="export visible frontend metadata to private JSON"
    )
    app_export.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_export.add_argument("--target", required=True)
    app_export.add_argument("--output", type=Path, required=True, help="new private export file")
    app_export.add_argument(
        "--include-variables",
        action="store_true",
        help="include variable definitions (may contain sensitive literals)",
    )
    app_export.add_argument(
        "--include-bookmarks",
        action="store_true",
        help="include bookmark IDs and titles, not saved selections",
    )
    app_scaffold = app_ops.add_parser(
        "scaffold",
        help="turn a saved export into starter sheet YAML (offline)",
        description=(
            "Convert a local JSON artifact written by 'qlix app export' into a "
            "starter sheet YAML. By default generates IDs for a new app. With "
            "--adopt, pins live sheet and object IDs, references existing library "
            "masters with mirrors, keeps non-library members inline, and marks "
            "objects qlix cannot reproduce as unmanaged so the app can be adopted "
            "from the first run. Offline only: no connection, broker, credential, "
            "or Engine call. The result is best effort, not lossless, and not a backup."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Without --output, prints a JSON report only; no YAML file is written.\n"
            "To save the YAML as well:\n"
            "  qlix app scaffold frontend.json --adopt --output sheets.yaml"
        ),
    )
    app_scaffold.add_argument("export", type=Path, metavar="EXPORT_JSON")
    scaffold_mode = app_scaffold.add_mutually_exclusive_group()
    scaffold_mode.add_argument(
        "--existing-app",
        metavar="LOGICAL_NAME",
        help="preserve deterministic qlix IDs and require an exact match to the export",
    )
    scaffold_mode.add_argument(
        "--adopt",
        action="store_true",
        help="pin live IDs, reference existing masters, keep inline members, and mark unsupported objects unmanaged",
    )
    app_scaffold.add_argument(
        "--output", type=Path, help="write the YAML to a new private file (mode 0600)"
    )
    app_audit = app_ops.add_parser(
        "audit",
        help="audit a local export read-only for unused masters and broken references",
        description=(
            "Read-only, offline audit of one 'qlix app export' JSON artifact. Reports "
            "unused master dimensions and measures, duplicate sheet and master-item "
            "titles, references the export cannot resolve, and what the artifact "
            "cannot support. Advisory only: it never connects to Qlik and never "
            "deletes, repairs, or saves anything. Deletion is out of scope, and a "
            "successful Destroy* call is not proof of zero inbound references. "
            "Exits 0 when no findings, 2 when findings are present, and 1 for a "
            "missing, unreadable, or invalid export."
        ),
    )
    app_audit.add_argument("export", type=Path, metavar="EXPORT_JSON", help="export JSON file")
    app_adopt = app_ops.add_parser(
        "adopt",
        help="claim existing objects declared in the sheet YAML (read-only)",
        description=(
            "Compare each object ID declared in the sheet YAML with the live app. "
            "Write an ownership baseline only if every declared object already "
            "matches. Pass it to 'app plan --baseline' to manage those objects."
        ),
    )
    app_adopt.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_adopt.add_argument("--target", required=True)
    app_adopt.add_argument("--output", type=Path, required=True, help="new ownership baseline file")
    app_create_variables = app_ops.add_parser(
        "create-variables",
        help="create missing app variables from a policy-pinned JSON payload (direct PEM)",
        description=(
            "Create document variables only on one direct policy-bound app, from the exact "
            "JSON bytes authorized by the policy. Refuses existing names and verifies "
            "definitions before saving and after reopening. Does not update variables or reload the app."
        ),
    )
    app_create_variables.add_argument(
        "manifest", nargs="?", type=Path, default=Path("Qlikfile.toml")
    )
    app_create_variables.add_argument("--target", required=True)
    app_create_variables.add_argument("--payload", type=Path, required=True)
    app_plan = app_ops.add_parser(
        "plan", help="make a read-only PEM plan for QVS and sheets; --explain shows next steps"
    )
    app_plan.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_plan.add_argument("--target", required=True)
    app_plan.add_argument("--output", type=Path, required=True, help="new private review artifact")
    app_plan.add_argument(
        "--explain",
        action="store_true",
        help="write operator guidance to stderr; JSON is unchanged",
    )
    app_plan.add_argument(
        "--check-script-syntax",
        action="store_true",
        help="require a transient QVS syntax check before planning",
    )
    app_plan.add_argument(
        "--check-expressions", action="store_true", help="validate formulas before frontend review"
    )
    app_plan.add_argument(
        "--baseline", type=Path, help="previous verified frontend ownership baseline"
    )
    app_plan.add_argument(
        "--first-reload-from",
        metavar="CREATION_TARGET",
        help="review the first reload of an acknowledged new app",
    )
    app_apply = app_ops.add_parser("apply", help="execute one reviewed Qlikfile deployment phase")
    app_apply.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_apply.add_argument("--target", required=True)
    app_apply.add_argument("--phase", required=True, choices=("script", "reload", "frontend"))
    app_apply.add_argument("--review-plan", type=Path, required=True)
    app_apply.add_argument("--confirm-plan", required=True, help="exact combined app plan hash")
    app_apply.add_argument(
        "--run-dir", type=Path, required=True, help="existing private run directory"
    )
    app_reload = app_ops.add_parser(
        "reload", help="reload and save an explicitly authorized PEM target"
    )
    for progress_parser in (app_plan, app_apply, app_reload, app_export, app_adopt):
        progress_parser.add_argument(
            "--progress",
            choices=PROGRESS_MODES,
            help="phase feedback on stderr: auto (terminal only), plain (also in logs), or never; overrides QLIX_PROGRESS (default: auto)",
        )
    app_reload.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
    app_reload.add_argument("--target", required=True)
    app_reload.add_argument(
        "--review-plan", type=Path, required=True, help="fresh no-op script plan"
    )
    app_reload.add_argument("--confirm-plan", required=True, help="exact no-op script plan hash")
    app_reload.add_argument("--artifacts-dir", type=Path, required=True)
    for name in ("frontend-plan", "frontend-apply"):
        frontend = app_ops.add_parser(
            name, help="review or apply sheets on a policy-bound PEM target"
        )
        frontend.add_argument("manifest", nargs="?", type=Path, default=Path("Qlikfile.toml"))
        frontend.add_argument("--target", required=True)
        if name == "frontend-plan":
            frontend.add_argument("--output", type=Path, required=True)
            frontend.add_argument("--baseline", type=Path)
            frontend.add_argument(
                "--check-expressions",
                action="store_true",
                help="require Engine formula validation against the loaded model",
            )
        else:
            frontend.add_argument("--review-plan", type=Path, required=True)
            frontend.add_argument(
                "--confirm-plan", required=True, help="exact reviewed envelope hash"
            )
            frontend.add_argument("--artifacts-dir", type=Path, required=True)
    parser.command_choices = commands.choices
    return parser


def _read_broker_input(path: Path) -> str:
    from . import broker

    with path.open("rb") as source:
        data = source.read(broker.MAX_REQUEST_BYTES + 1)
    if len(data) > broker.MAX_REQUEST_BYTES:
        raise ValueError("input exceeds the 4 MiB broker message limit")
    return data.decode("utf-8")


def _dsl(args: argparse.Namespace) -> Any:
    from . import broker
    from .dsl.planner import load_plan_json, plan_frontend
    from .dsl.schema import frontend_json_schema
    from .dsl.spec import QlikSpecError, parse_spec

    try:
        if args.dsl_op == "schema":
            return frontend_json_schema()
        if args.dsl_op == "compile":
            from .compile_frontend import compile_frontend

            sys.stdout.write(
                compile_frontend(
                    args.spec,
                    check=args.check,
                    summary=args.summary,
                    output=args.output,
                    indent=args.indent,
                )
            )
            return None
        if args.dsl_op == "validate-fields":
            from .field_check import check_fields

            return check_fields(args.spec, args.inventory, args.require_semantic_contracts)
        if args.dsl_op == "validate-expressions":
            text = _read_broker_input(args.spec)
            parse_spec(text)
            return broker.ask(args.connection, op="check_frontend", app=str(args.app), text=text)
        if args.dsl_op == "ui-schema":
            from .dsl.ui_acceptance import UiSuite

            return UiSuite.model_json_schema()
        if args.dsl_op == "ui-run":
            from .ui_run import run_ui

            return run_ui(args.manifest, args.driver, args.output)
        if args.dsl_op == "ui-manifest":
            from .artifacts import durable_json
            from .dsl.ui_acceptance import compile_ui_acceptance, load_ui_acceptance

            manifest = compile_ui_acceptance(
                parse_spec(args.spec),
                load_ui_acceptance(args.suite),
                broker.endpoint(args.base_url),
                str(args.app),
            )
            durable_json(args.output, manifest)
            return {"output": str(args.output), "steps": len(manifest["steps"])}
        if args.connection is not None and args.check_expressions is None:
            raise ValueError("--connection requires --check-expressions BASE_URL.")
        spec_text = _read_broker_input(args.spec) if args.check_expressions is not None else None
        plan = plan_frontend(
            parse_spec(spec_text if spec_text is not None else args.spec),
            load_plan_json(args.snapshot),
            app_id=str(args.app),
            library_snapshot=load_plan_json(args.library_snapshot)
            if args.library_snapshot
            else None,
            baseline=load_plan_json(args.baseline) if args.baseline else None,
        )
        if spec_text is not None and plan["status"] == "reviewable":
            from .checks import validate_frontend_check_report
            from .inventory_setup import broker_name

            endpoint = broker.endpoint(args.check_expressions)
            app = str(args.app)
            report = validate_frontend_check_report(
                broker.ask(
                    broker_name("qlix dsl plan --check-expressions", args.connection),
                    op="check_frontend_for_plan",
                    app=app,
                    endpoint=endpoint,
                    text=spec_text,
                    timeout=600,
                ),
                app,
            )
            if not report["valid"]:
                return {"status": "expressions_rejected", "checks": report}
        return plan
    except QlikSpecError as exc:
        raise ValueError(str(exc)) from exc


def _inventory_progress(args: argparse.Namespace) -> Progress:
    return Progress(args.progress, auto_allowed=not args.json and sys.stdout.isatty())


async def _direct(args: argparse.Namespace) -> Any:
    from .direct_config import DirectProfile, load_direct_profile
    from .engine.certificate import certificate_session
    from .engine.client import QlikEngineError
    from .engine.inspection import list_apps, list_fields, list_sheets
    from .terminal import terminal_text

    explicit = {
        "--engine-url": args.engine_url,
        "--cert-dir": args.cert_dir,
        "--user-directory": args.user_directory,
        "--user-id": args.user_id,
    }
    if args.profile is not None:
        if args.connect_ip is not None or any(value is not None for value in explicit.values()):
            raise ValueError("--profile cannot be combined with direct connection settings.")
        target = load_direct_profile(args.profile)
    else:
        missing = [flag for flag, value in explicit.items() if value is None]
        if missing:
            raise ValueError("Supply --profile or the required options: " + ", ".join(missing))
        target = DirectProfile(
            engine_url=args.engine_url,
            cert_dir=args.cert_dir,
            user_directory=args.user_directory,
            user_id=args.user_id,
            connect_ip=args.connect_ip,
        )

    app = selected_app(args)
    listing_apps = args.direct_op == "apps"
    open_session = partial(
        certificate_session,
        target.engine_url,
        target.cert_dir,
        user_directory=target.user_directory,
        user_id=target.user_id,
        connect_ip=target.connect_ip,
    )
    label = f"PEM profile {terminal_text(args.profile)}" if args.profile else "direct PEM"
    cache_ttl = 0.0
    if getattr(args, "cache_ttl", None) is not None or (
        not getattr(args, "no_cache", False) and os.environ.get("QLIX_CACHE_TTL")
    ):
        from .metadata_cache import cache_key, effective_ttl, read_entry, write_entry

        cache_ttl = effective_ttl(
            getattr(args, "cache_ttl", None), no_cache=getattr(args, "no_cache", False)
        )
    direct_scope = {
        "transport": "direct",
        "engine_url": target.engine_url,
        "cert_dir": str(target.cert_dir),
        "user_directory": target.user_directory,
        "user_id": target.user_id,
        "connect_ip": target.connect_ip,
    }
    try:
        app_name = getattr(args, "app_name", None)
        if cache_ttl > 0 and listing_apps:
            apps_key = cache_key({**direct_scope, "op": "apps"})
            hit, cached = read_entry(apps_key, ttl=cache_ttl)
            if hit:
                return filter_apps(cached, app, args.match)
        if cache_ttl > 0 and not listing_apps and app_name is None and app is not None:
            item_key = cache_key({**direct_scope, "op": args.direct_op, "app": str(app)})
            hit, cached = read_entry(item_key, ttl=cache_ttl)
            if hit:
                return cached
        with _inventory_progress(args).waiting(f"Waiting for {args.direct_op} via {label}…"):
            if app_name is not None:
                rows_for_name = None
                if cache_ttl > 0:
                    apps_key = cache_key({**direct_scope, "op": "apps"})
                    hit, cached = read_entry(apps_key, ttl=cache_ttl)
                    if hit:
                        rows_for_name = cached
                if rows_for_name is None:
                    async with open_session() as lookup:
                        rows_for_name = await list_apps(lookup)
                    if cache_ttl > 0:
                        write_entry(cache_key({**direct_scope, "op": "apps"}), rows_for_name)
                app = exact_app_id(rows_for_name, app_name)
                if cache_ttl > 0:
                    item_key = cache_key({**direct_scope, "op": args.direct_op, "app": str(app)})
                    hit, cached = read_entry(item_key, ttl=cache_ttl)
                    if hit:
                        return cached
            async with open_session(app=None if listing_apps else app) as session:
                if listing_apps:
                    rows = await list_apps(session)
                    if cache_ttl > 0:
                        write_entry(cache_key({**direct_scope, "op": "apps"}), rows)
                    return filter_apps(rows, app, args.match)
                assert app is not None  # The parser requires an app for direct sheets and fields.
                doc = await session.open_doc(str(app))
                if args.direct_op == "fields":
                    result_rows: Any = await list_fields(session, doc)
                else:
                    result_rows = await list_sheets(session, doc)
                if cache_ttl > 0:
                    write_entry(
                        cache_key({**direct_scope, "op": args.direct_op, "app": str(app)}),
                        result_rows,
                    )
                return result_rows
    except QlikEngineError as exc:
        raise ValueError(str(exc)) from exc


def _read_route(args: argparse.Namespace) -> tuple[str | None, Any]:
    """Resolve the saved default for one app read: a broker name or a PEM target.

    Returns ``(connection, target)``. ``target`` is ``None`` for a broker read, and
    ``connection`` is then the broker name; for a direct read it is the profile
    name, or ``None`` when explicit flags were used.
    """
    from .direct_config import DirectProfile, load_direct_profile

    direct_flags = (
        args.engine_url,
        args.connect_ip,
        args.cert_dir,
        args.user_directory,
        args.user_id,
    )
    if args.connection is None and args.profile is None and all(v is None for v in direct_flags):
        from .inventory_setup import load_preference

        preference = load_preference()
        if preference is not None:
            if preference.transport == "direct":
                args.profile = preference.name
            else:
                args.connection = preference.name
    values = {
        "--profile": args.profile,
        "--engine-url": args.engine_url,
        "--connect-ip": args.connect_ip,
        "--cert-dir": args.cert_dir,
        "--user-directory": args.user_directory,
        "--user-id": args.user_id,
    }
    if args.connection is not None and any(value is not None for value in values.values()):
        raise ValueError("--connection cannot be combined with direct connection settings.")
    if all(value is None for value in values.values()):
        return args.connection or os.getenv("QLIK_CONNECTION") or "default", None
    if args.profile is not None:
        if any(value is not None for value in direct_flags):
            raise ValueError("--profile cannot be combined with direct connection settings.")
        return args.profile, load_direct_profile(args.profile)
    required = {
        "--engine-url": args.engine_url,
        "--cert-dir": args.cert_dir,
        "--user-directory": args.user_directory,
        "--user-id": args.user_id,
    }
    missing = [flag for flag, value in required.items() if value is None]
    if missing:
        raise ValueError(
            "Supply --connection, --profile, or the required options: " + ", ".join(missing)
        )
    return (
        None,
        DirectProfile(
            engine_url=args.engine_url,
            cert_dir=args.cert_dir,
            user_directory=args.user_directory,
            user_id=args.user_id,
            connect_ip=args.connect_ip,
        ),
    )


async def _model(args: argparse.Namespace) -> Any:
    from . import broker
    from .engine.certificate import certificate_session
    from .engine.client import QlikEngineError
    from .model import read_model

    connection, target = _read_route(args)
    if target is None:
        assert connection is not None  # A broker read always has a name.
        return broker.ask(connection, op="model", app=str(args.app), timeout=600)
    try:
        async with certificate_session(
            target.engine_url,
            target.cert_dir,
            user_directory=target.user_directory,
            user_id=target.user_id,
            app=args.app,
            connect_ip=target.connect_ip,
        ) as session:
            doc = await session.open_doc(str(args.app))
            return await read_model(doc, transport="direct-certificate", connection=connection)
    except QlikEngineError as exc:
        raise ValueError(str(exc)) from exc


async def _app_inventory(args: argparse.Namespace) -> Any:
    from . import broker
    from .app_inventory import read_inventory
    from .engine.certificate import certificate_session
    from .engine.client import QlikEngineError

    connection, target = _read_route(args)
    if target is None:
        assert connection is not None  # A broker read always has a name.
        return broker.ask(connection, op="app_inventory", app=str(args.app), timeout=600)
    try:
        async with certificate_session(
            target.engine_url,
            target.cert_dir,
            user_directory=target.user_directory,
            user_id=target.user_id,
            app=args.app,
            connect_ip=target.connect_ip,
        ) as session:
            doc = await session.open_doc(str(args.app))
            return await read_inventory(
                session, doc, transport="direct-certificate", connection=connection
            )
    except QlikEngineError as exc:
        raise ValueError(str(exc)) from exc


def _inventory(args: argparse.Namespace) -> Any:
    import asyncio

    from . import broker
    from .inventory_setup import load_preference
    from .terminal import terminal_text

    if args.connection is None:
        preference = load_preference()
        if preference is None:
            args.connection = os.getenv("QLIK_CONNECTION") or "default"
        else:
            if preference.transport == "direct":
                if args.op == "apps" and args.source == "qrs":
                    raise ValueError("QRS requires a browser broker; pass --connection NAME.")
                if args.op != "apps" and selected_app(args) is None and args.app_name is None:
                    if preference.app is None:
                        raise ValueError(
                            "Supply an app UUID, --app-name, or remember one with "
                            "qlix use APP --profile NAME."
                        )
                    args.app = preference.app
                return asyncio.run(
                    _direct(
                        argparse.Namespace(
                            **vars(args),
                            direct_op=args.op,
                            profile=preference.name,
                            engine_url=None,
                            cert_dir=None,
                            user_directory=None,
                            user_id=None,
                            connect_ip=None,
                        )
                    )
                )
            args.connection = preference.name
    label = terminal_text(args.connection)
    cache_ttl = 0.0
    if getattr(args, "cache_ttl", None) is not None or (
        not getattr(args, "no_cache", False) and os.environ.get("QLIX_CACHE_TTL")
    ):
        from .metadata_cache import cache_key, effective_ttl, read_entry, write_entry

        cache_ttl = effective_ttl(
            getattr(args, "cache_ttl", None), no_cache=getattr(args, "no_cache", False)
        )
    if cache_ttl > 0:
        app_id = selected_app(args)
        # Only cache deterministic targets: `apps`, or `sheets`/`fields` with an explicit UUID.
        # Mutable remembered-app contexts (`qlix use`) and unresolved `--app-name` bypass cache.
        cacheable = args.op == "apps" or (
            app_id is not None and getattr(args, "app_name", None) is None
        )
        if cacheable:
            # Bind the cache key to the live broker's URL and session PID via local IPC so
            # reconnecting the same alias to another server/identity never serves stale metadata.
            status = broker.ask(args.connection, timeout=5, op="status")
            if isinstance(status, dict) and status.get("url") and status.get("pid") is not None:
                key = cache_key(
                    {
                        "transport": "broker",
                        "connection": args.connection,
                        "url": status["url"],
                        "pid": status["pid"],
                        "backend": status.get("backend"),
                        "browser": status.get("browser"),
                        "target": status.get("target"),
                        "op": args.op,
                        "source": getattr(args, "source", None),
                        "app": str(app_id) if app_id is not None else None,
                        "match": getattr(args, "match", None),
                    }
                )
                hit, cached = read_entry(key, ttl=cache_ttl)
                if hit:
                    return cached
                with _inventory_progress(args).waiting(
                    f"Waiting for {args.op} via SSO connection {label}…"
                ):
                    result = broker.run_command(args)
                write_entry(key, result)
                return result
    with _inventory_progress(args).waiting(f"Waiting for {args.op} via SSO connection {label}…"):
        return broker.run_command(args)


BROKER_ONLY = {"inspect", "script-hash", "masters"}


def _use(args: argparse.Namespace) -> Any:
    """Remember an app: on disk for a PEM profile, in the broker for browser SSO."""
    from . import broker
    from .inventory_setup import broker_name, load_preference, remember_app

    profile = getattr(args, "profile", None)
    if profile is None and getattr(args, "connection", None) is None:
        preference = load_preference()
        if preference is not None and preference.transport == "direct":
            profile = preference.name
    if profile is None:
        args.connection = broker_name("qlix use", args.connection)
        return broker.run_command(args)
    if getattr(args, "context", None):
        raise ValueError(
            f"--context names a browser-broker context, but the PEM profile {profile!r} "
            "saves its app locally. Drop --context, or pass --connection NAME."
        )
    return remember_app(args.app, profile)


def _resolve_broker(args: argparse.Namespace) -> None:
    """Apply the saved default to broker-only commands, refusing PEM rather than switching."""
    script_broker = (
        args.op == "script"
        and args.script_op in {"check", "plan"}
        and getattr(args, "target", None) is None
    )
    if args.op not in BROKER_ONLY and not script_broker:
        return
    from .inventory_setup import broker_name

    label = f"qlix {args.op}" if not script_broker else f"qlix script {args.script_op}"
    args.connection = broker_name(label, args.connection)


def _write_reference_summary(output: Path, payload: dict[str, Any]) -> dict[str, Any]:
    from .reference import write_reference

    write_reference(output, payload)
    return {
        "output": str(output),
        "engineVersion": payload["engineVersion"],
        "functionCount": payload["functionCount"],
        "syncedAt": payload["syncedAt"],
        **({"captureSha256": payload["captureSha256"]} if "captureSha256" in payload else {}),
    }


def _ref(args: argparse.Namespace) -> Any:
    """Sync, import, or query the offline function reference."""
    from .reference import (
        MISSING_REFERENCE,
        ReferenceError,
        build_payload,
        import_engine_capture,
        load_reference,
        locate_reference,
    )

    if args.ref_op == "import":
        payload = import_engine_capture(args.capture, engine_version=args.engine_version)
        return _write_reference_summary(args.output, payload)

    if args.ref_op == "fn":
        path = locate_reference(args.ref).path
        if path is None:
            raise ReferenceError(MISSING_REFERENCE)
        reference = load_reference(path)
        entry = reference.find(args.name)
        if entry is None:
            return {
                "query": args.name,
                "found": False,
                "reference": str(path),
                "suggestions": [
                    {"name": item.name, "group": item.group, "signature": item.signature}
                    for item in reference.suggestions(args.name)
                ],
            }
        return {
            "query": args.name,
            "found": True,
            "reference": str(path),
            "name": entry.name,
            "group": entry.group,
            "signature": entry.signature,
        }

    import asyncio

    if args.profile is None and args.connection is None:
        from .inventory_setup import load_preference

        preference = load_preference()
        if preference is not None and preference.transport == "direct":
            args.profile = preference.name
    if args.profile is not None:
        from .direct_config import load_direct_profile
        from .engine.certificate import certificate_session
        from .engine.client import QlikEngineError
        from .engine.functions import read_function_catalogue

        profile = load_direct_profile(args.profile)

        async def read() -> Any:
            async with certificate_session(
                profile.engine_url,
                profile.cert_dir,
                user_directory=profile.user_directory,
                user_id=profile.user_id,
                connect_ip=profile.connect_ip,
            ) as session:
                return await read_function_catalogue(session)

        try:
            catalogue = asyncio.run(read())
        except QlikEngineError as exc:
            raise ValueError(str(exc)) from exc
    else:
        from . import broker
        from .inventory_setup import broker_name

        connection = broker_name("qlix ref sync", args.connection)
        catalogue = broker.ask(connection, op="functions", timeout=120)
    if not isinstance(catalogue, dict) or not isinstance(catalogue.get("functions"), list):
        raise ValueError("The Engine returned no usable function catalogue.")
    payload = build_payload(catalogue["functions"], engine_version=catalogue.get("engineVersion"))
    return _write_reference_summary(args.output, payload)


def _script_lint(args: argparse.Namespace) -> dict[str, object]:
    from .qvd_lineage import parse_script_prefixes
    from .reference import load_reference, locate_reference
    from .script_lint import (
        attach_lint_scope,
        bind_qvd_sources,
        lint_script,
        summarize_missing_qvd_evidence,
    )

    location = locate_reference(args.ref)
    reference = load_reference(location.path) if location.path is not None else None
    prefixes = parse_script_prefixes(args.qvd_prefix)
    bindings = bind_qvd_sources(args.qvd_source)
    entrypoint = args.file.resolve()
    root = entrypoint.parent if args.follow_includes or args.require_qvd_evidence else None

    def lint(path: Path, text: str) -> dict[str, object]:
        return {
            "file": str(path),
            **lint_script(
                text,
                base_dir=path.parent,
                reference=reference,
                warn_only=args.warn_only,
                qvd_sources=bindings,
                qvd_prefixes=prefixes,
                qvd_root=root,
                require_qvd_evidence=args.require_qvd_evidence,
            ),
        }

    text = entrypoint.read_bytes().decode("utf-8")
    report = lint(entrypoint, text)
    if root is not None:
        from .script_lineage import analyze_path

        includes: list[dict[str, object]] = []

        def visit_include(path: Path, source: str) -> None:
            includes.append(lint(path, source))

        lineage = analyze_path(entrypoint, root=root, on_include=visit_include, source=text)
        attach_lint_scope(
            report,
            includes,
            lineage,
            warn_only=args.warn_only,
            require_qvd_evidence=args.require_qvd_evidence,
        )
    elif (missing := summarize_missing_qvd_evidence([report])) is not None:
        report["qvdEvidence"] = missing
    report["referenceSource"] = location.source
    return report


def _run(args: argparse.Namespace) -> Any:
    if args.op == "cache":
        from . import metadata_cache

        if args.cache_op == "status":
            return metadata_cache.status()
        if args.cache_op == "clean":
            return metadata_cache.clean()
        return metadata_cache.prune(args.max_age)
    if args.op == "init":
        from .project_init import init_project

        return init_project(args.directory)
    if args.op == "setup":
        from .inventory_setup import clear, configure, describe

        if args.show:
            if args.backend is not None:
                raise ValueError("--backend cannot be combined with --show.")
            return describe()
        if args.clear:
            if args.backend is not None:
                raise ValueError("--backend cannot be combined with --clear.")
            return clear()
        return configure(args.profile, args.connection, args.url, backend=args.backend)
    if args.op == "mcp":
        from .mcp import serve

        script_root = None
        if args.script_root is not None:
            if not args.script_root.strip():
                raise ValueError(
                    "Pass --script-root DIR naming a directory; use --script-root . to "
                    "select the current directory."
                )
            script_root = Path(args.script_root)
        serve(
            sys.stdin,
            sys.stdout,
            ref=args.ref,
            connection=args.connection,
            script_root=script_root,
        )
        return None
    if args.op == "qvd":
        from .artifacts import durable_bytes
        from .qvd_header import MAX_SCHEMA_BYTES, qvd_schema_payload, read_qvd_header

        if args.output is not None and args.output.suffix.lower() != ".json":
            raise ValueError("QVD schema output must have a .json extension.")
        if not args.file.is_file():
            raise ValueError("QVD schema input must be a local regular file.")
        payload = qvd_schema_payload(read_qvd_header(args.file))
        data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > MAX_SCHEMA_BYTES:
            raise ValueError("Exported schema exceeds the metadata size limit.")
        if args.output is None:
            return payload
        durable_bytes(args.output, data)
        return {"output": str(args.output), "fieldCount": len(payload["fields"])}
    if args.op == "ref":
        return _ref(args)
    if args.op == "script" and args.script_op == "lint":
        return _script_lint(args)
    if args.op in INVENTORY_HELP:
        return _inventory(args)
    if args.op == "use":
        return _use(args)
    from . import broker

    _resolve_broker(args)
    if args.op == "app" and args.app_op == "export":
        from .app_export import run as run_app_export

        return run_app_export(args)
    if args.op == "app" and args.app_op == "create":
        from .app_create import run as run_app_create

        return run_app_create(args)
    if args.op == "app" and args.app_op == "scaffold":
        from .app_scaffold import run as run_app_scaffold

        return run_app_scaffold(args)
    if args.op == "direct":
        import asyncio

        return asyncio.run(_direct(args))
    if args.op == "model":
        import asyncio

        return asyncio.run(_model(args))
    if args.op == "inventory":
        import asyncio

        return asyncio.run(_app_inventory(args))
    if args.op == "dsl":
        return _dsl(args)
    if args.op == "script":
        if args.script_op == "reload-transient":
            from .transient_reload import parse_expectation, require_pinned

            if args.expect is not None:
                parse_expectation(args.expect)

            return broker.ask(
                args.connection,
                op="reload_transient",
                endpoint=args.endpoint,
                anchor=str(args.anchor_app),
                text=require_pinned(_read_broker_input(args.file), args.sha256),
                expect=args.expect,
                timeout=150,
            )
        if args.script_op == "patch":
            from .script_patch import prepare

            return prepare(args.source, args.manifest, args.output)
        if args.script_op == "diff":
            from .script_diff import write_diff

            return write_diff(args.before, args.candidate, args.output)
        if args.script_op == "lineage":
            from .script_lineage import run as run_script_lineage

            return run_script_lineage(args)
        if args.script_op == "plan":
            import asyncio

            from .artifacts import durable_json
            from .engine.client import QlikEngineError
            from .policy import READ, SCRIPT_SYNTAX
            from .script_plan import (
                ScriptSyntaxRejected,
                plan_script,
                require_syntax_acceptance,
                resolve_script_target,
                target_plan_basis,
            )

            if args.output.exists() or args.output.is_symlink():
                raise FileExistsError(f"Artifact already exists: {args.output}")
            if args.target is not None:
                if args.connection is not None:
                    raise ValueError("Use either --target or --connection, not both.")
                target = resolve_script_target(
                    args.target,
                    args.qlikfile or Path("Qlikfile.toml"),
                    args.file,
                    SCRIPT_SYNTAX if args.check_syntax else READ,
                )
                candidate = (
                    _read_broker_input(args.file).encode("utf-8")
                    if args.check_syntax and target.transport == "sso"
                    else args.file.read_bytes()
                )
                try:
                    observed = asyncio.run(
                        target_plan_basis(
                            target, syntax_candidate=candidate if args.check_syntax else None
                        )
                    )
                except ScriptSyntaxRejected as exc:
                    return exc.as_report()
                except QlikEngineError as exc:
                    raise ValueError(str(exc)) from exc
                app = target.app_id
            else:
                if args.qlikfile is not None:
                    raise ValueError("--qlikfile requires --target.")
                connection = args.connection or os.getenv("QLIK_CONNECTION") or "default"
                app = args.app
                if args.check_syntax:
                    text = _read_broker_input(args.file)
                    candidate = text.encode("utf-8")
                    if not text.strip():
                        raise ValueError("Candidate script is empty.")
                    observed = broker.ask(
                        connection, op="script_checked_plan_basis", app=str(app), text=text
                    )
                    if not isinstance(observed, dict):
                        raise ValueError("Broker returned no syntax check result.")
                    try:
                        require_syntax_acceptance(candidate, observed.get("syntax"))
                    except ScriptSyntaxRejected as exc:
                        return exc.as_report()
                else:
                    candidate = args.file.read_bytes()
                    observed = broker.ask(connection, op="script_plan_basis", app=str(app))
            plan = plan_script(candidate, app, observed, syntax_checked=args.check_syntax)
            durable_json(args.output, plan)
            return {
                "status": plan["status"],
                "planHash": plan["planHash"],
                "output": str(args.output),
            }
        return broker.ask(
            args.connection,
            op="check_script",
            text=_read_broker_input(args.file),
            anchor=str(args.anchor_app) if args.anchor_app else None,
            seed_zero=args.seed_zero,
        )
    if args.op == "masters":
        from .artifacts import durable_json

        if args.output.exists():
            raise FileExistsError(f"Artifact already exists: {args.output}")
        report = broker.ask(args.connection, op="qrs_masters", app=str(args.app), timeout=600)
        durable_json(args.output, report)
        return {
            "appId": report["appId"],
            "output": str(args.output),
            "masters": len(report["masters"]),
        }
    if args.op in {"inspect", "script-hash"}:
        if args.op == "script-hash":
            return broker.ask(args.connection, op="script_hash", app=str(args.app))
        from .engine.client import write_private_json

        directory = args.output_dir
        if directory.exists():
            raise FileExistsError(f"Inspection directory already exists: {directory}")
        result = broker.ask(args.connection, op="inspect", app=str(args.app), timeout=600)
        directory.mkdir(mode=0o700)
        write_private_json(directory / "app.json", result["snapshot"])
        write_private_json(directory / "library.json", result["library"])
        # Full Engine inventory, for repair tools that compare against live state.
        write_private_json(directory / "state.json", result["state"])
        conflicts = result["snapshot"].get("inspectionConflicts") or []
        return {
            "appId": str(args.app),
            "outputDir": str(directory),
            # Non-zero blocks any app-wide plan until the mismatch is repaired.
            "inspectionConflicts": len(conflicts),
        }
    return broker.run_command(args)


def _subparsers(node: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next(
        (action for action in node._actions if isinstance(action, argparse._SubParsersAction)),
        None,
    )


def _unknown_command(
    parser: argparse.ArgumentParser, raw: list[str]
) -> tuple[argparse.ArgumentParser, list[str], str, str] | None:
    """Find the first unknown command name at any depth, with one close match.

    Depth 1 was the only level that suggested a name, so `qlix scirpt` guided the
    user while the more likely `qlix app chek` dumped thirteen choices. Walking the
    subparser chain keeps both levels on the same rule. It returns None when the
    token is valid, when nothing is close enough (argparse's own message is better
    than a bad guess), or when the next token is an option.
    """
    from difflib import get_close_matches

    node, prefix = parser, []
    for token in raw:
        if not token or token.startswith("-"):
            return None
        subparsers = _subparsers(node)
        if subparsers is None:
            return None
        names = list(subparsers.choices)
        if token in names:
            node = subparsers.choices[token]
            prefix.append(token)
            continue
        matches = get_close_matches(token, names, n=2, cutoff=0.75)
        return (node, prefix, token, matches[0]) if len(matches) == 1 else None
    return None


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw == ["--version"]:
        from . import __version__

        print(__version__)
        raise SystemExit(0)
    parser = _parser()
    if raw[:3] == ["completion", "--candidates", "--"]:
        from .completion import candidates

        for candidate in candidates(parser, raw[3:]):
            print(candidate)
        return 0
    if not raw:
        parser.print_help()
        return 0
    if (mistake := _unknown_command(parser, raw)) is not None:
        node, prefix, bad, best = mistake
        trail = " ".join(prefix)
        scope = f" for qlix {trail}" if trail else ""
        else_run = f"qlix {trail} {best} --help" if trail else "qlix --help"
        try:
            node.error(f"unknown command {bad!r}{scope}; did you mean {best!r}? Run {else_run}.")
        except SystemExit as exc:
            # Same rule as any other `app` usage error: a typo is exit 1, never 2.
            if exc.code == 2 and prefix[:1] == ["app"]:
                return EXIT_ERROR
            raise
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        # A usage error in the target-aware `app` command must exit 1, never 2:
        # 2 is reserved for a check failure or drift.
        if exc.code == 2 and raw[:1] == ["app"]:
            return EXIT_ERROR
        raise
    try:
        if args.op == "completion":
            sys.stdout.write(SCRIPTS[args.shell])
            return 0
        if args.op == "skill":
            from importlib.resources import files

            sys.stdout.write(files("qlix").joinpath("SKILL.md").read_text(encoding="utf-8"))
            return 0
        if args.op == "app" and args.app_op == "check":
            from .appcheck import run as run_app_check

            return run_app_check(args)
        if args.op == "app" and args.app_op == "scaffold-sheet":
            from .app_sheet_scaffold import run as run_app_scaffold_sheet

            # Errors fall through to main's single handler so a terminal gets the
            # same prose (and hint) as every other command instead of JSON.
            return run_app_scaffold_sheet(args)
        if args.op == "app" and args.app_op == "audit":
            from .app_audit import run as run_app_audit

            return run_app_audit(args)
        if args.op == "app" and args.app_op == "adopt":
            from .app_adopt import run as run_app_adopt

            report, code = run_app_adopt(args)
            print(json.dumps(report, indent=2))
            return code
        if args.op == "app" and args.app_op == "create-variables":
            from .variable_create import run_command

            return run_command(args.manifest, args.target, args.payload)
        if args.op == "app" and args.app_op == "plan":
            from .app_plan import run as run_app_plan

            return run_app_plan(args)
        if args.op == "app" and args.app_op == "apply":
            from .app_apply import run as run_app_apply

            return run_app_apply(args)
        if args.op == "app" and args.app_op == "reload":
            from .app_reload import run as run_app_reload

            return run_app_reload(args)
        if args.op == "app" and args.app_op in {"frontend-plan", "frontend-apply"}:
            from .app_frontend import run as run_app_frontend

            return run_app_frontend(args)
        if args.op == "script" and args.script_op == "apply":
            from .script_apply import run as run_script_apply

            return run_script_apply(args)
        if args.op == "dsl" and args.dsl_op == "apply":
            from .frontend_apply import run

            return run(args)
        result = _run(args)
        if result is not None:
            command = args.direct_op if args.op == "direct" else args.op
            if command in INVENTORY_HELP and (
                args.table or (not args.json and sys.stdout.isatty())
            ):
                print(inventory_table(command, result))
            elif (
                args.op == "script"
                and args.script_op == "lint"
                and not args.json
                and sys.stdout.isatty()
            ):
                from .terminal import format_script_lint, use_color

                print(format_script_lint(result, color=use_color()))
            elif args.op == "ref" and args.ref_op == "fn" and not args.json and sys.stdout.isatty():
                from .terminal import format_ref_fn, use_color

                print(format_ref_fn(result, color=use_color()))
            elif args.op == "cache" and not args.json and sys.stdout.isatty():
                from .terminal import format_cache_report, use_color

                print(format_cache_report(args.cache_op, result, color=use_color()))
            elif args.op == "setup" and args.show and not args.json and sys.stdout.isatty():
                from .terminal import format_setup_status, use_color

                print(format_setup_status(result, color=use_color()))
            elif args.op == "connections" and not args.json and sys.stdout.isatty():
                from .inventory_setup import describe
                from .terminal import format_connections, use_color

                try:
                    default_context: dict[str, str] | None = describe()
                except ValueError:
                    default_context = None
                print(
                    format_connections(result, default_context=default_context, color=use_color())
                )
            elif args.op == "sign-ins" and not args.json and sys.stdout.isatty():
                from .terminal import format_sign_ins, use_color

                print(format_sign_ins(result, color=use_color()))
            elif (
                args.op == "qvd"
                and args.qvd_op == "schema"
                and not args.json
                and sys.stdout.isatty()
            ):
                from .terminal import format_qvd_schema, use_color

                print(format_qvd_schema(result, color=use_color()))
            elif args.op == "init" and not args.json and sys.stdout.isatty():
                from .terminal import format_init_project, use_color

                print(format_init_project(result, color=use_color()))
            elif args.op == "use" and not args.json and sys.stdout.isatty():
                from .terminal import format_use, use_color

                print(format_use(result, color=use_color()))
            elif args.op == "disconnect" and not args.json and sys.stdout.isatty():
                from .terminal import format_disconnect, use_color

                print(format_disconnect(result, color=use_color()))
            else:
                print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
        if args.op == "dsl" and args.dsl_op == "ui-run" and result["passed"] is not True:
            return 1
        if (
            args.op == "script"
            and args.script_op == "plan"
            and result["status"] == "syntax_rejected"
        ):
            return EXIT_CHECK_FAILED
        if (
            args.op == "dsl"
            and args.dsl_op == "plan"
            and result["status"] in {"conflicts", "expressions_rejected"}
        ):
            return EXIT_CHECK_FAILED
        if (
            args.op == "script"
            and args.script_op == "lineage"
            and (result["status"] == "issues" or (args.strict and result["unresolved"]))
        ):
            return EXIT_CHECK_FAILED
        if args.op == "script" and args.script_op == "lint":
            status = result.get("scope", result)["status"]
            if status == "errors" or (
                args.strict and (status == "warnings" or "reference" not in result)
            ):
                return EXIT_CHECK_FAILED
        if (
            (args.op == "script" and args.script_op == "check")
            or (args.op == "dsl" and args.dsl_op in {"validate-fields", "validate-expressions"})
        ) and result["valid"] is not True:
            return 1
    except Exception as exc:
        if not _is_user_facing_error(exc):
            raise
        if _use_terminal_diagnostics(args):
            from .terminal import diagnostic

            print(diagnostic(exc), file=sys.stderr)
        else:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    return 0


def _is_user_facing_error(exc: BaseException) -> bool:
    """Whether an exception is part of the CLI's clean error contract."""
    if isinstance(exc, (ValueError, OSError)):
        return True
    try:
        from .dsl.spec import QlikSpecError
    except ImportError:
        return False
    return isinstance(exc, QlikSpecError)


def _use_terminal_diagnostics(args: argparse.Namespace) -> bool:
    """Whether a runtime failure should read as prose instead of a JSON object.

    The earlier rule listed commands, so `qlix app check` explained itself while
    `qlix app plan` printed `{"error": …}` on the same terminal. The deciding
    question is not which command ran but where its output goes: a person reading
    a terminal gets `error:` and a hint, and anything piped, redirected or passing
    `--json` keeps the JSON error contract.
    """
    if getattr(args, "json", False):
        return False
    return sys.stdout.isatty() and sys.stderr.isatty()


if __name__ == "__main__":
    raise SystemExit(main())
