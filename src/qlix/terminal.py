"""Human-facing text; escape untrusted control characters before printing."""

from __future__ import annotations

import math
import os
import sys
import time
from typing import Any, TextIO

_RED_BOLD = "31;1"
_GREEN_BOLD = "32;1"
_YELLOW_BOLD = "33;1"
_BOLD = "1"
_DIM = "2"


def terminal_text(text: str) -> str:
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def use_color(stream: TextIO | None = None) -> bool:
    """Honour TTY state, NO_COLOR (https://no-color.org/), and TERM=dumb."""
    target = sys.stdout if stream is None else stream
    if not target.isatty():
        return False
    if os.environ.get("NO_COLOR", "") != "":
        return False
    return os.environ.get("TERM", "") != "dumb"


def _style(text: str, code: str, *, color: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


def diagnostic(exc: ValueError | OSError) -> str:
    from .manifest import ManifestMissing
    from .policy import CredentialFileMissing, PolicyFileMissing, ProfileFileMissing

    if isinstance(exc, ManifestMissing):
        # The first command in the "Start here" list, run before `qlix init`,
        # used to be a dead end; name the step that creates the file.
        return (
            f"error: {terminal_text(str(exc))}\n"
            "hint: Run `qlix init` in this directory to create Qlikfile.toml, "
            "or pass the path to an existing one."
        )
    if isinstance(exc, PolicyFileMissing):
        return (
            f"error: {terminal_text(str(exc))}\n"
            "hint: Write a policy that binds the target to one connection, endpoint, app UUID "
            "and the operations you grant, then keep it outside the checkout "
            "($XDG_CONFIG_HOME/qlix/policy.toml, or QLIX_POLICY_FILE for CI). "
            "See `Targets, policy, and read-only preflight` in README.md."
        )
    if isinstance(exc, ProfileFileMissing):
        # The next step is writing a profile, not exporting a certificate: the
        # credential hint sent the operator to the QMC for a missing config. The
        # path follows the same XDG rule qlix reads, and the second route edits the
        # policy, because a policy-bound target cannot take --engine-url spellings.
        # Both routes name every required key: an inline target needs four, and a
        # partial list sends the operator into a second error before the first clears.
        return (
            f"error: {terminal_text(str(exc))}\n"
            "hint: Add a `[direct.NAME]` table with engine_url, cert_dir, user_directory "
            "and user_id to $XDG_CONFIG_HOME/qlix/config.toml (default ~/.config), or drop "
            "`profile` from the policy target and give it those same four keys inline. "
            "See `Read Engine metadata directly with a client certificate` in README.md."
        )
    if isinstance(exc, CredentialFileMissing):
        return (
            f"error: {terminal_text(str(exc))}\n"
            "hint: Export root.pem, client.pem and client_key.pem from the QMC into a directory "
            "outside this checkout, readable only by you, and point the profile's cert_dir there."
        )
    if isinstance(exc, OSError) and exc.filename is not None and exc.filename2 is None:
        path = terminal_text(str(exc.filename))
        if isinstance(exc, FileNotFoundError):
            return f"error: file not found: {path}\nhint: Check the path; relative paths start in the working directory."
        if isinstance(exc, PermissionError):
            return f"error: permission denied: {path}\nhint: Check that the current user can access this path."
    return f"error: {terminal_text(str(exc))}"


def format_ref_fn(result: dict[str, Any], *, color: bool = False) -> str:
    """Render a `qlix ref fn` payload for interactive terminal reading."""
    if result.get("found"):
        name = _style(terminal_text(str(result.get("name", ""))), _BOLD, color=color)
        group = str(result.get("group") or "")
        header = (
            f"{name}  {_style(f'[{terminal_text(group)}]', _DIM, color=color)}" if group else name
        )
        signature = terminal_text(str(result.get("signature") or ""))
        return f"{header}\n  {signature}" if signature else header

    query = terminal_text(str(result.get("query", "")))
    lines = [f"{_style('not found', _YELLOW_BOLD, color=color)}: {query}"]
    suggestions = result.get("suggestions") or []
    if suggestions:
        lines.append("did you mean:")
        for item in suggestions:
            name = _style(terminal_text(str(item.get("name", ""))), _BOLD, color=color)
            group = str(item.get("group") or "")
            sig = terminal_text(str(item.get("signature") or ""))
            parts = [name]
            if group:
                parts.append(_style(f"[{terminal_text(group)}]", _DIM, color=color))
            if sig:
                parts.append(sig)
            lines.append("  " + "  ".join(parts))
    return "\n".join(lines)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    label = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {label}"


def format_script_lint(result: dict[str, Any], *, color: bool = False) -> str:
    """Render a `qlix script lint` report for interactive terminal reading."""
    includes = result.get("includes")
    reports: list[dict[str, Any]] = [result]
    if isinstance(includes, list):
        reports.extend(item for item in includes if isinstance(item, dict))

    lines: list[str] = []
    total_errors = 0
    total_warnings = 0
    for report in reports:
        path = terminal_text(str(report.get("file", "")))
        counts = report.get("counts")
        if isinstance(counts, dict):
            total_errors += int(counts.get("errors", 0))
            total_warnings += int(counts.get("warnings", 0))
        findings = report.get("findings")
        if not isinstance(findings, list):
            continue
        for item in findings:
            severity_raw = str(item.get("severity", "warning"))
            severity_safe = terminal_text(severity_raw)
            sev_code = _RED_BOLD if severity_raw == "error" else _YELLOW_BOLD
            severity = _style(severity_safe, sev_code, color=color)
            code = _style(f"[{terminal_text(str(item.get('code', '')))}]", _DIM, color=color)
            line = item.get("line", 0)
            column = item.get("column", 0)
            message = terminal_text(str(item.get("message", "")))
            lines.append(f"{path}:{line}:{column}: {severity} {code} {message}")

    lineage_issues = result.get("lineageIssues")
    if isinstance(lineage_issues, list):
        for issue in lineage_issues:
            text = issue.get("message", issue) if isinstance(issue, dict) else issue
            lines.append(
                f"{_style('lineage', _YELLOW_BOLD, color=color)}: {terminal_text(str(text))}"
            )

    scope = result.get("scope")
    status_raw = str((scope if isinstance(scope, dict) else result).get("status", "unknown"))
    status_code = (
        _GREEN_BOLD if status_raw == "ok" else _RED_BOLD if status_raw == "errors" else _YELLOW_BOLD
    )
    status = _style(terminal_text(status_raw), status_code, color=color)

    reference = result.get("reference")
    ref_source = terminal_text(str(result.get("referenceSource", "none")))
    if isinstance(reference, dict):
        fn_count = reference.get("functionCount", 0)
        ref_note = f"reference: {_plural(int(fn_count), 'function')} ({ref_source})"
    else:
        ref_note = "no function reference; unknown-function and arity checks did not run"

    summary = (
        f"{status}: {_plural(total_errors, 'error')}, {_plural(total_warnings, 'warning')} "
        f"({_plural(len(reports), 'file')}; {ref_note})"
    )
    lines.append(summary)

    if result.get("includesNotVerified"):
        lines.append(
            f"{_style('note', _DIM, color=color)}: some includes were external or dynamic and were not linted"
        )

    qvd = result.get("qvdEvidence")
    if isinstance(qvd, dict):
        missing_bindings = len(qvd.get("missingBindings") or ())
        missing_prefixes = len(qvd.get("missingPrefixes") or ())
        other = int(qvd.get("otherMissingOccurrences") or 0)
        total_missing = missing_bindings + missing_prefixes + other
        if total_missing:
            lines.append(
                f"{_style('note', _DIM, color=color)}: {_plural(total_missing, 'unverified QVD source')}; "
                "pass --qvd-source or --qvd-prefix for field-type checks"
            )

    return "\n".join(lines)


def _transport_label(transport: str) -> str:
    if transport == "direct":
        return "PEM profile"
    if transport == "broker":
        return "browser SSO"
    return terminal_text(transport)


def format_setup_status(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix setup --show` for interactive terminal reading."""
    name = _style(terminal_text(str(result.get("name", ""))), _BOLD, color=color)
    transport = _transport_label(str(result.get("transport", "")))
    source = terminal_text(str(result.get("source", "")))
    lines = [f"default connection: {name} ({transport}; source: {source})"]
    app = result.get("app")
    if app:
        lines.append(f"remembered app:     {terminal_text(str(app))}")
    path = result.get("path")
    if path:
        lines.append(f"config:             {terminal_text(str(path))}")
    return "\n".join(lines)


def format_connections(
    rows: list[dict[str, Any]],
    *,
    default_context: dict[str, str] | None = None,
    color: bool = False,
) -> str:
    """Render `qlix connections` as a table marking the active default context."""
    active_broker: str | None = None
    active_direct: str | None = None
    default_source = ""
    if isinstance(default_context, dict):
        default_source = terminal_text(str(default_context.get("source", "")))
        if default_context.get("transport") == "broker":
            active_broker = default_context.get("name")
        elif default_context.get("transport") == "direct":
            active_direct = default_context.get("name")

    if not rows:
        lines = ["No active browser SSO connections."]
        if active_direct:
            name = _style(terminal_text(active_direct), _BOLD, color=color)
            lines.append(f"Default context: PEM profile {name} (source: {default_source}).")
        elif active_broker and default_source in {"setup", "environment"}:
            name = _style(terminal_text(active_broker), _BOLD, color=color)
            lines.append(f"Default context: browser SSO {name} (source: {default_source}).")
        return "\n".join(lines)

    raw_rows: list[tuple[str, str, str, str, str]] = []
    for row in rows:
        raw_name = str(row.get("name", ""))
        marker = "*" if active_broker is not None and raw_name == active_broker else " "
        name_cell = f"{marker} {terminal_text(raw_name)}"
        state_raw = str(row.get("state", ""))
        state_cell = terminal_text(state_raw)
        backend_cell = terminal_text(str(row.get("backend") or ""))
        url_cell = terminal_text(str(row.get("url") or ""))
        raw_rows.append((name_cell, state_cell, backend_cell, url_cell, state_raw))

    name_w = max(len("  NAME"), *(len(r[0]) for r in raw_rows))
    state_w = max(len("STATE"), *(len(r[1]) for r in raw_rows))
    backend_w = max(len("BACKEND"), *(len(r[2]) for r in raw_rows))

    header = f"{'  NAME':<{name_w}}  {'STATE':<{state_w}}  {'BACKEND':<{backend_w}}  URL".rstrip()
    lines = [_style(header, _BOLD, color=color)]
    for name_cell, state_cell, backend_cell, url_cell, state_raw in raw_rows:
        state_code = (
            _GREEN_BOLD
            if state_raw == "ready"
            else _RED_BOLD
            if state_raw in {"session-limit", "error"}
            else _YELLOW_BOLD
        )
        styled_state = _style(state_cell, state_code, color=color)
        # Pad state using its visible width so ANSI codes do not skew columns.
        state_pad = " " * (state_w - len(state_cell))
        line = f"{name_cell:<{name_w}}  {styled_state}{state_pad}  {backend_cell:<{backend_w}}  {url_cell}".rstrip()
        lines.append(line)

    if active_direct:
        name = _style(terminal_text(active_direct), _BOLD, color=color)
        lines.append(f"Default context: PEM profile {name} (not listed above).")
    return "\n".join(lines)


def _human_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def format_cache_report(op: str, result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix cache status|clean|prune` for interactive terminal reading."""
    path = terminal_text(str(result.get("path", "")))
    if op == "status":
        entries = int(result.get("entries", 0))
        size = _human_bytes(int(result.get("bytes", 0)))
        ttl = float(result.get("defaultTtlSeconds", 0.0))
        ttl_text = f"{ttl:g}s (QLIX_CACHE_TTL)" if ttl > 0 else "disabled (0s)"
        return "\n".join(
            (
                f"cache directory: {path}",
                f"entries:         {_plural(entries, 'entry', 'entries')} ({size})",
                f"default TTL:     {_style(ttl_text, _BOLD if ttl > 0 else _DIM, color=color)}",
            )
        )
    removed = int(result.get("removedEntries", 0))
    removed_bytes = _human_bytes(int(result.get("removedBytes", 0)))
    if op == "clean":
        verb = _style("cleaned", _GREEN_BOLD, color=color)
        return (
            f"{verb}: removed {_plural(removed, 'entry', 'entries')} ({removed_bytes}) from {path}"
        )
    remaining = int(result.get("remainingEntries", 0))
    verb = _style("pruned", _GREEN_BOLD, color=color)
    return (
        f"{verb}: removed {_plural(removed, 'entry', 'entries')} ({removed_bytes}), "
        f"{_plural(remaining, 'entry', 'entries')} remaining in {path}"
    )


def _window_label(seconds: Any) -> str:
    try:
        window = float(seconds)
    except (TypeError, ValueError):
        return "the last window"
    if not math.isfinite(window) or window <= 0:
        return "the last window"
    if window >= 120:
        return f"the last {window / 60:.0f} minutes"
    return f"the last {window:.0f} seconds"


def _local_clock(stamp: Any) -> str:
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(value):
        return ""
    return time.strftime("%H:%M", time.localtime(value))


def format_sign_ins(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix sign-ins` as recent sessions and whether each released its slot."""
    window = _window_label(result.get("since_seconds"))
    rows = result.get("sign_ins") or []
    held = int(result.get("may_hold_slots", 0))
    lines: list[str]
    if not rows:
        lines = [f"No sign-ins in {window}."]
    else:
        raw_rows: list[tuple[str, str, str, str, str]] = []
        for row in rows:
            raw_status = str(row.get("status") or "")
            raw_rows.append(
                (
                    _local_clock(row.get("time")),
                    terminal_text(raw_status),
                    terminal_text(str(row.get("backend") or "")),
                    terminal_text(str(row.get("endpoint") or "")),
                    raw_status,
                )
            )

        when_w = max(len("TIME"), *(len(r[0]) for r in raw_rows))
        status_w = max(len("STATUS"), *(len(r[1]) for r in raw_rows))
        backend_w = max(len("BACKEND"), *(len(r[2]) for r in raw_rows))

        summary = f"{_plural(len(raw_rows), 'sign-in')} in {window}"
        summary += (
            f"; {_plural(held, 'session')} may still hold a slot."
            if held
            else "; every slot was released."
        )
        lines = [summary, ""]
        header = (
            f"{'TIME':<{when_w}}  {'STATUS':<{status_w}}  {'BACKEND':<{backend_w}}  ENDPOINT"
        ).rstrip()
        lines.append(_style(header, _BOLD, color=color))
        for when, status_cell, backend_cell, endpoint_cell, raw_status in raw_rows:
            code = (
                _GREEN_BOLD
                if raw_status == "logged out"
                else _BOLD
                if raw_status == "open"
                else _YELLOW_BOLD
            )
            styled_status = _style(status_cell, code, color=color)
            status_pad = " " * (status_w - len(status_cell))
            lines.append(
                f"{when:<{when_w}}  {styled_status}{status_pad}  "
                f"{backend_cell:<{backend_w}}  {endpoint_cell}".rstrip()
            )

    limits = result.get("session_limit_events") or []
    terminal_logouts = result.get("terminal_browser_logouts") or []
    if limits or terminal_logouts:
        lines.append("")
    if limits:
        lines.append(
            _style(
                f"{_plural(len(limits), 'session-limit event')} in this window.",
                _YELLOW_BOLD,
                color=color,
            )
        )
    if terminal_logouts:
        lines.append(
            _style(
                f"{_plural(len(terminal_logouts), 'terminal-browser logout')} recorded; "
                "qlix does not log those tabs out, so only their logouts appear here.",
                _DIM,
                color=color,
            )
        )
    log = str(result.get("log") or "")
    if log:
        lines.append(_style(f"Log: {terminal_text(log)}", _DIM, color=color))
    return "\n".join(lines)


def format_qvd_schema(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix qvd schema` as a field/type table or a write confirmation."""
    if "output" in result:
        count = int(result.get("fieldCount", 0))
        verb = _style("wrote", _GREEN_BOLD, color=color)
        return f"{verb} {_plural(count, 'field')} to {terminal_text(str(result['output']))}"

    fields = result.get("fields") or []
    if not fields:
        return "0 fields"

    raw_rows = [
        (terminal_text(str(item.get("name") or "")), terminal_text(str(item.get("type") or "")))
        for item in fields
    ]
    name_w = max(len("FIELD"), *(len(r[0]) for r in raw_rows))
    lines = [_plural(len(raw_rows), "field"), ""]
    lines.append(_style(f"{'FIELD':<{name_w}}  TYPE", _BOLD, color=color))
    for name_cell, type_cell in raw_rows:
        styled_type = _style(type_cell, _DIM, color=color) if type_cell else ""
        lines.append(f"{name_cell:<{name_w}}  {styled_type}".rstrip())
    return "\n".join(lines)


def format_init_project(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix init` as created starter files and the offline next step."""
    directory = terminal_text(str(result.get("directory") or "."))
    created = [terminal_text(str(name)) for name in (result.get("created") or [])]
    verb = _style("Initialized", _GREEN_BOLD, color=color)
    lines = [f"{verb} Qlik project in {directory}"]
    plus = _style("+", _GREEN_BOLD, color=color)
    for name in created:
        lines.append(f"  {plus} {name}")
    next_step = terminal_text(str(result.get("nextStep") or ""))
    if next_step:
        lines.append("")
        lines.append(f"{_style('Next:', _BOLD, color=color)} {next_step}")
    return "\n".join(lines)


def format_app_check(report: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix app check` as a human summary without softening `not_verified`."""
    status = str(report.get("status") or "failed")
    mode = terminal_text(str(report.get("mode") or "offline"))
    manifest_info = report.get("manifest") or {}
    manifest_path = terminal_text(str(manifest_info.get("path") or "Qlikfile.toml"))
    target_info = report.get("target")
    summary = report.get("summary") or {}
    passed = report.get("passed") or []
    failed = report.get("failed") or []
    not_verified = report.get("not_verified") or []

    badge_text, badge_code = {
        "passed": ("PASSED", _GREEN_BOLD),
        "failed": ("FAILED", _RED_BOLD),
        "not_verified": ("NOT VERIFIED", _YELLOW_BOLD),
    }.get(status, (terminal_text(status).upper(), _YELLOW_BOLD))
    badge = _style(badge_text, badge_code, color=color)

    scope = mode
    if isinstance(target_info, dict) and target_info.get("name"):
        tname = terminal_text(str(target_info["name"]))
        transport = terminal_text(str(target_info.get("transport") or ""))
        conn = terminal_text(str(target_info.get("connection") or ""))
        via = f" via {transport}:{conn}" if transport and conn else ""
        scope = f"{mode} target {tname!r}{via}"
    elif manifest_info.get("target"):
        scope = f"{mode} target {terminal_text(str(manifest_info['target']))!r}"

    counts = (
        f"{int(summary.get('passed', len(passed)))} passed, "
        f"{int(summary.get('failed', len(failed)))} failed, "
        f"{int(summary.get('not_verified', len(not_verified)))} not verified"
    )
    lines = [f"{badge} ({scope}): {manifest_path} — {counts}"]

    entries: list[tuple[str, str, str, str, list[str]]] = []
    for tag, code, bucket in (
        ("FAIL", _RED_BOLD, failed),
        ("UNVERIFIED", _YELLOW_BOLD, not_verified),
        ("PASS", _GREEN_BOLD, passed),
    ):
        for item in bucket:
            if not isinstance(item, dict):
                continue
            check_id = terminal_text(str(item.get("id") or ""))
            detail = terminal_text(str(item.get("detail") or ""))
            locs = [terminal_text(str(loc)) for loc in (item.get("locations") or [])]
            entries.append((tag, code, check_id, detail, locs))

    if entries:
        lines.append("")
        tag_w = max(len(e[0]) for e in entries)
        id_w = max(len(e[2]) for e in entries)
        for tag, code, check_id, detail, locs in entries:
            styled_tag = _style(tag, code, color=color)
            tag_pad = " " * (tag_w - len(tag))
            lines.append(f"{styled_tag}{tag_pad}  {check_id:<{id_w}}  {detail}".rstrip())
            if locs:
                indent = " " * (tag_w + 2)
                loc_text = f"locations: {', '.join(locs)}"
                lines.append(f"{indent}{_style(loc_text, _DIM, color=color)}")

    return "\n".join(lines)


def format_use(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix use` as a one-line confirmation for a context or PEM profile."""
    app = terminal_text(str(result.get("app") or ""))
    verb = _style("Remembered", _GREEN_BOLD, color=color)
    if "context" in result:
        ctx = _style(terminal_text(str(result["context"])), _BOLD, color=color)
        return f"{verb} app {app} for context {ctx}."
    name = _style(terminal_text(str(result.get("name") or "")), _BOLD, color=color)
    return f"{verb} app {app} for PEM profile {name}."


def format_disconnect(result: dict[str, Any], *, color: bool = False) -> str:
    """Render `qlix disconnect` (single connection or `--all`) for interactive reading."""
    if "disconnected" in result:
        disconnected = result.get("disconnected") or []
        cleaned = [terminal_text(str(name)) for name in (result.get("cleaned") or [])]
        busy = [terminal_text(str(name)) for name in (result.get("busy") or [])]
        if not disconnected and not cleaned and not busy:
            return "No local browser SSO connections to disconnect."
        lines: list[str] = []
        if disconnected:
            names: list[str] = []
            for item in disconnected:
                if not isinstance(item, dict):
                    continue
                label = terminal_text(str(item.get("disconnecting") or ""))
                if not item.get("stopped", False):
                    label += " (still stopping)"
                names.append(label)
            verb = _style("Disconnected", _GREEN_BOLD, color=color)
            lines.append(f"{verb} {_plural(len(disconnected), 'connection')}: {', '.join(names)}")
        if cleaned:
            lines.append(f"Cleaned {_plural(len(cleaned), 'stale socket')}: {', '.join(cleaned)}")
        if busy:
            lines.append(
                _style(
                    f"Skipped {_plural(len(busy), 'busy connection')}: {', '.join(busy)}",
                    _YELLOW_BOLD,
                    color=color,
                )
            )
        return "\n".join(lines)

    name = terminal_text(str(result.get("disconnecting") or ""))
    stopped = bool(result.get("stopped", False))
    verb = (
        _style("Disconnected", _GREEN_BOLD, color=color)
        if stopped
        else _style("Disconnecting", _YELLOW_BOLD, color=color)
    )
    suffix = "" if stopped else " (still stopping)"
    logout_note = ""
    if "proxy_logout_acknowledged" in result:
        logout_note = (
            "; proxy logout acknowledged"
            if result["proxy_logout_acknowledged"]
            else "; proxy logout unconfirmed"
        )
    return f"{verb} {name}{suffix}{logout_note}."
