"""The control service's HTTP API: the GitHub (M5) and Asana (M6) webhook endpoints.

The Console API arrives in M7.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rezerv_agents.api import asana_webhooks, github_webhooks
from rezerv_agents.api.asana_webhooks import AsanaWebhooks
from rezerv_agents.api.github_webhooks import GitHubWebhooks

GITHUB_WEBHOOK_PATH = "/webhooks/github"
ASANA_WEBHOOK_PATH = "/webhooks/asana"


def _too_large(request: Request, limit: int) -> bool:
    length = request.headers.get("content-length")
    return length is not None and length.isdigit() and int(length) > limit


def create_api_app(*, github: GitHubWebhooks | None, asana: AsanaWebhooks | None = None) -> FastAPI:
    app = FastAPI(title="rezerv-agents", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(GITHUB_WEBHOOK_PATH)
    async def github_webhook(request: Request) -> JSONResponse:
        if github is None:
            return JSONResponse({"outcome": "GitHub is not configured"}, status_code=404)
        if _too_large(request, github_webhooks.MAX_BODY_BYTES):
            return JSONResponse({"outcome": "payload too large"}, status_code=413)
        result = await github.handle(
            event=request.headers.get("x-github-event"),
            delivery=request.headers.get("x-github-delivery"),
            signature=request.headers.get("x-hub-signature-256"),
            body=await request.body(),
        )
        return JSONResponse(result.body(), status_code=result.status)

    @app.post(ASANA_WEBHOOK_PATH)
    async def asana_webhook(request: Request) -> JSONResponse:
        if asana is None:
            return JSONResponse({"outcome": "Asana is not configured"}, status_code=404)
        if _too_large(request, asana_webhooks.MAX_BODY_BYTES):
            return JSONResponse({"outcome": "payload too large"}, status_code=413)
        result = await asana.handle(
            hook_secret=request.headers.get("x-hook-secret"),
            signature=request.headers.get("x-hook-signature"),
            body=await request.body(),
        )
        return JSONResponse(result.body(), status_code=result.status, headers=result.headers)

    return app
