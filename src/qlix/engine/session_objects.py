"""Read a session-only list object and release it while the session is usable."""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol


class LayoutHandle(Protocol):
    async def get_layout(self) -> dict[str, Any]: ...


async def read_session_layout[H: LayoutHandle](
    handle: H, destroy: Callable[[H], Awaitable[None]]
) -> dict[str, Any]:
    try:
        layout = await handle.get_layout()
    except BaseException as exc:
        # A refused session is discarded by its owner. A cleanup RPC through it
        # can mask the refusal and defeat the owner's cooldown.
        if not getattr(exc, "qlik_session_limit", False):
            await destroy(handle)
        raise
    await destroy(handle)
    return layout
