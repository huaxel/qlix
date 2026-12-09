"""Check only lexical structure; the Qlik Engine owns expression semantics."""

from .expression_audit import collect_expressions
from .spec import FrontendSpec, ValidationError

_PAIRS = {"(": ")", "{": "}"}
_QUOTES = {"'": "'", '"': '"', "[": "]", "`": "`"}
_BINARY_SUFFIXES = frozenset("+-*/&^=<>")
_REQUIRED_BEFORE_PARENS = _BINARY_SUFFIXES - {"*"}


class ExpressionStructureError(ValidationError):
    """One or more authored formulas fail the offline structural checks."""

    def __init__(self, issues: list[tuple[str, str]]) -> None:
        self.locations = tuple(path for path, _ in issues)
        super().__init__(
            "Invalid Qlik expression structure: "
            + "; ".join(f"{path}: {msg}" for path, msg in issues)
        )


def _position(expression: str, index: int, issue: str) -> str:
    line = expression.count("\n", 0, index) + 1
    column = index - expression.rfind("\n", 0, index)
    return f"{issue} (formula line {line}, column {column})"


def structure_issue(expression: str) -> str | None:
    """Return the first definite structural issue, without echoing formula text."""
    # Expansion can insert quotes, delimiters, or entire expressions, even
    # inside a quoted string. Do not infer the final syntax without the Engine.
    if "$(" in expression:
        return None
    stack: list[tuple[str, int]] = []
    index = 0
    last_code: tuple[str, int] | None = None
    while index < len(expression):
        char = expression[index]
        if char.isspace():
            index += 1
            continue
        if expression.startswith("//", index):
            end = expression.find("\n", index + 2)
            index = len(expression) if end < 0 else end + 1
            continue
        if expression.startswith("/*", index):
            end = expression.find("*/", index + 2)
            if end < 0:
                return _position(expression, index, "unterminated block comment")
            index = end + 2
            continue
        if char in _QUOTES:
            opening = index
            closing = _QUOTES[char]
            index += 1
            while index < len(expression):
                if expression[index] == closing:
                    index += 1
                    if index == len(expression) or expression[index] != closing:
                        last_code = (closing, index - 1)
                        break
                index += 1
            else:
                return _position(
                    expression,
                    opening,
                    f"unterminated quoted value or field name (expected {closing!r})",
                )
            continue
        if char in _PAIRS:
            stack.append((_PAIRS[char], index))
        elif char in ")}]":
            if not stack or stack[-1][0] != char:
                return _position(expression, index, f"unexpected {char!r}")
            if char == ")" and last_code is not None and last_code[0] in _REQUIRED_BEFORE_PARENS:
                return _position(
                    expression, last_code[1], f"missing operand after {last_code[0]!r}"
                )
            stack.pop()
        last_code = (char, index)
        index += 1
    if stack:
        closing, opening = stack[-1]
        return _position(expression, opening, f"missing closing {closing!r}")
    if last_code is None:
        return "empty expression"
    if last_code[0] in _BINARY_SUFFIXES:
        return _position(expression, last_code[1], f"missing operand after {last_code[0]!r}")
    return None


def validate_expression_structure(spec: FrontendSpec) -> None:
    """Reject definite structural errors before emitting any QIX payload."""
    issues: list[tuple[str, str]] = []
    for use in collect_expressions(spec, authored=True):
        expression = use.expression.lstrip().removeprefix("=")
        if (issue := structure_issue(expression)) is not None:
            issues.append((use.location, issue))
    if issues:
        raise ExpressionStructureError(issues)
