"""One content identity for Qlik load scripts across check, plan, and apply."""

from __future__ import annotations

from hashlib import sha256


def normalize_script_text(text: str) -> str:
    """Return the script text as Qlik stores it: no BOM and LF line endings."""
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def script_digest(text: str) -> str:
    """Hash script content with Qlik's BOM/LF normalization applied."""
    return sha256(normalize_script_text(text).encode("utf-8")).hexdigest()
