"""Read the Engine's version and script-function catalogue without opening an app.

Both ``EngineVersion`` and ``GetFunctions`` are Global methods: they use handle
``-1`` and work in a session that has not opened an app. qlix calls them only
for a read-only reference sync.
"""

from __future__ import annotations

from typing import Any

from .client import EngineSession, QlikEngineError


def _unwrap(value: Any) -> Any:
    for _ in range(2):
        if isinstance(value, dict):
            value = value.get("qReturn", value.get("qResult", value))
    return value


async def engine_version(session: EngineSession) -> str | None:
    """Return the engine component version, or ``None`` when it is unavailable."""
    try:
        result = _unwrap(await session.rpc(-1, "EngineVersion"))
    except QlikEngineError:
        return None
    if isinstance(result, dict):
        version = result.get("qVersion")
        if isinstance(version, dict):
            component = version.get("qComponentVersion")
            if isinstance(component, str) and component.strip():
                return component.strip()
    return None


def decode_script_functions(reply: object) -> list[dict[str, str]]:
    """Decode the GetFunctions result returned by an Engine transport."""
    result = _unwrap(reply)
    if not isinstance(result, dict):
        raise QlikEngineError("GetFunctions returned an unexpected result.")
    raw = result.get("qFunctions")
    if not isinstance(raw, list) or not raw:
        raise QlikEngineError("GetFunctions returned no function list.")
    functions: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise QlikEngineError("GetFunctions returned an invalid function entry.")
        name = item.get("qName")
        group = item.get("qGroup")
        signature = item.get("qSignature")
        if not isinstance(name, str) or not name.strip():
            raise QlikEngineError("GetFunctions omitted a function name.")
        if not isinstance(group, str) or not group.strip():
            raise QlikEngineError("GetFunctions omitted a function group.")
        if not isinstance(signature, str) or not signature.strip():
            raise QlikEngineError("GetFunctions omitted a function signature.")
        functions.append(
            {"name": name.strip(), "group": group.strip(), "signature": signature.strip()}
        )
    return functions


async def script_functions(session: EngineSession) -> list[dict[str, str]]:
    """Return the functions this engine lists for the load script."""
    return decode_script_functions(await session.rpc(-1, "GetFunctions", []))


async def read_function_catalogue(session: EngineSession) -> dict[str, Any]:
    """Read everything ``qlix ref sync`` records, in one session."""
    return {
        "engineVersion": await engine_version(session),
        "functions": await script_functions(session),
    }
