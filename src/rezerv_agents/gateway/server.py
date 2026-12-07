"""Run a FastAPI app (the gateway, the webhook API) inside the control service's event loop."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Generator
from types import TracebackType

import uvicorn
from fastapi import FastAPI


class _QuietServer(uvicorn.Server):
    """uvicorn without its own signal handlers: Ctrl-C stays with the command that hosts the gateway."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


class GatewayServer:
    """``async with GatewayServer(app, host, port) as base_url: ...`` (port 0 picks a free port)."""

    def __init__(self, app: FastAPI, *, host: str, port: int) -> None:
        self._server = _QuietServer(
            uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False, lifespan="off")
        )
        self._task: asyncio.Task[None] | None = None
        self.base_url = ""

    async def __aenter__(self) -> str:
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            if self._task.done():  # failed to start (e.g. the port is taken): surface the error
                await self._task
                raise RuntimeError("the gateway stopped while starting")
            await asyncio.sleep(0.01)
        host, port = self._server.servers[0].sockets[0].getsockname()[:2]
        self.base_url = f"http://{host}:{port}"
        return self.base_url

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.should_exit = True
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(self._task)


LocalServer = GatewayServer  # the same helper serves the webhook API (``api/app.py``)
