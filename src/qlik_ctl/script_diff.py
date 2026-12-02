"""Create a private offline diff without printing QVS source to the terminal."""

import hashlib
from difflib import diff_bytes, unified_diff
from pathlib import Path
from typing import Any

from .artifacts import durable_bytes


def _lines(data: bytes) -> list[bytes]:
    parts = data.split(b"\n")
    return [part + b"\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def write_diff(before: Path, candidate: Path, output: Path) -> dict[str, Any]:
    original, proposed = before.read_bytes(), candidate.read_bytes()
    diff = diff_bytes(
        unified_diff, _lines(original), _lines(proposed), b"before.qvs", b"candidate.qvs"
    )
    durable_bytes(
        output,
        b"".join(
            line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n"
            for line in diff
        ),
    )
    return {
        "changed": original != proposed,
        "beforeSha256": hashlib.sha256(original).hexdigest(),
        "candidateSha256": hashlib.sha256(proposed).hexdigest(),
        "output": str(output),
    }
