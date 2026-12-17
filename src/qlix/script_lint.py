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
from typing import Any, Literal

from .qvd_header import FieldType, QvdHeader, QvdHeaderError, read_qvd_header, read_qvd_schema
from .qvd_lineage import is_literal_library_qvd, required_qvd_prefix, resolve_assumed_qvd
from .reference import Reference, parse_arity

Severity = Literal["error", "warning"]

SCHEMA_VERSION = 1
KIND = "qlix/script-lint"

LIMITATIONS = [
    "Static text analysis only: no Engine syntax check, reload, or data validation.",
    "Only explicit leading QVD path prefixes can be assumed; other dynamic paths are not resolved.",
    "Calls containing dollar-sign expansions are not checked for arity or argument types.",
    "The variable name in $(name(args)) and TRACE text outside $(...) are not treated as function calls.",
    "RESIDENT type evidence is limited to direct field passthrough from a simple preceding LOAD.",
    "Field types come only from readable QVD headers; lib:// sources need explicit bindings.",
    "A function absent from both the reference and the script-function list is a warning.",
    "Without a function reference, unknown-function and arity checks do not run.",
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
        # File, table, counter and evaluation functions absent from a live
        # GetFunctions (Engine 12.2561.21) yet documented for the load script.
        "FileBaseName",
        "FileDir",
        "FileExtension",
        "FileName",
        "FilePath",
        "FileSize",
        "FileTime",
        "FileList",
        "DirList",
        "TableName",
        "TableNumber",
        "AutoNumber",
        "AutoNumberHash128",
        "AutoNumberHash256",
        "Evaluate",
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
        "AUTOGENERATE",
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
    # TRACE text is unquoted prose up to `;`: an apostrophe in it is literal and
    # must not open a string. Only its `$(...)` expansions are tokenized.
    trace_text = False
    expansion_depth = 0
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
        if trace_text and expansion_depth == 0:
            if char == ";":
                trace_text = False
            elif char == "$" and index + 1 < length and text[index + 1] == "(":
                column = index - line_start + 1
                tokens.append(Token("punct", "$", line, column, index, index + 1))
                tokens.append(Token("punct", "(", line, column + 1, index + 1, index + 2))
                expansion_depth = 1
                index += 2
                continue
            else:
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
            word = text[start:index]
            if not trace_text and word.upper() == "TRACE" and _starts_statement(tokens, line):
                trace_text = True
            tokens.append(Token("ident", word, line, column, start, index))
            continue
        if trace_text and char in "()":
            expansion_depth += 1 if char == "(" else -1
        elif trace_text and char == ";":
            # A malformed, unclosed expansion must not keep later code in TRACE mode.
            trace_text, expansion_depth = False, 0
        tokens.append(Token("punct", char, line, column, start, index + 1))
        index += 1
    return tokens


def _starts_statement(tokens: Sequence[Token], line: int) -> bool:
    """Whether a word on `line` begins a statement, given the tokens before it.

    Control statements (END IF, LOOP, NEXT x, END SUB, END SWITCH) may end at a
    newline instead of `;`. A word that merely begins a line is not enough: a
    field list can put a field name there.
    """
    if not tokens:
        return True
    last = tokens[-1]
    if last.value == ";" or last.value.upper() in {"THEN", "ELSE", "DO"}:
        return True
    if last.line == line:
        return False
    if last.value.upper() in {"IF", "SUB", "SWITCH", "LOOP", "NEXT"}:
        return True
    return len(tokens) >= 2 and tokens[-2].value.upper() == "NEXT" and tokens[-2].line == last.line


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


def _top_level_words(tokens: Sequence[Token]) -> Iterable[tuple[int, str]]:
    depth = 0
    for index, token in enumerate(tokens):
        if token.kind == "punct":
            if token.value in {"(", "{"}:
                depth += 1
            elif token.value in {")", "}"}:
                depth = max(depth - 1, 0)
        elif depth == 0 and token.kind == "ident":
            yield index, token.value.upper()


def _find_depth0(tokens: Sequence[Token], wanted: str) -> int | None:
    return next((index for index, word in _top_level_words(tokens) if word == wanted), None)


def _last_depth0(tokens: Sequence[Token], wanted: str) -> int | None:
    found = None
    for index, word in _top_level_words(tokens):
        if word == wanted:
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
            # `$(name(args))` expands a parameterized variable, never a function.
            # Calls inside its arguments are still visited on later iterations.
            and not _opens_expansion(tokens, index)
            # No script function name contains a dot; `x.QVD (qvd)` is a path.
            and "." not in token.value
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


def _opens_expansion(tokens: Sequence[Token], index: int) -> bool:
    """Whether the identifier at index is the name directly after `$(`."""
    if index < 2:
        return False
    dollar, paren = tokens[index - 2], tokens[index - 1]
    return (
        dollar.kind == "punct"
        and dollar.value == "$"
        and paren.kind == "punct"
        and paren.value == "("
        and paren.start == dollar.end
        and tokens[index].start == paren.end
    )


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
        if not separator or not local or not is_literal_library_qvd(uri):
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
    qvd_prefixes: Mapping[str, str],
    qvd_inputs: list[dict[str, object]],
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
        if path_token.kind not in {"bracket", "string", "ident"}:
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
        value = path_token.value[1:-1] if path_token.kind == "string" else _name(path_token)
        assumed = None
        if "$(" in value:
            assumed = resolve_assumed_qvd(value, qvd_prefixes)
            if assumed is None:
                variable = required_qvd_prefix(value)
                notes.append(
                    {
                        "code": "qvd_source_unverified",
                        "line": path_token.line,
                        **(
                            {"requiredPrefix": variable}
                            if variable is not None and variable not in qvd_prefixes
                            else {}
                        ),
                    }
                )
                return {}
            value = assumed
        if value.startswith("lib://"):
            header = qvd_sources.get(value)
            if header is None:
                notes.append(
                    {
                        "code": "qvd_source_unverified",
                        "line": path_token.line,
                        **({"requiredBinding": value} if is_literal_library_qvd(value) else {}),
                    }
                )
                return {}
            if assumed is not None:
                notes.append({"code": "qvd_prefix_assumed", "line": path_token.line})
        else:
            path = _resolve_qvd(value, base_dir)
            if path is None or path.suffix.lower() != ".qvd":
                notes.append({"code": "qvd_source_unverified", "line": path_token.line})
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
                        "line": path_token.line,
                        "file": str(path),
                        "message": str(exc),
                    }
                )
                return {}
        qvd_inputs.append(
            {
                "line": path_token.line,
                "kind": header.evidence_kind,
                "sha256": header.evidence_sha256,
            }
        )
        return {field.name: field.type for field in header.fields}
    return {}


_LOAD_CLAUSES = {
    "FROM",
    "RESIDENT",
    "WHERE",
    "GROUP",
    "ORDER",
    "WHILE",
    "INLINE",
    "SQL",
    "AUTOGENERATE",
}


def _load_items(body: Sequence[Token]) -> list[list[Token]]:
    """Return the projected field items before any source or filter clause."""
    end = next(
        (index for index, word in _top_level_words(body) if word in _LOAD_CLAUSES), len(body)
    )
    start = int(bool(body and body[0].kind == "ident" and body[0].value.upper() == "DISTINCT"))
    return _split_top_level(body[start:end])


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
            if index + 2 == len(item) and item[index + 1].kind in {"ident", "bracket"}:
                return list(item[:index]), _name(item[index + 1])
            return [], None
    return list(item), None


def _project_passthrough(body: Sequence[Token], source: _FieldTypes) -> _FieldTypes:
    """Preserve types only for unchanged fields and unambiguous aliases."""
    if not source:
        return {}
    fields: _FieldTypes = {}
    claimed: set[str] = set()
    ambiguous: set[str] = set()
    wildcard = False
    for item in _load_items(body):
        if any("$(" in token.value or token.value == "$" for token in item):
            return {}
        expression, alias = _split_alias(item)
        if not expression:
            return {}
        if len(expression) == 1:
            token = expression[0]
            if token.kind == "punct" and token.value == "*" and alias is None:
                if wildcard:
                    return {}
                wildcard = True
                continue
            if token.kind in {"ident", "bracket"}:
                name = _name(token)
                output = name if alias is None else alias
                if output in claimed:
                    ambiguous.add(output)
                claimed.add(output)
                if name in source:
                    fields[output] = source[name]
                continue
        if alias is None:
            # Unnamed expressions can have Engine-generated field names.
            return {}
        if alias in claimed:
            ambiguous.add(alias)
        claimed.add(alias)
    if wildcard:
        ambiguous.update(claimed & source.keys())
        fields.update(source)
    return {name: field_type for name, field_type in fields.items() if name not in ambiguous}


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


_MISSING_QVD_CODES = frozenset({"qvd_source_unverified", "qvd_unreadable"})


def _note_unchecked_interpretations(
    notes: Iterable[dict[str, object]], calls: Sequence[Call]
) -> None:
    """Record candidate call sites, not inferred field types or formula text."""
    blocked = [note for note in notes if note["code"] in _MISSING_QVD_CODES]
    if not blocked:
        return
    locations = [
        {"function": call.name, "line": call.line, "column": call.column}
        for call in calls
        if call.name.lower() in _INTERPRET_FUNCTIONS
        and not call.has_expansion
        and _first_argument_field(call) is not None
    ]
    if locations:
        for note in blocked:
            note["interpretationCalls"] = locations


def lint_script(
    text: str,
    *,
    base_dir: Path,
    reference: Reference | None = None,
    warn_only: bool = False,
    qvd_sources: Mapping[str, QvdHeader] | None = None,
    qvd_root: Path | None = None,
    qvd_prefixes: Mapping[str, str] | None = None,
    require_qvd_evidence: bool = False,
) -> dict[str, object]:
    """Lint one script and return a stable, JSON-ready report."""
    if require_qvd_evidence and warn_only:
        raise ValueError("Cannot require QVD evidence in warn-only mode.")
    bindings = {} if qvd_sources is None else qvd_sources
    prefixes = {} if qvd_prefixes is None else qvd_prefixes
    root = qvd_root.resolve() if qvd_root is not None else None
    tokens = tokenize(text)
    notes: list[dict[str, object]] = []
    qvd_inputs: list[dict[str, object]] = []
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
        # Walk a preceding LOAD chain from its actual source towards the output.
        # Never pass the bare QVD schema straight through a calculated layer.
        starts = [index for index, word in _top_level_words(statement) if word == "LOAD"]
        layers = [
            statement[start + 1 : end]
            for start, end in zip(starts, [*starts[1:], len(statement)], strict=True)
        ]
        note_count = len(notes)
        source = _source_fields(
            layers[-1], base_dir, previous, notes, bindings, root, prefixes, qvd_inputs
        )
        for layer_index, body in enumerate(reversed(layers)):
            if layer_index and any(
                word in {"FROM", "RESIDENT", "INLINE", "AUTOGENERATE"}
                for _, word in _top_level_words(body)
            ):
                source = {}  # Do not infer input fields for an ambiguous layer boundary.
            body_calls = find_calls(body)
            if layer_index == 0:
                _note_unchecked_interpretations(notes[note_count:], body_calls)
            calls.extend((call, source) for call in body_calls)
            source = {} if field_rewrites else _project_passthrough(body, source)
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
        prior = (label, source)

    findings: list[Finding] = []
    seen: set[tuple[str, int, int]] = set()
    for call, context in sorted(calls, key=lambda entry: (entry[0].line, entry[0].column)):
        identity = (call.name.lower(), call.line, call.column)
        if identity in seen:
            continue
        seen.add(identity)
        findings.extend(_check_call(call, context, reference))
    if require_qvd_evidence:
        for note in notes:
            line = note.get("line")
            if note["code"] in {"qvd_source_unverified", "qvd_unreadable"} and isinstance(
                line, int
            ):
                findings.append(
                    Finding(
                        "qvd_evidence_missing",
                        "error",
                        line,
                        1,
                        "No readable QVD metadata for this load; supply a local QVD or schema binding.",
                    )
                )
    if warn_only:
        findings = [
            Finding(item.code, "warning", item.line, item.column, item.message) for item in findings
        ]
    errors = sum(1 for item in findings if item.severity == "error")
    warnings = len(findings) - errors
    # "ok" claims every advertised check ran; without a reference two did not.
    status = (
        "errors"
        if errors
        else "warnings"
        if warnings
        else "ok"
        if reference is not None
        else "not_verified"
    )
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "scriptSha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "status": status,
        "counts": {"errors": errors, "warnings": warnings},
        "findings": [item.as_dict() for item in findings],
        "notes": notes,
        "limitations": LIMITATIONS,
        **({"qvdInputs": qvd_inputs} if qvd_inputs else {}),
        **({"qvdPrefixAssumptions": dict(sorted(prefixes.items()))} if prefixes else {}),
        **(
            {
                "reference": {
                    "engineVersion": reference.engine_version,
                    "syncedAt": reference.synced_at,
                    "functionCount": len(reference.functions),
                    **({"sha256": reference.file_sha256} if reference.file_sha256 else {}),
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


def summarize_missing_qvd_evidence(
    reports: Iterable[dict[str, object]],
) -> dict[str, object] | None:
    """Group missing input evidence, without retaining source text or local values."""
    bindings: dict[str, dict[str, Any]] = {}
    prefixes: dict[str, dict[str, Any]] = {}
    other = 0
    other_calls = 0
    for report in reports:
        notes = report.get("notes")
        if not isinstance(notes, list):
            continue
        for note in notes:
            if note["code"] not in _MISSING_QVD_CODES:
                continue
            blocked_calls = note.get("interpretationCalls", [])
            uri, variable = note.get("requiredBinding"), note.get("requiredPrefix")
            if isinstance(uri, str):
                group, key, label = bindings, uri, "uri"
            elif isinstance(variable, str):
                group, key, label = prefixes, variable, "variable"
            else:
                other += 1
                other_calls += len(blocked_calls)
                continue
            if key not in group:
                site = {"line": note["line"]}
                if "file" in report:
                    site["file"] = report["file"]
                group[key] = {label: key, "occurrences": 0, "firstLocation": site}
            group[key]["occurrences"] += 1
            if blocked_calls:
                entry = group[key]
                entry["interpretationCalls"] = entry.get("interpretationCalls", 0) + len(
                    blocked_calls
                )
    if not (bindings or prefixes or other):
        return None
    return {
        "missingBindings": [bindings[key] for key in sorted(bindings)],
        "missingPrefixes": [prefixes[key] for key in sorted(prefixes)],
        "otherMissingOccurrences": other,
        **({"otherInterpretationCalls": other_calls} if other_calls else {}),
    }


def attach_lint_scope(
    report: dict[str, object],
    includes: list[dict[str, object]],
    lineage: dict[str, Any] | None,
    *,
    warn_only: bool = False,
    require_qvd_evidence: bool = False,
) -> str:
    """Record aggregate lint status separately from the main file's own status."""
    lineage = lineage or {}
    unchecked = any(
        item["status"] in {"external", "dynamic"} for item in lineage.get("includes", ())
    )
    issues = lineage.get("issues", [])
    reports = [report, *sorted(includes, key=lambda item: str(item["file"]))]
    if (missing := summarize_missing_qvd_evidence(reports)) is not None:
        report["qvdEvidence"] = missing
    if (
        any(item["status"] == "errors" for item in reports)
        or (issues and not warn_only)
        or (unchecked and require_qvd_evidence)
    ):
        status = "errors"
    elif issues or any(item["status"] == "warnings" for item in reports):
        status = "warnings"
    elif unchecked or any(item["notes"] or "reference" not in item for item in reports):
        status = "not_verified"
    else:
        status = "ok"
    scope = {"status": status, "filesChecked": len(reports)}
    report["scope"] = scope
    if includes:
        report["includes"] = reports[1:]
    if unchecked:
        report["includesNotVerified"] = True
        if require_qvd_evidence:
            scope["reason"] = "unchecked_includes"
    if issues:
        report["lineageIssues"] = issues
    return status
