"""Static, offline QVS load-script analysis: tables, inputs, outputs, variables.

Best-effort text analysis. It reports what the literal script states; it is not
a QVS compiler, does not expand macros, and never contacts an Engine.
"""

from __future__ import annotations

import glob
import re
from bisect import bisect_right
from collections.abc import Callable
from pathlib import Path
from typing import Any

_MAX_INCLUDE_DEPTH = 24

LIMITATIONS = [
    "Static text analysis only: no Engine syntax check, reload, or data validation.",
    "Dynamic $(variable) expansions, macros and generated statements are not resolved.",
    "Only literal INCLUDE paths are followed; include cycles are reported, not broken silently.",
    "CONNECT details are deliberately not echoed, so credentials never reach the report.",
]

_LABEL_RE = re.compile(r"(?m)^[ \t]*(?:\[([^\]\n]{1,200})\]|([A-Za-z_][\w.]{0,199}))[ \t]*:")
_DATA_PREFIX = (
    r"(?:(?:NOCONCATENATE|UNQUALIFIED|MAPPING|SEMI|ANTI|JOIN|KEEP|LEFT|RIGHT|INNER|OUTER|FULL"
    r"|REPLACE|ADD|MERGE|BUFFER)\b"
    r"|CONCATENATE(?:\s*\([^)]{0,200}\))?|HIERARCHY\s*\([^)]{0,200}\))\s*"
)
_DATA_AFTER_LABEL_RE = re.compile(
    rf"\s*(?:{_DATA_PREFIX})*(?:LOAD|SELECT|SQL\s+SELECT)\b", re.IGNORECASE
)
_CONDITION_PREFIX = r"\s*(?:IF\b[^;]{0,400}?\bTHEN\s+|ELSEIF\b[^;]{0,400}?\bTHEN\s+|ELSE\s+|DO\s+)?"
_STATEMENT_LABEL_RE = re.compile(
    rf"{_CONDITION_PREFIX}(?:\[([^\]\n]{{1,200}})\]|([A-Za-z_][\w.]{{0,199}}))[ \t]*:"
)
_LEADING_RE = re.compile(
    rf"{_CONDITION_PREFIX}(?:LIB\s+)?(INCLUDE|BINARY|CONNECT|STORE)\b", re.IGNORECASE
)
_DATA_ANYWHERE_RE = re.compile(r"\b(?:LOAD|SELECT|RESIDENT|FROM)\b", re.IGNORECASE)
_INTO_RE = re.compile(r"\bINTO\b", re.IGNORECASE)
_FROM_RE = re.compile(r"\bFROM\b", re.IGNORECASE)
_RESIDENT_RE = re.compile(r"\bRESIDENT\b", re.IGNORECASE)
_SQL_SELECT_RE = re.compile(r"\bSQL\b[^;]*?\bSELECT\b", re.IGNORECASE | re.DOTALL)
_ASSIGN_RE = re.compile(
    r"(?im)(?:^[ \t]*|(?<=;)[ \t]*|\bTHEN[ \t]+|\bELSE[ \t]+)(?:SET|LET)[ \t]+"
    r"([A-Za-z_][\w.]*)[ \t]*="
)
_USE_RE = re.compile(r"\$\(\s*([A-Za-z_][\w.]*)\s*\)")
_INCLUDE_EXPANSION_RE = re.compile(r"\$\(\s*(Must_Include|Include)\s*=", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\s;,()\[\]]+")
_VARIABLE_EXTENSIONS = {
    ".qvd": "qvd",
    ".csv": "file",
    ".txt": "file",
    ".tsv": "file",
    ".xlsx": "file",
    ".xlsm": "file",
    ".xls": "file",
    ".json": "file",
    ".parquet": "file",
    ".qvf": "binary",
    ".qvw": "binary",
}


class LineageError(ValueError):
    """Raised for unreadable input; never for a merely imperfect script."""


def _opens_literal(source: str, index: int) -> bool:
    """A quote starts a literal only where a literal can start.

    Qlik's ``TRACE``/``REM`` text is unquoted prose, so a French apostrophe
    (``l'indice``) must not be treated as the start of a string.
    """
    if index == 0:
        return True
    previous = source[index - 1]
    return not (previous.isalnum() or previous == "_")


def _mask(source: str, *, blank_expansions: bool = True, blank_strings: bool = True) -> str:
    """Blank comments, quoted content and expansions as asked, preserving offsets.

    Expansions are real inside a string, so callers that look for ``$(...)``
    uses ask for a mask that blanks comments only.
    """
    out = list(source)
    index, length = 0, len(source)

    def blank(start: int, stop: int) -> None:
        for position in range(start, stop):
            if source[position] != "\n":
                out[position] = " "

    while index < length:
        character = source[index]
        if (
            character == "/"
            and source.startswith("//", index)
            and not (index and source[index - 1] == ":")
        ):
            stop = source.find("\n", index)
            stop = length if stop < 0 else stop
            blank(index, stop)
            index = stop
        elif character == "/" and source.startswith("/*", index):
            stop = source.find("*/", index + 2)
            stop = length if stop < 0 else stop + 2
            blank(index, stop)
            index = stop
        elif character in "'\"" and _opens_literal(source, index):
            if not blank_strings:
                quote, cursor = character, index + 1
                while cursor < length:
                    if source[cursor] == "\\" and cursor + 1 < length:
                        cursor += 2
                        continue
                    if source[cursor] == quote:
                        break
                    cursor += 1
                index = min(cursor + 1, length)
                continue
            quote, cursor = character, index + 1
            while cursor < length:
                if source[cursor] == "\\" and cursor + 1 < length:
                    cursor += 2
                    continue
                if source[cursor] == quote:
                    break
                cursor += 1
            if cursor < length:
                blank(index + 1, cursor)
                cursor += 1
            index = cursor
        elif character == "[":
            stop = source.find("]", index + 1)
            stop = length if stop < 0 else stop
            blank(index + 1, stop)
            index = stop + 1
        elif blank_expansions and source.startswith("$(", index):
            depth, cursor = 1, index + 2
            while cursor < length and depth:
                depth += source[cursor] == "("
                depth -= source[cursor] == ")"
                cursor += 1
            blank(index + 2, cursor - 1)
            index = cursor
        else:
            index += 1
    return "".join(out)


def _unclosed_delimiter(source: str) -> tuple[str, int] | None:
    """Return the kind and offset of an unterminated string, bracket or comment."""
    index, length = 0, len(source)
    while index < length:
        character = source[index]
        if character == "/" and source.startswith("//", index):
            newline = source.find("\n", index)
            index = length if newline < 0 else newline
        elif character == "/" and source.startswith("/*", index):
            stop = source.find("*/", index + 2)
            if stop < 0:
                return ("block comment", index)
            index = stop + 2
        elif character in "'\"" and _opens_literal(source, index):
            quote, cursor = character, index + 1
            while cursor < length:
                if source[cursor] == "\\" and cursor + 1 < length:
                    cursor += 2
                    continue
                if source[cursor] == quote:
                    break
                cursor += 1
            if cursor >= length:
                return ("string", index)
            index = cursor + 1
        elif character == "[":
            stop = source.find("]", index + 1)
            if stop < 0:
                return ("bracket", index)
            index = stop + 1
        else:
            index += 1
    return None


def _line_starts(text: str) -> list[int]:
    starts = [0]
    starts.extend(match.end() for match in re.finditer("\n", text))
    return starts


def _line_of(starts: list[int], offset: int) -> int:
    return bisect_right(starts, offset)


def _statements(masked: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start, index, length = 0, 0, len(masked)
    while index < length:
        if masked[index] == ";":
            spans.append((start, index + 1))
            start = index + 1
        index += 1
    if masked[start:].strip():
        spans.append((start, length))
    return spans


def _skip_spaces(masked: str, index: int) -> int:
    while index < len(masked) and masked[index].isspace():
        index += 1
    return index


def _read_token(raw: str, masked: str, index: int) -> tuple[str | None, int, str]:
    """Read one source target. Returns (value, next index, quoting)."""
    index = _skip_spaces(masked, index)
    if index >= len(masked):
        return None, index, ""
    character = raw[index]
    if character == "[":
        stop = raw.find("]", index + 1)
        if stop < 0:
            return None, len(raw), ""
        return raw[index + 1 : stop].strip(), stop + 1, "bracket"
    if raw.startswith("$(", index):
        depth, cursor = 0, index
        while cursor < len(raw):
            if raw[cursor] == "(":
                depth += 1
            elif raw[cursor] == ")":
                depth -= 1
                if depth == 0:
                    cursor += 1
                    break
            cursor += 1
        return raw[index:cursor], cursor, "expression"
    if character in "'\"" and _opens_literal(raw, index):
        cursor = index + 1
        while cursor < len(raw):
            if raw[cursor] == character:
                break
            cursor += 1
        if cursor >= len(raw):
            return None, len(raw), ""
        return raw[index + 1 : cursor].strip(), cursor + 1, "string"
    match = _WORD_RE.match(masked, index)
    if match is None:
        return None, index, ""
    return match.group(0), match.end(), ""


def _expansion_argument(source: str, start: int) -> tuple[str, int]:
    """Return the value of ``$(Keyword=value)`` and the offset of its value."""
    depth, cursor = 0, start
    while cursor < len(source):
        if source[cursor] == "(":
            depth += 1
        elif source[cursor] == ")":
            depth -= 1
            if depth == 0:
                break
        cursor += 1
    opening = source.find("(", start)
    equals = source.find("=", opening + 1, cursor)
    if opening < 0 or equals < 0:
        return "", start
    return source[equals + 1 : cursor], equals + 1


def _read_qualifiers(raw: str, index: int) -> list[str]:
    index = _skip_spaces(raw, index)
    if index >= len(raw) or raw[index] != "(":
        return []
    stop = raw.find(")", index + 1)
    if stop < 0:
        return []
    return [part.strip().lower() for part in raw[index + 1 : stop].split(",") if part.strip()]


def _classify(target: str, qualifiers: list[str]) -> str:
    lowered = target.lower()
    if lowered.startswith("lib://"):
        base = lowered.rsplit(".", 1)[-1] if "." in lowered else ""
        suffix = f".{base}" if base else ""
        return _VARIABLE_EXTENSIONS.get(suffix, "library")
    for qualifier in qualifiers:
        if qualifier in {"qvd", "ooxml", "txt", "csv", "fixed", "html", "xml", "json", "parquet"}:
            return _VARIABLE_EXTENSIONS.get(f".{qualifier}", "file")
    suffix = "." + lowered.rsplit(".", 1)[-1] if "." in lowered else ""
    return _VARIABLE_EXTENSIONS.get(suffix, "file")


class _Analysis:
    def __init__(
        self, *, follow_includes: bool = True, on_include: Callable[[Path, str], None] | None = None
    ) -> None:
        self.files: list[str] = []
        self.tables: list[dict[str, Any]] = []
        self.inputs: list[dict[str, Any]] = []
        self.outputs: list[dict[str, Any]] = []
        self.includes: list[dict[str, Any]] = []
        self.declared: list[dict[str, Any]] = []
        self.uses: list[dict[str, Any]] = []
        self.residents: list[dict[str, Any]] = []
        self.issues: list[dict[str, Any]] = []
        self.unresolved: list[dict[str, Any]] = []
        self._labels: dict[str, dict[str, Any]] = {}
        self._walked: set[Path] = set()
        self._follow_includes = follow_includes
        self._on_include = on_include
        self._root: Path | None = None

    def issue(self, code: str, detail: str, file: str, line: int) -> None:
        self.issues.append({"code": code, "detail": detail, "file": file, "line": line})

    def walk(self, path: Path, stack: tuple[Path, ...], display: str) -> None:
        try:
            source = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LineageError(f"Cannot read script {display}: {exc}") from exc
        if len(stack) > 1 and self._on_include is not None:
            self._on_include(path, source)
        self.walked(source, path, stack, display)

    def walked(self, source: str, path: Path, stack: tuple[Path, ...], display: str) -> None:
        self.files.append(display)
        source = source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        masked = _mask(source)
        visible = _mask(source, blank_expansions=False, blank_strings=False)
        starts = _line_starts(masked)
        unclosed = _unclosed_delimiter(source)
        if unclosed is not None:
            kind, offset = unclosed
            self.issue(
                "unclosed_delimiter",
                f"unclosed {kind} swallows the rest of the script",
                display,
                _line_of(starts, offset),
            )
        for match in _LABEL_RE.finditer(masked):
            bracketed = match.group(1) is not None
            label = match.group(1) if bracketed else match.group(2)
            position = match.start(1) if bracketed else match.start(2)
            if _DATA_AFTER_LABEL_RE.match(masked[match.end() :]):
                self._register_table(label.strip(), display, _line_of(starts, position))
        for match in _ASSIGN_RE.finditer(masked):
            self.declared.append(
                {"name": match.group(1), "file": display, "line": _line_of(starts, match.start(1))}
            )
        for start, stop in _statements(masked):
            self._statement(
                source[start:stop], masked[start:stop], path, stack, display, starts, start
            )
        for match in _USE_RE.finditer(source):
            if visible[match.start()] != "$":
                continue
            self.uses.append(
                {
                    "name": match.group(1),
                    "file": display,
                    "line": _line_of(starts, match.start()),
                }
            )
        for match in _INCLUDE_EXPANSION_RE.finditer(source):
            if visible[match.start()] != "$":
                continue
            value, offset = _expansion_argument(source, match.start())
            self._include_target(
                value, path, stack, display, _line_of(starts, offset), "$(Include=...)"
            )

    def _statement(
        self,
        raw: str,
        masked: str,
        path: Path,
        stack: tuple[Path, ...],
        display: str,
        starts: list[int],
        base: int,
    ) -> None:
        if not masked.strip():
            return

        def at(index: int) -> int:
            return _line_of(starts, base + index)

        label = _STATEMENT_LABEL_RE.match(masked)
        if label is not None and _DATA_AFTER_LABEL_RE.match(masked[label.end() :]):
            bracketed = label.group(1) is not None
            self._register_table(
                (label.group(1) if bracketed else label.group(2)).strip(),
                display,
                at(label.start(1) if bracketed else label.start(2)),
            )

        lead = _LEADING_RE.match(masked)
        if lead is not None:
            kind = lead.group(1).upper()
            if kind == "INCLUDE":
                value, _, _ = _read_token(raw, masked, lead.end())
                if not value:
                    self.issue(
                        "include_unreadable",
                        "INCLUDE has no readable path",
                        display,
                        at(lead.start(1)),
                    )
                else:
                    self._include_target(
                        value, path, stack, display, at(lead.start(1)), f"INCLUDE {value}"
                    )
                return
            if kind == "CONNECT":
                self.inputs.append(
                    {
                        "kind": "connect",
                        "target": "<redacted>",
                        "dynamic": False,
                        "file": display,
                        "line": at(lead.start(1)),
                    }
                )
                return
            if kind == "BINARY":
                value, _, _ = _read_token(raw, masked, lead.end())
                if value:
                    self.inputs.append(
                        {
                            "kind": "binary",
                            "target": value,
                            "dynamic": "$(" in value,
                            "file": display,
                            "line": at(lead.start(1)),
                        }
                    )
                return
            if kind == "STORE":
                depends, _, _ = _read_token(raw, masked, lead.end())
                into = _INTO_RE.search(masked, lead.end())
                value, stop = None, lead.end()
                if into is not None:
                    value, stop, _ = _read_token(raw, masked, into.end())
                if value:
                    self.outputs.append(
                        {
                            "table": depends,
                            "target": value,
                            "kind": _classify(value, _read_qualifiers(raw, stop)),
                            "dynamic": "$(" in value,
                            "file": display,
                            "line": at(lead.start(1)),
                        }
                    )
                return
        if not _DATA_ANYWHERE_RE.search(masked):
            return
        server_side_sql = _SQL_SELECT_RE.search(masked) is not None
        for from_match in _FROM_RE.finditer(masked):
            value, stop, quoting = _read_token(raw, masked, from_match.end())
            if not value:
                continue
            if quoting == "" and not server_side_sql and not any(ch in value for ch in "./\\"):
                # A bare word is a source only when it looks like a path; this keeps
                # `DROP FIELD x FROM table` and a field named `From` out of the inputs.
                continue
            qualifiers = _read_qualifiers(raw, stop)
            kind = "sql" if server_side_sql else _classify(value, qualifiers)
            self.inputs.append(
                {
                    "kind": kind,
                    "target": value,
                    "dynamic": "$(" in value,
                    "file": display,
                    "line": at(from_match.start()),
                }
            )
        for resident in _RESIDENT_RE.finditer(masked):
            value, _, _ = _read_token(raw, masked, resident.end())
            if value:
                self.residents.append(
                    {"name": value, "file": display, "line": at(resident.start())}
                )

    def _register_table(self, label: str, display: str, line: int) -> None:
        key = label.lower()
        if key in self._labels:
            # Repeating a label is legal QVS (it concatenates into the same table).
            return
        entry = {"name": label, "file": display, "line": line}
        self._labels[key] = entry
        self.tables.append(entry)

    def _include_target(
        self,
        value: str,
        path: Path,
        stack: tuple[Path, ...],
        display: str,
        line: int,
        label: str,
    ) -> None:
        value = value.strip().strip("'\"[]").strip()
        if not value:
            self.issue("include_unreadable", f"{label} has no readable path", display, line)
            return
        if not self._follow_includes:
            self.includes.append(
                {
                    "target": value,
                    "status": "not_followed",
                    "resolved": None,
                    "file": display,
                    "line": line,
                }
            )
            return
        if "$(" in value:
            self.includes.append(
                {
                    "target": value,
                    "status": "dynamic",
                    "resolved": None,
                    "file": display,
                    "line": line,
                }
            )
            return
        if value.startswith("lib://"):
            self.includes.append(
                {
                    "target": value,
                    "status": "external",
                    "resolved": None,
                    "file": display,
                    "line": line,
                }
            )
            return
        pattern = value if Path(value).is_absolute() else str(path.parent / value)
        literal = Path(pattern)
        if literal.is_file():
            matched = [literal]
        elif any(ch in value for ch in "*?["):
            matched = [Path(found) for found in sorted(glob.glob(pattern))]
        else:
            matched = [literal]
        if not matched:
            self.issue("missing_include", f"{label} matches no file", display, line)
            self.includes.append(
                {
                    "target": value,
                    "status": "missing",
                    "resolved": None,
                    "file": display,
                    "line": line,
                }
            )
            return
        for candidate in matched:
            resolved = candidate.resolve()
            if not resolved.is_file():
                self.issue("missing_include", f"{label} is not a file", display, line)
                self.includes.append(
                    {
                        "target": value,
                        "status": "missing",
                        "resolved": None,
                        "file": display,
                        "line": line,
                    }
                )
                continue
            self.includes.append(
                {
                    "target": value,
                    "status": "resolved",
                    "resolved": str(resolved),
                    "file": display,
                    "line": line,
                }
            )
            if self._root is not None and not resolved.is_relative_to(self._root):
                self.includes[-1] = {
                    "target": value,
                    "status": "external",
                    "resolved": None,
                    "file": display,
                    "line": line,
                }
                continue
            if resolved in stack:
                self.issue(
                    "include_cycle",
                    f"{label} re-enters a file already being analyzed",
                    display,
                    line,
                )
                continue
            if len(stack) >= _MAX_INCLUDE_DEPTH:
                self.issue(
                    "include_depth_exceeded",
                    f"{label} nests deeper than {_MAX_INCLUDE_DEPTH} includes",
                    display,
                    line,
                )
                continue
            if resolved in self._walked:
                continue
            self._walked.add(resolved)
            try:
                self.walk(resolved, (*stack, resolved), str(resolved))
            except LineageError as exc:
                self.issue("include_unreadable", str(exc), display, line)

    def report(self) -> dict[str, Any]:
        labels = {entry["name"].lower() for entry in self.tables}
        for resident in self.residents:
            if resident["name"].lower() not in labels:
                self.unresolved.append(
                    {
                        "kind": "table",
                        "name": resident["name"],
                        "detail": "RESIDENT names no LOAD label in the analyzed files",
                        "file": resident["file"],
                        "line": resident["line"],
                    }
                )
        declared = {entry["name"].lower() for entry in self.declared}
        undefined: list[dict[str, Any]] = []
        seen: set[tuple[str, int, str]] = set()
        for use in self.uses:
            key = (use["file"], use["line"], use["name"])
            if use["name"].lower() in declared or key in seen:
                continue
            seen.add(key)
            undefined.append(use)
            self.unresolved.append(
                {
                    "kind": "variable",
                    "name": use["name"],
                    "detail": "no SET or LET declares this variable in the analyzed files",
                    "file": use["file"],
                    "line": use["line"],
                }
            )

        def order(item: dict[str, Any]) -> tuple[Any, ...]:
            return (item["file"], item["line"], str(item.get("target", item.get("name"))))

        status = "issues" if self.issues else ("unresolved" if self.unresolved else "ok")
        return {
            "schemaVersion": 1,
            "status": status,
            "files": sorted(self.files),
            "tables": sorted(self.tables, key=lambda item: (item["file"], item["line"])),
            "inputs": sorted(self.inputs, key=order),
            "outputs": sorted(self.outputs, key=order),
            "includes": sorted(self.includes, key=order),
            "variables": {
                "declared": sorted(
                    self.declared, key=lambda item: (item["name"], item["file"], item["line"])
                ),
                "undeclared": sorted(
                    undefined, key=lambda item: (item["name"], item["file"], item["line"])
                ),
            },
            "issues": sorted(
                self.issues, key=lambda item: (item["file"], item["line"], item["code"])
            ),
            "unresolved": sorted(
                self.unresolved,
                key=lambda item: (item["kind"], item["name"], item["file"], item["line"]),
            ),
            "limitations": LIMITATIONS,
        }


def analyze_path(
    path: Path,
    *,
    follow_includes: bool = True,
    root: Path | None = None,
    on_include: Callable[[Path, str], None] | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Analyze one script, optionally following literal INCLUDE paths.

    With ``root``, an include that resolves outside that directory is reported
    as ``external`` instead of being read, which keeps a manifest check inside
    the tracked tree. ``on_include`` receives each successfully read child privately.
    """
    resolved = path.resolve()
    if not resolved.is_file():
        raise LineageError(f"Script is not a readable file: {path}")
    analysis = _Analysis(follow_includes=follow_includes, on_include=on_include)
    if root is not None:
        analysis._root = root.resolve()
    analysis._walked.add(resolved)
    if source is None:
        analysis.walk(resolved, (resolved,), str(resolved))
    else:
        analysis.walked(source, resolved, (resolved,), str(resolved))
    return analysis.report()


def run(args: Any) -> dict[str, Any]:
    report = analyze_path(args.file, follow_includes=not args.no_follow_includes)
    report["strict"] = bool(args.strict)
    return report
