"""Offline structural lint for QVS load scripts.

Three checks, all deterministic and connection-free:

* a function call the Engine catalogue does not list (warning, with a nearest
  name), plus an argument-count check when its signature can be read;
* ``Num#``/``Date#``/``Timestamp#``/``Time#`` applied to a field the QVD header
  already types as numeric or date (the failure mode that silently yields nulls);
* QVD headers qlix could not read, reported as notes rather than findings.

This is not a QVS parser and never claims a syntax verdict: text analysis is
best-effort, so anything uncertain stays a warning or a note.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .qvd_header import FieldType, QvdHeader, QvdHeaderError, read_qvd_header, read_qvd_schema
from .reference import Reference, parse_arity

Severity = Literal["error", "warning"]

SCHEMA_VERSION = 1
KIND = "qlix/script-lint"

LIMITATIONS = [
    "Static text analysis only: no Engine syntax check, reload, or data validation.",
    "Dynamic $(variable) expansions are not resolved; calls with them are not checked for arity or argument types.",
    "RESIDENT type evidence is limited to direct field passthrough from a simple preceding LOAD.",
    "Field types come only from readable QVD headers; lib:// sources need explicit bindings.",
    "A function absent from both the reference and the script-function list is a warning.",
]

#: Script functions that the Engine catalogue has been observed to omit.
#: Deliberately small: an omission here only produces a warning, never a pass.
SCRIPT_ONLY_FUNCTIONS = frozenset(
    name.lower()
    for name in (
        "QvdCreateTime",
        "QvdFieldName",
        "QvdNoOfFields",
        "QvdNoOfRecords",
        "QvdTableName",
        "Exists",
        "Attribute",
        "ConnectString",
        "FieldIndex",
        "FieldValue",
        "FieldValueCount",
        "FieldNumber",
        "NoOfFields",
        "NoOfTables",
        "ApplyMap",
        "MapSubstring",
        "Lookup",
        "Peek",
        "Previous",
        "IterNo",
        "RecNo",
        "RowNo",
        "NoOfRows",
    )
)

#: Statement and prefix keywords that are not function calls even when a
#: parenthesized list follows them.
_KEYWORDS = frozenset(
    name.upper()
    for name in (
        "LOAD",
        "SELECT",
        "FROM",
        "WHERE",
        "RESIDENT",
        "INLINE",
        "GROUP",
        "ORDER",
        "BY",
        "JOIN",
        "KEEP",
        "CONCATENATE",
        "NOCONCATENATE",
        "STORE",
        "DROP",
        "RENAME",
        "SET",
        "LET",
        "THEN",
        "ELSE",
        "ELSEIF",
        "END",
        "DO",
        "LOOP",
        "FOR",
        "NEXT",
        "SUB",
        "CALL",
        "SWITCH",
        "CASE",
        "DEFAULT",
        "TRACE",
        "EXIT",
        "SLEEP",
        "BINARY",
        "INCLUDE",
        "LIB",
        "UNQUALIFIED",
        "MAPPING",
        "SEMI",
        "ANTI",
        "INNER",
        "OUTER",
        "FULL",
        "HIERARCHY",
        "BUFFER",
        "CROSSTABLE",
        "GENERIC",
        "INTERVALMATCH",
        "SQL",
        "WITH",
        "WHEN",
        "AND",
        "OR",
        "NOT",
        "LIKE",
        "IS",
        "MINUS",
        "INTERSECT",
        "UNION",
        "SAMPLE",
        "FIRST",
        "LAST",
        "EVERY",
        "WHILE",
        "UNTIL",
        "STEP",
        "AS",
        "TOTAL",
        "DISTINCT",
    )
)

_INTERPRET_FUNCTIONS = frozenset({"num#", "date#", "timestamp#", "time#"})
_NUMERIC_FAMILY: frozenset[FieldType] = frozenset(
    {"numeric", "date", "timestamp", "time", "interval"}
)
_MODIFIERS = frozenset({"TOTAL", "DISTINCT", "NODISTINCT"})

_IDENT_START = re.compile(r"[A-Za-z_]")
_IDENT_BODY = re.compile(r"[A-Za-z0-9_#.]")
_NUMBER = re.compile(r"\d+(?:\.\d*)?(?:[eE][+-]?\d+)?")


@dataclass(frozen=True)
class Token:
    """One lexical unit, with the position a finding can point at."""

    kind: Literal["ident", "number", "string", "bracket", "punct"]
    value: str
    line: int
    column: int
    start: int
    end: int


@dataclass(frozen=True)
class Call:
    """A function call found in the script text."""

    name: str
    line: int
    column: int
    arguments: tuple[tuple[Token, ...], ...]
    has_expansion: bool


@dataclass(frozen=True)
class Finding:
    """One lint result."""

    code: str
    severity: Severity
    line: int
    column: int
    message: str

    def as_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "line": self.line,
            "column": self.column,
            "message": self.message,
        }


_FieldTypes = dict[str, FieldType]


def tokenize(text: str) -> list[Token]:
    """Split QVS text into identifiers, strings, bracket names, numbers and punctuation."""
    tokens: list[Token] = []
    index = 0
    line = 1
    line_start = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\n":
            line += 1
            index += 1
            line_start = index
            continue
        if char in " \t\r\f\v":
            index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "/":
            while index < length and text[index] != "\n":
                index += 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            index += 2
            while index < length and not (
                text[index] == "*" and index + 1 < length and text[index + 1] == "/"
            ):
                if text[index] == "\n":
                    line += 1
                    line_start = index + 1
                index += 1
            index = min(index + 2, length)
            continue
        start = index
        column = start - line_start + 1
        if char in {"'", '"'}:
            quote = char
            index += 1
            while index < length:
                if text[index] == quote:
                    if index + 1 < length and text[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                if text[index] == "\n":
                    line += 1
                    line_start = index + 1
                index += 1
            tokens.append(Token("string", text[start:index], line, column, start, index))
            continue
        if char == "[":
            index += 1
            while index < length:
                if text[index] == "]":
                    if index + 1 < length and text[index + 1] == "]":
                        index += 2
                        continue
                    index += 1
                    break
                if text[index] == "\n":
                    line += 1
                    line_start = index + 1
                index += 1
            tokens.append(Token("bracket", text[start:index], line, column, start, index))
            continue
        number = _NUMBER.match(text, index)
        if number is not None:
            index = number.end()
            tokens.append(Token("number", number.group(0), line, column, start, index))
            continue
        if _IDENT_START.match(char):
            index += 1
            while index < length and _IDENT_BODY.match(text[index]):
                index += 1
            tokens.append(Token("ident", text[start:index], line, column, start, index))
            continue
        tokens.append(Token("punct", char, line, column, start, index + 1))
        index += 1
    return tokens


def _statements(tokens: Sequence[Token]) -> Iterable[list[Token]]:
    """Split a token stream on semicolons outside parentheses and braces."""
    current: list[Token] = []
    depth = 0
    for token in tokens:
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            elif token.value == ";" and depth == 0:
                yield current
                current = []
                continue
        current.append(token)
    if current:
        yield current


def _find_depth0(tokens: Sequence[Token], wanted: str) -> int | None:
    depth = 0
    for index, token in enumerate(tokens):
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            continue
        if depth == 0 and token.kind == "ident" and token.value.upper() == wanted:
            return index
    return None


def _last_depth0(tokens: Sequence[Token], wanted: str) -> int | None:
    """Return the last top-level identifier with this name, if any."""
    found: int | None = None
    depth = 0
    for index, token in enumerate(tokens):
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            continue
        if depth == 0 and token.kind == "ident" and token.value.upper() == wanted:
            found = index
    return found


def _simple_label(tokens: Sequence[Token]) -> str | None:
    """Recognize only `Label:` and `Label: NoConcatenate` prefixes."""
    if (
        len(tokens) == 3
        and tokens[2].kind == "ident"
        and tokens[2].value.upper() == "NOCONCATENATE"
    ):
        tokens = tokens[:2]
    if len(tokens) != 2 or tokens[0].kind not in {"ident", "bracket"}:
        return None
    if tokens[1].value != ":" or tokens[1].kind != "punct":
        return None
    return _name(tokens[0])


def _name(token: Token) -> str:
    if token.kind == "bracket" and token.value.startswith("[") and token.value.endswith("]"):
        return token.value[1:-1].replace("]]", "]")
    return token.value.strip()


def _split_top_level(tokens: Sequence[Token], *, separator: str = ",") -> list[list[Token]]:
    """Split on a separator outside parentheses and braces."""
    parts: list[list[Token]] = []
    current: list[Token] = []
    depth = 0
    for token in tokens:
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            elif token.value == separator and depth == 0:
                parts.append(current)
                current = []
                continue
        current.append(token)
    parts.append(current)
    return parts


def find_calls(tokens: Sequence[Token]) -> list[Call]:
    """Find identifier-led calls and their top-level arguments."""
    calls: list[Call] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if (
            token.kind == "ident"
            and token.value.upper() not in _KEYWORDS
            and not (
                index > 0
                and tokens[index - 1].kind == "ident"
                and tokens[index - 1].value.upper() in {"CALL", "SUB"}
            )
            and index + 1 < len(tokens)
            and tokens[index + 1].kind == "punct"
            and tokens[index + 1].value == "("
        ):
            closing = _matching_paren(tokens, index + 1)
            if closing is None:
                index += 1
                continue
            if token.value.upper() == "IF" and _is_statement_if(tokens, closing):
                index += 1
                continue
            body = tokens[index + 2 : closing]
            has_expansion = any(
                "$(" in part.value
                or (
                    part.value == "$"
                    and k + 1 < len(body)
                    and body[k + 1].value == "("
                    and body[k + 1].start == part.end
                )
                for k, part in enumerate(body)
            )
            arguments = tuple(tuple(argument) for argument in _split_top_level(body) if argument)
            calls.append(
                Call(
                    name=token.value,
                    line=token.line,
                    column=token.column,
                    arguments=arguments,
                    has_expansion=has_expansion,
                )
            )
            index += 1
            continue
        index += 1
    return calls


def _matching_paren(tokens: Sequence[Token], opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(tokens)):
        token = tokens[index]
        if token.kind == "punct" and token.value == "(":
            depth += 1
        elif token.kind == "punct" and token.value == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _is_statement_if(tokens: Sequence[Token], closing: int) -> bool:
    """An IF statement has a top-level THEN after its condition; If() does not."""
    depth = 0
    for token in tokens[closing + 1 :]:
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            continue
        if depth == 0 and token.kind == "ident" and token.value.upper() == "THEN":
            return True
    return False


def _first_argument_field(call: Call) -> str | None:
    """Return the field name a call applies to, when its first argument is one."""
    if not call.arguments:
        return None
    argument = list(call.arguments[0])
    while argument and argument[0].kind == "ident" and argument[0].value.upper() in _MODIFIERS:
        argument.pop(0)
    if len(argument) == 1 and argument[0].kind in {"ident", "bracket"}:
        return _name(argument[0])
    return None


def bind_qvd_sources(values: Sequence[str]) -> dict[str, QvdHeader]:
    """Load header evidence for explicit literal URI-to-local-file bindings."""
    bindings: dict[str, QvdHeader] = {}
    for value in values:
        uri, separator, local = value.partition("=")
        parts = uri.removeprefix("lib://").split("/")
        if (
            not separator
            or not uri.startswith("lib://")
            or len(parts) < 2
            or not uri.lower().endswith(".qvd")
            or any(part in {"", ".", ".."} for part in parts)
            or any(char in uri for char in ("$(", "*", "?", "\\", "\n", "\r", "\x00"))
            or not local
        ):
            raise ValueError(
                "--qvd-source requires a literal lib://LIB/PATH.qvd=LOCAL_QVD_OR_SCHEMA binding."
            )
        if uri in bindings:
            raise ValueError("--qvd-source repeats a library URI.")
        path = Path(local)
        if not path.is_file():
            raise ValueError(f"QVD binding is not a local regular file: {path}")
        bindings[uri] = (
            read_qvd_schema(path) if path.suffix.lower() == ".json" else read_qvd_header(path)
        )
    return bindings


def _resolve_qvd(value: str, base_dir: Path) -> Path | None:
    """Return a literal QVD path qlix can read, or ``None`` when it cannot."""
    if not value or value.startswith("lib://") or "$(" in value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate


def _source_fields(
    tokens: Sequence[Token],
    base_dir: Path,
    prior: tuple[str, _FieldTypes] | None,
    notes: list[dict[str, object]],
    qvd_sources: Mapping[str, QvdHeader],
    qvd_root: Path | None,
) -> _FieldTypes:
    """Read the fields a LOAD statement draws from, when that is knowable."""
    resident = _last_depth0(tokens, "RESIDENT")
    if resident is not None and resident + 1 < len(tokens):
        named = tokens[resident + 1]
        if named.kind not in {"ident", "bracket"}:
            return {}
        return prior[1] if prior is not None and prior[0] == _name(named) else {}
    origin = _last_depth0(tokens, "FROM")
    if origin is not None and origin + 1 < len(tokens):
        path_token = tokens[origin + 1]
        if path_token.kind not in {"bracket", "string"}:
            return {}
        # Only treat an explicit FROM <path> (qvd) clause as a QVD reader.
        options = tokens[origin + 2 : origin + 4]
        if (
            len(options) != 2
            or options[0].kind != "punct"
            or options[0].value != "("
            or options[1].kind != "ident"
            or options[1].value.lower() != "qvd"
        ):
            return {}
        value = _name(path_token) if path_token.kind == "bracket" else path_token.value[1:-1]
        if value.startswith("lib://"):
            header = qvd_sources.get(value)
            if header is None:
                notes.append({"code": "qvd_source_unverified", "line": path_token.line})
                return {}
        else:
            path = _resolve_qvd(value, base_dir)
            if path is None or path.suffix.lower() != ".qvd":
                return {}
            try:
                resolved = path.resolve()
            except (OSError, RuntimeError, ValueError):
                notes.append({"code": "qvd_source_unverified", "line": path_token.line})
                return {}
            if (
                qvd_root is not None and not resolved.is_relative_to(qvd_root)
            ) or not resolved.is_file():
                notes.append({"code": "qvd_source_unverified", "line": path_token.line})
                return {}
            path = resolved
            try:
                header = read_qvd_header(path)
            except QvdHeaderError as exc:
                notes.append(
                    {
                        "code": "qvd_unreadable",
                        "file": str(path),
                        "message": str(exc),
                    }
                )
                return {}
        return {field.name: field.type for field in header.fields}
    return {}


def _load_items(tokens: Sequence[Token], load_index: int) -> tuple[list[list[Token]], int]:
    """Return the LOAD field items and the index where the source clause starts."""
    end = len(tokens)
    for index in range(load_index + 1, len(tokens)):
        token = tokens[index]
        if token.kind == "ident" and token.value.upper() in {
            "FROM",
            "RESIDENT",
            "WHERE",
            "GROUP",
            "ORDER",
            "WHILE",
            "INLINE",
            "SQL",
        }:
            end = index
            break
    return _split_top_level(tokens[load_index + 1 : end]), end


def _split_alias(item: Sequence[Token]) -> tuple[list[Token], str | None]:
    """Split one LOAD item into its expression and an optional AS alias."""
    depth = 0
    for index, token in enumerate(item):
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
            continue
        if depth == 0 and token.kind == "ident" and token.value.upper() == "AS":
            if index + 1 < len(item) and item[index + 1].kind in {"ident", "bracket"}:
                return list(item[:index]), _name(item[index + 1])
            return [], None
    return list(item), None


def _check_call(
    call: Call,
    source: _FieldTypes,
    reference: Reference | None,
) -> list[Finding]:
    """Apply existence, arity and type-interpretation rules to one call."""
    findings: list[Finding] = []
    key = call.name.lower()
    if reference is not None and key not in SCRIPT_ONLY_FUNCTIONS:
        entry = reference.find(call.name)
        if entry is None:
            suggestion = reference.suggestions(call.name, limit=1)
            hint = f"; did you mean {suggestion[0].name!r}?" if suggestion else ""
            findings.append(
                Finding(
                    "unknown_function",
                    "warning",
                    call.line,
                    call.column,
                    f"Unknown script function {call.name!r}{hint}",
                )
            )
        elif not call.has_expansion:
            arity = parse_arity(entry.signature)
            count = len(call.arguments)
            if arity is not None and (
                count < arity.minimum or (arity.maximum is not None and count > arity.maximum)
            ):
                expected = (
                    f"{arity.minimum}..{arity.maximum}"
                    if arity.maximum is not None
                    else f"at least {arity.minimum}"
                )
                findings.append(
                    Finding(
                        "arity_mismatch",
                        "error",
                        call.line,
                        call.column,
                        f"{call.name}() takes {expected} argument(s), got {count}",
                    )
                )
    if key not in _INTERPRET_FUNCTIONS or call.has_expansion:
        return findings
    field_name = _first_argument_field(call)
    if field_name is None:
        return findings
    field_type = source.get(field_name)
    if field_type not in _NUMERIC_FAMILY:
        return findings
    findings.append(
        Finding(
            "redundant_type_interpretation",
            "error",
            call.line,
            call.column,
            f"{call.name}() interprets text, but {field_name} is already {field_type}",
        )
    )
    return findings


def lint_script(
    text: str,
    *,
    base_dir: Path,
    reference: Reference | None = None,
    warn_only: bool = False,
    qvd_sources: Mapping[str, QvdHeader] | None = None,
    qvd_root: Path | None = None,
) -> dict[str, object]:
    """Lint one script and return a stable, JSON-ready report."""
    bindings = {} if qvd_sources is None else qvd_sources
    root = qvd_root.resolve() if qvd_root is not None else None
    tokens = tokenize(text)
    notes: list[dict[str, object]] = []
    prior: tuple[str, _FieldTypes] | None = None
    observed_labels: set[str] = set()
    may_have_tables = False
    field_rewrites = False
    calls: list[tuple[Call, _FieldTypes]] = []
    for statement in _statements(tokens):
        if not statement:
            continue
        previous, prior = prior, None
        head = statement[0]
        if head.kind == "ident" and head.value.upper() in {"ALIAS", "QUALIFY", "MAP"}:
            field_rewrites = True
        if (
            _find_depth0(statement, "SQL") is not None
            or _find_depth0(statement, "SELECT") is not None
        ):
            may_have_tables = True
            continue
        load_index = _find_depth0(statement, "LOAD")
        if load_index is None:
            if head.kind != "ident" or head.value.upper() not in {"SET", "LET", "TRACE"}:
                may_have_tables = True
            calls.extend((call, {}) for call in find_calls(statement))
            continue
        body = statement[load_index + 1 :]
        # A preceding LOAD consumes the projection of another LOAD, not the
        # bare QVD named at the end of the combined statement.
        source = (
            _source_fields(body, base_dir, previous, notes, bindings, root)
            if _find_depth0(body, "LOAD") is None
            else {}
        )
        calls.extend((call, source) for call in find_calls(body))
        prefix = statement[:load_index]
        label = _simple_label(prefix)
        # Later plain LOADs can implicitly concatenate into an older table.
        isolated = not may_have_tables or len(prefix) == 3  # NoConcatenate, if label is present
        may_have_tables = True
        if label is None or label in observed_labels:
            continue
        observed_labels.add(label)
        if not source or not isolated or field_rewrites:
            continue
        items, _ = _load_items(statement, load_index)
        produced: _FieldTypes = {}
        for item in items:
            expression, alias = _split_alias(item)
            if len(expression) != 1:
                continue
            token = expression[0]
            if token.kind == "punct" and token.value == "*" and alias is None:
                produced.update(source)
            elif token.kind in {"ident", "bracket"}:
                name = _name(token)
                if name in source:
                    produced[alias if alias is not None else name] = source[name]
        prior = (label, produced)

    findings: list[Finding] = []
    seen: set[tuple[str, int, int]] = set()
    for call, context in calls:
        identity = (call.name.lower(), call.line, call.column)
        if identity in seen:
            continue
        seen.add(identity)
        findings.extend(_check_call(call, context, reference))
    if warn_only:
        findings = [
            Finding(item.code, "warning", item.line, item.column, item.message) for item in findings
        ]
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = len(findings) - errors
    status = "errors" if errors else "warnings" if warnings else "ok"
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "scriptSha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "status": status,
        "counts": {"errors": errors, "warnings": warnings},
        "findings": [item.as_dict() for item in findings],
        "notes": notes,
        "limitations": LIMITATIONS,
        **(
            {
                "reference": {
                    "engineVersion": reference.engine_version,
                    "syncedAt": reference.synced_at,
                    "functionCount": len(reference.functions),
                    **(
                        {"captureSha256": reference.capture_sha256}
                        if reference.capture_sha256
                        else {}
                    ),
                }
            }
            if reference is not None
            else {}
        ),
    }
