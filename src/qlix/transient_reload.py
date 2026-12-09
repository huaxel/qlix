"""Reload an operator-pinned script in a disposable session app."""

import re
from hashlib import sha256
from typing import Any

from .engine.client import EngineSession, QlikSessionLimitError
from .engine.load_script import get_script, set_script
from .engine.reload import ReloadRejectedError, ReloadUncertainError, reload_open_document


def validate_digest(digest: str) -> None:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("SHA-256 pin must be 64 lowercase hexadecimal characters.")


def require_pinned(script: object, digest: str) -> str:
    validate_digest(digest)
    if not isinstance(script, str) or sha256(script.encode()).hexdigest() != digest:
        raise ValueError("Script does not match the pinned SHA-256.")
    return script


def parse_expectation(raw: object) -> tuple[str, str]:
    if isinstance(raw, str) and not any(c in raw for c in "\r\n"):
        expression, separator, value = raw.rpartition("=")
        if separator and expression.strip() and len(expression) <= 1024:
            return expression, value
    raise ValueError("Expectation must be a single-line EXPR=VALUE with a non-empty expression.")


async def reload_transient(
    session: EngineSession, script: str, *, digest: str, expect: tuple[str, str] | None = None
) -> dict[str, Any]:
    """Use a dedicated session that the caller closes; never open or save an app."""
    require_pinned(script, digest)
    phase = "create transient app"
    try:
        reply = await session.rpc(-1, "CreateSessionApp")
        doc = reply.get("qReturn", reply)
        handle = doc.get("qHandle")
        app_id = doc.get("qGenericId") or reply.get("qSessionAppId")
        if (
            type(handle) is not int
            or handle <= 0
            or not (isinstance(app_id, str) and app_id.startswith("SessionApp_"))
        ):
            raise ValueError("invalid transient app response")

        phase = "verify exact script readback"
        await set_script(session, handle, script)
        if await get_script(session, handle) != script:
            raise ValueError("script readback mismatch")

        phase = "reload transient script"
        await reload_open_document(session, handle, timeout_seconds=60, poll_seconds=2)

        if expect is not None:
            phase = "verify transient reload expectation"
            expression, value = expect
            result = await session.rpc(handle, "Evaluate", [expression])
            if result.get("qReturn") != value:
                raise ValueError("expected value not returned")
    except ReloadRejectedError:
        raise ValueError("Engine rejected the disposable reload.") from None
    except QlikSessionLimitError:
        raise QlikSessionLimitError(
            "Qlik session limit reached during disposable reload."
        ) from None
    except ReloadUncertainError as exc:
        if isinstance(exc.__cause__, QlikSessionLimitError):
            raise QlikSessionLimitError(
                "Qlik session limit reached during disposable reload."
            ) from None
        raise ValueError(
            "Disposable reload outcome uncertain; ask QA to verify before retry."
        ) from None
    except Exception:
        raise ValueError(f"Could not {phase}; no acceptance receipt.") from None
    return {
        "script_sha256": digest,
        "reload_finished": True,
        "expectation": {"expression": expect[0], "value": expect[1]} if expect else None,
        "persisted": False,
    }
