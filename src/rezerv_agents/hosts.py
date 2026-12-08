"""Is a host on this machine only? One check for the Console's listen address (``rezerv-agents console``) and
for its ``Host`` header guard, so the two cannot disagree (docs/reviews/2026-12-08.md, P3)."""

from __future__ import annotations

import ipaddress


def _split(value: str) -> str | None:
    """The host part of ``host``, ``host:port``, ``[v6]`` or ``[v6]:port``; None if malformed."""
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        rest = value[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        inner = value[1:end]
        return inner if ":" in inner else None  # brackets are only for IPv6 literals
    if value.count(":") > 1:
        return value  # a bare IPv6 literal (a listen address such as ``::1``); no port possible
    host, colon, port = value.partition(":")
    if colon and not port.isdigit():
        return None
    return host


def is_loopback_host(value: str) -> bool:
    """True for ``localhost`` and loopback IP literals (``127.0.0.0/8``, ``::1``), with an optional port."""
    host = _split(value.strip().lower())
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
