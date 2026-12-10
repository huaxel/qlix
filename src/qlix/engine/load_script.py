"""QIX load-script primitives; replies may contain private script content."""

from .client import EngineSession, QlikEngineError, save_document


async def get_script(session: EngineSession, handle: int) -> str:
    result = await session.rpc(handle, "GetScript")
    # Accept at most two result wrappers around one text payload. A type label
    # isn't another script, but don't choose between competing results or ignore failures.
    for _ in range(3):
        if isinstance(result, str):
            return result
        if not isinstance(result, dict):
            break
        fields = set(result)
        if isinstance(result.get("qType"), str):
            fields.remove("qType")
        if fields == {"qScript"} and isinstance(result["qScript"], str):
            return result["qScript"]
        if fields not in ({"qReturn"}, {"qResult"}):
            break
        result = result[fields.pop()]
    raise QlikEngineError("GetScript did not return unambiguous script text.")


async def set_script(session: EngineSession, handle: int, script: str) -> None:
    result = await session.rpc(handle, "SetScript", [script])
    if result != {}:
        raise QlikEngineError("SetScript did not return the documented empty result.")


async def save_script(session: EngineSession, handle: int) -> None:
    await save_document(session, handle)
