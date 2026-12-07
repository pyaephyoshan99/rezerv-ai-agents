"""The control service's HTTP API. M5: the GitHub webhook endpoint (the Console API arrives in M7)."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rezerv_agents.api.github_webhooks import MAX_BODY_BYTES, GitHubWebhooks

GITHUB_WEBHOOK_PATH = "/webhooks/github"


def create_api_app(*, github: GitHubWebhooks | None) -> FastAPI:
    app = FastAPI(title="rezerv-agents", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(GITHUB_WEBHOOK_PATH)
    async def github_webhook(request: Request) -> JSONResponse:
        if github is None:
            return JSONResponse({"outcome": "GitHub is not configured"}, status_code=404)
        length = request.headers.get("content-length")
        if length is not None and length.isdigit() and int(length) > MAX_BODY_BYTES:
            return JSONResponse({"outcome": "payload too large"}, status_code=413)
        result = await github.handle(
            event=request.headers.get("x-github-event"),
            delivery=request.headers.get("x-github-delivery"),
            signature=request.headers.get("x-hub-signature-256"),
            body=await request.body(),
        )
        return JSONResponse(result.body(), status_code=result.status)

    return app
