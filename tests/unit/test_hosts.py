"""The one loopback check shared by ``rezerv-agents console`` (its listen address) and the Console's Host
guard (review P3: they used to disagree, so a valid address could start and then refuse every request)."""

from __future__ import annotations

import pytest

from rezerv_agents.hosts import is_loopback_host


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.2",
        "127.0.0.1:8790",
        "127.255.255.254:1",
        "localhost",
        "LocalHost",
        "localhost:8790",
        "::1",
        "[::1]",
        "[::1]:8790",
        " 127.0.0.1 ",
    ],
)
def test_loopback_hosts(host: str) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "0.0.0.0",  # noqa: S104 - the value under test
        "10.0.0.5",
        "10.0.0.5:8790",
        "::",
        "[::]:8790",
        "console.example",
        "127.0.0.1.evil.example",
        "localhost.evil.example",
        "127.0.0.1:",
        "127.0.0.1:port",
        "127.0.0.1:8790:1",
        "localhost:8790:1",
        "[::1",
        "[::1]x",
        "[::1]:",
        "[127.0.0.1]",
        "127.1",
    ],
)
def test_other_or_malformed_hosts(host: str) -> None:
    assert not is_loopback_host(host)
