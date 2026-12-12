"""Human-facing text; escape untrusted control characters before printing."""

from __future__ import annotations

import os
import sys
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
