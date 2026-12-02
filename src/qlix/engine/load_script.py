"""QIX load-script primitives; replies may contain private script content."""

from .client import EngineSession, QlikEngineError


async def get_script(session: EngineSession, handle: int) -> str:
    result = await session.rpc(handle, "GetScript")
    for _ in range(2):
        if isinstance(result, dict):
            result = result.get("qReturn", result.get("qResult", result))
    script = result.get("qScript") if isinstance(result, dict) else result
    if not isinstance(script, str):
        raise QlikEngineError("GetScript returned no script text.")
    return script


async def set_script(session: EngineSession, handle: int, script: str) -> None:
    result = await session.rpc(handle, "SetScript", [script])
    if result != {}:
        raise QlikEngineError("SetScript did not return the documented empty result.")


async def save_script(session: EngineSession, handle: int) -> None:
    result = await session.rpc(handle, "DoSave")
    if result != {}:
        raise QlikEngineError("DoSave did not return the documented empty result.")
