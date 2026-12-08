"""Links into the Console. It is a single page that routes with the URL fragment, so a run's page is
``<console_url>/#/runs/<run id>``; a plain path such as ``/runs/<run id>`` is the JSON API, not a page."""

from __future__ import annotations


def console_run_url(base: str, run_id: str) -> str:
    """The Console page for ``run_id``. ``base`` is ``asana.console_url``, with or without ``/#/``."""
    root = base.rstrip("/").removesuffix("#").rstrip("/")
    return f"{root}/#/runs/{run_id}"
