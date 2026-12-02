"""Private, atomically installed local workflow artifacts."""

import json
import os
import uuid
from pathlib import Path
from typing import Any


def durable_json(path: Path, value: dict[str, Any], *, replace: bool = False) -> None:
    """Serialize and atomically install a private JSON artifact."""
    payload = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    durable_bytes(path, payload.encode("utf-8"), replace=replace)


def durable_bytes(path: Path, payload: bytes, *, replace: bool = False) -> None:
    """Private artifact, fsynced and atomically installed; no clobber by default."""
    if path.exists() and not replace:
        raise FileExistsError(f"Artifact already exists: {path}")
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            # The destination must not exist at installation time, even if another
            # process creates it after the pre-existence check above.
            os.link(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
