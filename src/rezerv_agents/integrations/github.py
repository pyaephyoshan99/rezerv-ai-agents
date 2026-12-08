"""GitHub App client (BUILD_SPEC.md section 8.2). Only the control service uses it; workers never do.

- Authenticates as the App with a short-lived RS256 JWT, then uses an **installation token** limited to one
  repo and to the permissions the pilot needs (contents, pull requests, issues). Tokens are cached in memory
  and refreshed 5 minutes before they expire (they last 1 hour).
- Talks to the REST API with httpx (``X-GitHub-Api-Version: 2022-11-28``, supported until 2028-03-10).
- Git over HTTPS gets the token through ``git_auth_env``: an ``http.<url>.extraHeader`` set in git's
  *environment* (``GIT_CONFIG_COUNT``), so it never appears in argv, a remote URL or ``.git/config``.
- Webhook deliveries are checked with ``verify_signature`` (HMAC-SHA256, ``X-Hub-Signature-256``).
- Rules PRs (M8) are made through the contents API without a clone: ``create_branch`` and ``put_file`` refuse
  any branch outside ``agent/`` (no writes to the base branch or anyone's branch).

Secrets (the App's private key, the webhook secret) are read from the environment by ``load_credentials``
and never logged: error messages carry only the method, path, status and GitHub's message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from rezerv_agents.config import GitHubSettings
from rezerv_agents.logs import get_logger, redact

API_VERSION = "2022-11-28"
JWT_LIFETIME_SECONDS = 9 * 60  # GitHub allows at most 10 minutes
JWT_BACKDATE_SECONDS = 60  # clock drift allowance recommended by GitHub
TOKEN_REFRESH_MARGIN_SECONDS = 5 * 60
# What the service needs on a pilot repo (section 8.2). Checks are read through webhooks, not tokens.
TOKEN_PERMISSIONS = {"contents": "write", "pull_requests": "write", "issues": "write"}
MAX_BODY_CHARS = 65_000  # GitHub's limit for PR bodies and comments is 65,536
SIGNATURE_PREFIX = "sha256="
AGENT_BRANCH_PREFIX = "agent/"  # the only branches the service may create or write to (section 14)
MAX_FILE_BYTES = 1_000_000  # larger files are not read through the contents API

PRIVATE_KEY_FILE_ENV = "GITHUB_APP_PRIVATE_KEY_FILE"
PRIVATE_KEY_ENV = "GITHUB_APP_PRIVATE_KEY"
WEBHOOK_SECRET_ENV = "GITHUB_WEBHOOK_SECRET"  # noqa: S105 - the variable's name, not a secret

_log = get_logger(__name__)


class GitHubError(Exception):
    """A GitHub API call failed. The message never contains a token."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubNotConfiguredError(GitHubError):
    pass


@dataclass(frozen=True)
class GitHubCredentials:
    app_id: str
    private_key: str = field(repr=False)
    webhook_secret: str = field(repr=False)


def load_credentials(settings: GitHubSettings, env: Mapping[str, str]) -> GitHubCredentials:
    """The App's credentials from the service's environment. Raises if anything is missing."""
    if not settings.enabled or settings.app_id is None:
        raise GitHubNotConfiguredError("GitHub is not configured: set github.app_id and github.repos")
    key = env.get(PRIVATE_KEY_ENV, "")
    key_file = env.get(PRIVATE_KEY_FILE_ENV, "")
    if not key and key_file:
        try:
            key = Path(key_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise GitHubNotConfiguredError(
                f"cannot read {PRIVATE_KEY_FILE_ENV} ({type(exc).__name__})"
            ) from exc
    if "PRIVATE KEY-----" not in key:
        raise GitHubNotConfiguredError(
            f"the GitHub App private key is missing: set {PRIVATE_KEY_FILE_ENV} to the .pem file's path"
        )
    secret = env.get(WEBHOOK_SECRET_ENV, "")
    if not secret:
        raise GitHubNotConfiguredError(
            f"{WEBHOOK_SECRET_ENV} is not set (webhook deliveries can't be verified)"
        )
    return GitHubCredentials(app_id=settings.app_id, private_key=key, webhook_secret=secret)


def app_jwt(app_id: str, private_key: str, *, now: float) -> str:
    issued = int(now) - JWT_BACKDATE_SECONDS
    return jwt.encode(
        {"iat": issued, "exp": int(now) + JWT_LIFETIME_SECONDS, "iss": app_id}, private_key, algorithm="RS256"
    )


def git_auth_env(token: str, git_url: str) -> dict[str, str]:
    """Environment for one git command that authenticates to ``git_url`` with an installation token."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{git_url.rstrip('/')}/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """True if ``header`` (``X-Hub-Signature-256``) is the HMAC-SHA256 of ``body`` with ``secret``."""
    if not secret or not header or not header.startswith(SIGNATURE_PREFIX):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(SIGNATURE_PREFIX + expected, header)


def clone_url(settings: GitHubSettings, repo: str) -> str:
    return f"{settings.git_url.rstrip('/')}/{repo}.git"


def truncate_body(text: str) -> str:
    if len(text) <= MAX_BODY_CHARS:
        return text
    return text[: MAX_BODY_CHARS - 40] + "\n\n_(truncated)_\n"


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str


@dataclass(frozen=True)
class RepoFile:
    path: str
    text: str
    sha: str  # blob SHA, needed to update the file


@dataclass
class _CachedToken:
    token: str = field(repr=False)
    expires_at: float


class GitHubClient:
    """REST calls the service makes as the App. One instance per process; pass it explicitly."""

    def __init__(
        self,
        *,
        settings: GitHubSettings,
        credentials: GitHubCredentials,
        client: httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._credentials = credentials
        self._client = client
        self._clock = clock
        self._tokens: dict[str, _CachedToken] = {}

    @property
    def webhook_secret(self) -> str:
        return self._credentials.webhook_secret

    # ------------------------------------------------------------------ authentication

    def _jwt(self) -> str:
        return app_jwt(self._credentials.app_id, self._credentials.private_key, now=self._clock())

    async def installation_token(self, repo: str) -> str:
        """A token for ``repo`` only, with the pilot permissions. Cached until 5 minutes before expiry."""
        self._check_repo(repo)
        cached = self._tokens.get(repo)
        if cached is not None and cached.expires_at - TOKEN_REFRESH_MARGIN_SECONDS > self._clock():
            return cached.token
        app_token = self._jwt()
        installation = await self._call("GET", f"/repos/{repo}/installation", token=app_token)
        installation_id = int(installation["id"])
        _, name = repo.split("/", 1)
        data = await self._call(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            token=app_token,
            json={"repositories": [name], "permissions": TOKEN_PERMISSIONS},
        )
        token = str(data["token"])
        expires_at = _parse_time(str(data.get("expires_at", "")), default=self._clock() + 3600)
        self._tokens[repo] = _CachedToken(token=token, expires_at=expires_at)
        _log.info("github installation token issued", extra={"repo": repo, "installation": installation_id})
        return token

    async def git_env(self, repo: str) -> dict[str, str]:
        return git_auth_env(await self.installation_token(repo), self.settings.git_url)

    # ------------------------------------------------------------------ pull requests and comments

    async def create_draft_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> PullRequest:
        return await self.create_pr(repo, head=head, base=base, title=title, body=body, draft=True)

    async def create_pr(
        self, repo: str, *, head: str, base: str, title: str, body: str, draft: bool
    ) -> PullRequest:
        _check_agent_branch(head)
        data = await self._repo_call(
            "POST",
            repo,
            f"/repos/{repo}/pulls",
            json={
                "title": title[:256],
                "head": head,
                "base": base,
                "body": truncate_body(body),
                "draft": draft,
            },
        )
        return PullRequest(number=int(data["number"]), url=str(data["html_url"]))

    async def find_open_pr(self, repo: str, *, head: str) -> PullRequest | None:
        """The open PR from branch ``head`` of ``repo``, if any (a retried publish must not open another)."""
        owner = repo.split("/", 1)[0]
        token = await self.installation_token(repo)
        items = await self._call_list(
            "GET", f"/repos/{repo}/pulls?state=open&head={owner}:{head}", token=token
        )
        for item in items:
            return PullRequest(number=int(item["number"]), url=str(item["html_url"]))
        return None

    async def update_pr_body(self, repo: str, number: int, body: str) -> None:
        await self._repo_call(
            "PATCH", repo, f"/repos/{repo}/pulls/{number}", json={"body": truncate_body(body)}
        )

    async def comment(self, repo: str, number: int, body: str) -> None:
        await self._repo_call(
            "POST", repo, f"/repos/{repo}/issues/{number}/comments", json={"body": truncate_body(body)}
        )

    # ------------------------------------------------------------------ contents (rules PRs, M8)

    async def default_branch(self, repo: str) -> str:
        data = await self._repo_call("GET", repo, f"/repos/{repo}")
        branch = data.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise GitHubError(f"GitHub did not report a default branch for {repo}")
        return branch

    async def get_file(self, repo: str, path: str, *, ref: str) -> RepoFile | None:
        """A UTF-8 text file at ``ref``, or None if it does not exist."""
        try:
            data = await self._repo_call("GET", repo, _contents_path(repo, path, ref))
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if data.get("type") != "file":
            raise GitHubError(f"{path} in {repo} is not a file")
        if int(data.get("size") or 0) > MAX_FILE_BYTES or data.get("encoding") != "base64":
            raise GitHubError(f"{path} in {repo} is too large to read through the API")
        try:
            text = base64.b64decode(str(data.get("content") or "")).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise GitHubError(f"{path} in {repo} is not UTF-8 text") from exc
        return RepoFile(path=path, text=text, sha=str(data.get("sha") or ""))

    async def list_dir(self, repo: str, path: str, *, ref: str) -> list[str]:
        """Names of the files (not directories) in ``path`` at ``ref``; empty if it does not exist."""
        token = await self.installation_token(repo)
        try:
            items = await self._call_list("GET", _contents_path(repo, path, ref), token=token)
        except GitHubError as exc:
            if exc.status == 404:
                return []
            raise
        return sorted(
            str(i["name"]) for i in items if i.get("type") == "file" and isinstance(i.get("name"), str)
        )

    async def branch_sha(self, repo: str, branch: str) -> str | None:
        """The commit ``branch`` points to, or None if it does not exist."""
        try:
            data = await self._repo_call(
                "GET", repo, f"/repos/{repo}/git/ref/heads/{quote(branch, safe='/')}"
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        sha = (data.get("object") or {}).get("sha")
        if not isinstance(sha, str):
            raise GitHubError(f"GitHub returned no commit for {branch} in {repo}")
        return sha

    async def create_branch(self, repo: str, branch: str, *, sha: str) -> None:
        """Create ``agent/...`` at ``sha``. Refuses any other branch name."""
        _check_agent_branch(branch)
        await self._repo_call(
            "POST", repo, f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha}
        )

    async def put_file(
        self, repo: str, path: str, *, text: str, branch: str, message: str, sha: str | None
    ) -> None:
        """Create or update ``path`` on ``agent/...`` in one commit. Refuses any other branch."""
        _check_agent_branch(branch)
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            body["sha"] = sha
        await self._repo_call("PUT", repo, f"/repos/{repo}/contents/{quote(path)}", json=body)

    # ------------------------------------------------------------------ plumbing

    def _check_repo(self, repo: str) -> None:
        if not self.settings.is_github_repo(repo):
            raise GitHubError(f"{repo} is not one of the configured pilot repos")

    async def _repo_call(
        self, method: str, repo: str, path: str, *, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._call(method, path, token=await self.installation_token(repo), json=json)

    async def _call_list(self, method: str, path: str, *, token: str) -> list[dict[str, Any]]:
        data = await self._call(method, path, token=token)
        items = data.get("items", [])
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    async def _call(
        self, method: str, path: str, *, token: str, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "rezerv-agents",
        }
        url = self.settings.api_url.rstrip("/") + path
        try:
            response = await self._client.request(method, url, headers=headers, json=json)
        except httpx.HTTPError as exc:
            raise GitHubError(f"GitHub {method} {path} failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise GitHubError(
                f"GitHub {method} {path} returned {response.status_code}: {_message(response)}",
                status=response.status_code,
            )
        if not response.content:
            return {}
        data = response.json()
        return data if isinstance(data, dict) else {"items": data}


def _check_agent_branch(branch: str) -> None:
    if not branch.startswith(AGENT_BRANCH_PREFIX) or ".." in branch or branch.endswith("/"):
        raise GitHubError(f"refusing to write to branch {branch!r}: only {AGENT_BRANCH_PREFIX}* branches")


def _contents_path(repo: str, path: str, ref: str) -> str:
    return f"/repos/{repo}/contents/{quote(path)}?ref={quote(ref, safe='')}"


def _message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return redact(response.text[:200])
    message = str(data.get("message", "")) if isinstance(data, dict) else ""
    errors = data.get("errors") if isinstance(data, dict) else None
    if errors:
        message += f" {errors}"
    return redact(message[:500])


def _parse_time(value: str, *, default: float) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return default
