"""Deep links into the Console, which routes with the URL fragment (``#/runs/R-0001``)."""

from __future__ import annotations

import pytest

from rezerv_agents.console_links import console_run_url


@pytest.mark.parametrize(
    "base",
    [
        "https://agents.example.test",
        "https://agents.example.test/",
        "https://agents.example.test/#",
        "https://agents.example.test/#/",
    ],
)
def test_run_link_uses_the_fragment_route(base: str) -> None:
    assert console_run_url(base, "R-0007") == "https://agents.example.test/#/runs/R-0007"


def test_run_link_keeps_a_path_prefix() -> None:
    assert (
        console_run_url("https://example.test/agents/", "R-0007")
        == "https://example.test/agents/#/runs/R-0007"
    )
