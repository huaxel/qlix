"""Read-only Model Context Protocol server over stdio.

Four tools, all read-only:

* ``ref_fn`` looks one function up in the local Engine reference;
* ``script_lint`` runs the offline load-script lint;
* ``script_check`` runs the Engine's ``CheckScriptSyntax`` in a transient app
  (no save, no reload, no persistent app), sending only a script inside the
  operator-selected ``--script-root``;
* ``qvd_schema`` reads only a QVD's XML header.

The server speaks newline-delimited JSON-RPC on stdin/stdout and writes
diagnostics only to stderr, so it can be launched as ``qlix mcp``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID

from . import broker
from .qvd_header import read_qvd_header
from .reference import DEFAULT_REFERENCE, load_reference
from .script_lint import lint_script

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "qlix"
MAX_SCRIPT_BYTES = 3_500_000

_SCRIPT_ROOT_HINT = (
    "Pass --script-root DIR naming an existing directory that holds only scripts "
    "approved for that Engine."
)
_SCOPE_REFUSAL = "script_check requires an existing script inside --script-root."

TOOLS: list[dict[str, Any]] = [
    {
        "name": "ref_fn",
        "description": (
            "Look one Qlik script function up in the local Engine reference. "
            "Returns its group and signature, or the nearest names when it is not listed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "script_lint",
        "description": (
            "Lint a QVS load script offline. Reports an unlisted function (warning), "
            "an argument count outside a parseable signature, and Num#/Date#/Timestamp#/"
            "Time# applied to a field a readable QVD header already types as numeric or date."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "minLength": 1},
                "ref": {"type": "string", "minLength": 1},
            },
            "required": ["file"],
            "additionalProperties": False,
        },
    },
    {
        "name": "script_check",
        "description": (
            "Run the Engine's CheckScriptSyntax in a transient app. Sends the full script "
            "text to the Engine selected with --connection and accepts only an existing file "
            "inside the operator-selected --script-root. Read-only: no save, no reload, and "
            "no persistent app. Returns validity, an error count and available positions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "minLength": 1},
                "anchor_app": {"type": "string", "minLength": 1},
                "seed_zero": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
            },
            "required": ["file"],
            "additionalProperties": False,
        },
    },
    {
        "name": "qvd_schema",
        "description": (
            "Read a QVD file's XML header only. Returns the table name, record count, "
            "and each field's inferred Qlik type."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"file": {"type": "string", "minLength": 1}},
            "required": ["file"],
            "additionalProperties": False,
        },
    },
]


@dataclass(frozen=True)
class Context:
    """Operator-selected reference and optional live connection and script root."""

    ref: Path | None = None
    connection: str | None = None
    script_root: Path | None = None


class ToolError(ValueError):
    """Raised for a tool input or execution problem, reported as ``isError``."""


def _server_version() -> str:
    try:
        return version("qlix")
    except PackageNotFoundError:
        return "0"


def _reference_path(explicit: str | None, context: Context) -> Path | None:
    if explicit:
        return Path(explicit)
    if context.ref is not None:
        return context.ref
    configured = os.getenv("QLIX_FUNCTIONS")
    if configured:
        return Path(configured)
    default = Path(DEFAULT_REFERENCE)
    return default if default.is_file() else None


def _required(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"Missing required argument {name!r}.")
    return value.strip()


def _read_script(path: Path) -> str:
    try:
        if not path.is_file():
            raise ToolError(f"Cannot read script {path}: expected a regular file.")
        with path.open("rb") as source:
            data = source.read(MAX_SCRIPT_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"Cannot read script {path}: {exc}") from exc
    if len(data) > MAX_SCRIPT_BYTES:
        raise ToolError(f"Script exceeds the {MAX_SCRIPT_BYTES} byte broker limit.")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError(f"Script {path} is not UTF-8.") from exc


def _tool_ref_fn(arguments: dict[str, Any], context: Context) -> dict[str, Any]:
    name = _required(arguments, "name")
    path = _reference_path(None, context)
    if path is None:
        raise ToolError("No function reference; run `qlix ref sync` first.")
    reference = load_reference(path)
    entry = reference.find(name)
    if entry is None:
        return {
            "query": name,
            "found": False,
            "reference": str(path),
            "suggestions": [
                {"name": item.name, "group": item.group, "signature": item.signature}
                for item in reference.suggestions(name)
            ],
        }
    return {
        "query": name,
        "found": True,
        "reference": str(path),
        "name": entry.name,
        "group": entry.group,
        "signature": entry.signature,
    }


def _tool_script_lint(arguments: dict[str, Any], context: Context) -> dict[str, Any]:
    path = Path(_required(arguments, "file"))
    reference_path = _reference_path(
        arguments.get("ref") if isinstance(arguments.get("ref"), str) else None, context
    )
    reference = load_reference(reference_path) if reference_path is not None else None
    report = lint_script(
        _read_script(path),
        base_dir=path.resolve().parent,
        reference=reference,
    )
    report["file"] = str(path.resolve())
    return report


def _scoped_script(path: Path, root: Path) -> Path:
    """Resolve ``path`` inside the operator-selected ``root``."""
    candidate = path if path.is_absolute() else root / path
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(_SCOPE_REFUSAL) from exc
    if not resolved.is_relative_to(root):
        raise ToolError(_SCOPE_REFUSAL)
    return resolved


def _tool_script_check(arguments: dict[str, Any], context: Context) -> dict[str, Any]:
    path = Path(_required(arguments, "file"))
    if context.connection is None or context.script_root is None:
        raise ToolError(
            "Live syntax checking is disabled; start qlix mcp with --connection NAME "
            "and --script-root DIR."
        )
    resolved = _scoped_script(path, context.script_root)
    anchor = arguments.get("anchor_app")
    if anchor is not None:
        try:
            UUID(str(anchor))
        except ValueError as exc:
            raise ToolError("anchor_app must be an app UUID.") from exc
    seeds = arguments.get("seed_zero", [])
    if not isinstance(seeds, list) or not all(isinstance(name, str) for name in seeds):
        raise ToolError("seed_zero must be an array of strings.")
    text = _read_script(resolved)
    return dict(
        broker.ask(
            context.connection,
            op="check_script",
            text=text,
            anchor=str(anchor) if anchor is not None else None,
            seed_zero=seeds,
        )
    )


def _tool_qvd_schema(arguments: dict[str, Any], context: Context) -> dict[str, Any]:
    path = Path(_required(arguments, "file"))
    header = read_qvd_header(path)
    return {
        "file": str(path.resolve()),
        "tableName": header.table_name,
        "records": header.records,
        "fieldCount": len(header.fields),
        "fields": [{"name": item.name, "type": item.type} for item in header.fields],
    }


_TOOLS = {
    "ref_fn": _tool_ref_fn,
    "script_lint": _tool_script_lint,
    "script_check": _tool_script_check,
    "qvd_schema": _tool_qvd_schema,
}


def _tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]
    }
    if is_error:
        result["isError"] = True
    return result


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_request(request: Any, context: Context) -> dict[str, Any] | None:
    """Handle one JSON-RPC message; return ``None`` for a notification."""
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid JSON-RPC request.")
    method = request.get("method")
    if not isinstance(method, str):
        return _error(request.get("id"), -32600, "Missing JSON-RPC method.")
    request_id = request.get("id")
    notification = "id" not in request
    params = request.get("params")
    if params is not None and not isinstance(params, dict):
        return _error(request_id, -32602, "params must be an object.")

    if notification:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": _server_version()},
                "instructions": (
                    "Read-only qlix tools. script_check sends the full script text to the "
                    "Engine chosen with --connection and accepts only files inside the "
                    "operator-selected --script-root; it creates a transient app and never "
                    "saves or reloads. qvd_schema reads only the XML header. The --script-root "
                    "rule covers only script_check: the other tools use the server process's "
                    "own filesystem access."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = (params or {}).get("name")
        if not isinstance(name, str) or name not in _TOOLS:
            return _error(request_id, -32602, f"Unknown tool {name!r}.")
        arguments = (params or {}).get("arguments", {})
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "arguments must be an object.")
        schema = next(tool["inputSchema"] for tool in TOOLS if tool["name"] == name)
        if arguments.keys() - schema["properties"].keys():
            return _error(request_id, -32602, "Unexpected tool argument.")
        try:
            payload = _TOOLS[name](arguments, context)
        except (OSError, ValueError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _tool_result({"error": str(exc)}, is_error=True),
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result(payload)}
    return _error(request_id, -32601, f"Method not found: {method}")


def _reject_constant(value: str) -> None:
    raise ValueError("Non-JSON constant.")


def _live_scope(connection: str | None, script_root: Path | None) -> tuple[str | None, Path | None]:
    """Validate the launch configuration for ``script_check``.

    The connection and the script root are an operator decision, so they are
    accepted together or not at all. Nothing here contacts a broker.
    """
    if connection is None and script_root is None:
        return None, None
    if connection is None or script_root is None:
        raise ValueError(
            "Live syntax checking needs both --connection NAME and --script-root DIR, "
            f"or neither. {_SCRIPT_ROOT_HINT}"
        )
    try:
        name = broker.checked_name(connection)
    except ValueError as exc:
        raise ValueError("Invalid --connection name; use letters, digits, '-' and '_'.") from exc
    try:
        root = Path(script_root).resolve(strict=True)
        directory = root.is_dir()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Cannot use --script-root {script_root}. {_SCRIPT_ROOT_HINT}") from exc
    if not directory:
        raise ValueError(f"--script-root {script_root} is not a directory. {_SCRIPT_ROOT_HINT}")
    return name, root


def serve(
    stdin: TextIO,
    stdout: TextIO,
    *,
    ref: Path | None = None,
    connection: str | None = None,
    script_root: Path | None = None,
) -> None:
    """Serve MCP messages until stdin closes."""
    connection, root = _live_scope(connection, script_root)
    context = Context(ref=ref, connection=connection, script_root=root)
    for line in stdin:
        if not line.strip():
            continue
        response: dict[str, Any] | None
        try:
            request = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            response = _error(None, -32700, "Parse error.")
        else:
            response = handle_request(request, context)
        if response is None:
            continue
        stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
        stdout.flush()
