"""Canonical normalization for Qlik Sense HTTPS server and virtual-proxy base URLs."""

from __future__ import annotations

import re
from urllib.parse import urlsplit


def endpoint(url: str) -> str:
    p = urlsplit(url)
    try:
        port = p.port
    except ValueError:
        raise ValueError(
            "use an HTTPS server/virtual-proxy URL without credentials or parameters"
        ) from None
    if (
        p.scheme != "https"
        or not p.hostname
        or any(char.isspace() or ord(char) < 32 for char in url)
        or (port is not None and not 1 <= port <= 65535)
        or p.username is not None
        or p.password is not None
        or p.query
        or p.fragment
        or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", p.path)
    ):
        raise ValueError("use an HTTPS server/virtual-proxy URL without credentials or parameters")
    path = p.path.rstrip("/")
    segments = [s.lower() for s in path.split("/") if s]
    if segments and (segments[-1] == "hub" or "sense" in segments or "app" in segments):
        raise ValueError(
            "use the HTTPS server/virtual-proxy base URL, not a Hub, app, or sheet URL"
        )
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port not in (None, 443) else host
    return "https://" + netloc + path
