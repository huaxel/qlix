"""Browser broker arguments, without importing the broker runtime."""

from __future__ import annotations

import argparse
import os
from uuid import UUID

from .inventory_cli import INVENTORY_HELP, add_app_selector, add_inventory_options

BACKENDS = ("playwright", "terminal-browser", "chrome-cdp")


def add_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    def _add_backend_args(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument(
            "--backend",
            choices=BACKENDS,
            default=None,
            help="browser backend (default: playwright, or QLIK_BROWSER_BACKEND)",
        )
        cmd.add_argument(
            "--browser",
            default=None,
            help="terminal-browser key (e.g. 123-1) when --backend terminal-browser",
        )
        cmd.add_argument(
            "--target",
            default=None,
            help="terminal-browser CDP target ID when --backend terminal-browser",
        )

    a = sub.add_parser("connect", help="start or attach a browser SSO connection")
    a.add_argument("name")
    a.add_argument("--url", required=True)
    a.add_argument(
        "--wait",
        action="store_true",
        help="wait until sign-in completes and the connection is ready",
    )
    a.add_argument(
        "--timeout",
        type=float,
        default=300,
        help="seconds to wait with --wait (default: 300)",
    )
    a.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="seconds of inactivity before auto-logout (default: 1200, 0 disables)",
    )
    _add_backend_args(a)
    a.add_argument(
        "--frontend-write-app", type=UUID, help="allow reviewed frontend applies to this app only"
    )
    a.add_argument(
        "--frontend-retire-app",
        type=UUID,
        help="allow reviewed explicit sheet retirements on this app only",
    )
    a.add_argument(
        "--script-write-app", type=UUID, help="allow reviewed script saves to this app only"
    )
    a.add_argument(
        "--transient-reload-anchor",
        type=UUID,
        help="opt in to transient reload on this route only (requires SHA-256 pin)",
    )
    a.add_argument("--transient-reload-sha256", help="SHA-256 of exact reviewed script")
    r = sub.add_parser("reconnect", help="reopen a named browser SSO connection")
    r.add_argument("name")
    r.add_argument("--url", help="override endpoint URL (defaults to current connection URL)")
    r.add_argument(
        "--wait",
        action="store_true",
        help="wait until sign-in completes and the connection is ready",
    )
    r.add_argument(
        "--timeout",
        type=float,
        default=300,
        help="seconds to wait with --wait (default: 300)",
    )
    r.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="seconds of inactivity before auto-logout (0 disables)",
    )
    _add_backend_args(r)
    conns = sub.add_parser("connections", help="list local browser SSO connections")
    conns.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    signins = sub.add_parser(
        "sign-ins", help="recent qlix sign-ins on this host and whether each logged out"
    )
    signins.add_argument(
        "--minutes",
        type=float,
        default=60,
        help="look-back window (default: 60, about one Qlik inactivity timeout)",
    )
    signins.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    d = sub.add_parser("disconnect", help="stop a local browser SSO connection")
    d.add_argument("name", nargs="?")
    d.add_argument(
        "--logout",
        action="store_true",
        help="also request proxy logout from this connection's attached terminal-browser tab",
    )
    d.add_argument(
        "--all",
        action="store_true",
        help="disconnect all active connections and clean up stale sockets",
    )
    d.add_argument("--json", action="store_true", help="force JSON even in a terminal")
    for op in ("apps", "use", "sheets", "fields"):
        summary = INVENTORY_HELP.get(op, "Remember an app for a broker context or a PEM profile")
        a = sub.add_parser(op, help=summary, description=summary)
        if op == "use":
            # A PEM profile saves the app on disk; a broker keeps it per context.
            choice = a.add_mutually_exclusive_group()
            choice.add_argument("--connection", default=None, help="browser SSO broker name")
            choice.add_argument("--profile", help="existing PEM profile name")
            a.add_argument("app", type=UUID, metavar="APP_UUID")
            a.add_argument(
                "--context",
                default=os.getenv("QLIK_CONTEXT"),
                help="broker context to remember the app in (browser SSO only)",
            )
            a.add_argument("--json", action="store_true", help="force JSON even in a terminal")
            continue
        a.add_argument(
            "--connection",
            default=None,
            help="SSO broker name (overrides the saved default connection)",
        )
        add_app_selector(a, allow_name=op != "apps")
        add_inventory_options(a, op)
        if op == "apps":
            a.add_argument("--source", choices=("engine", "qrs"), default="engine")
        else:
            a.add_argument("--context", default=os.getenv("QLIK_CONTEXT"))
