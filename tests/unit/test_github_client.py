"""GitHub App client: JWT, installation tokens, REST calls, git auth and webhook signatures. No network.

The RSA key is generated per test session; no key is committed.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rezerv_agents.config import GitHubSettings
from rezerv_agents.integrations.github import (
    API_VERSION,
    MAX_BODY_CHARS,
    PRIVATE_KEY_ENV,
    PRIVATE_KEY_FILE_ENV,
    TOKEN_PERMISSIONS,
    WEBHOOK_SECRET_ENV,
    GitHubClient,
    GitHubCredentials,
    GitHubError,
    GitHubNotConfiguredError,
    app_jwt,
    git_auth_env,
    load_credentials,
    verify_signature,
)
from rezerv_agents.logs import redact

REPO = "acme/sandbox"
SETTINGS = GitHubSettings(app_id="12345", repos=(REPO,), allowed_users=("Alice",))
NOW = 1_800_000_000.0
INSTALLATION_TOKEN = "ghs_installation_token_for_tests_000000"  # noqa: S105 - fake


@pytest.fixture(scope="module")
def rsa_key() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


class FakeGitHub:
    """Answers like the GitHub REST API and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_calls = 0
        self.fail: dict[str, httpx.Response] = {}
        self.open_prs: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        key = f"{request.method} {path}"
        if key in self.fail:
            return self.fail[key]
        if key == f"GET /repos/{REPO}/installation":
            return httpx.Response(200, json={"id": 777})
        if key == "POST /app/installations/777/access_tokens":
            self.token_calls += 1
            return httpx.Response(
                201,
                json={
                    "token": f"{INSTALLATION_TOKEN}{self.token_calls}",
                    "expires_at": "2027-01-15T09:00:00Z",
                },
            )
        if key == f"POST /repos/{REPO}/pulls":
            return httpx.Response(201, json={"number": 42, "html_url": f"https://github.com/{REPO}/pull/42"})
        if key == f"GET /repos/{REPO}/pulls":
            return httpx.Response(200, json=self.open_prs)
        if key.startswith(f"PATCH /repos/{REPO}/pulls/") or key.startswith(f"POST /repos/{REPO}/issues/"):
            return httpx.Response(200, json={"id": 1})
        return httpx.Response(404, json={"message": "Not Found"})

    def body(self, index: int) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.requests[index].content)
        return data


def _client(rsa_key: tuple[str, str], fake: FakeGitHub, clock: list[float] | None = None) -> GitHubClient:
    times = clock if clock is not None else [NOW]
    return GitHubClient(
        settings=SETTINGS,
        credentials=GitHubCredentials(app_id="12345", private_key=rsa_key[0], webhook_secret="s3cret"),  # noqa: S106
        client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        clock=lambda: times[0],
    )


# ---------------------------------------------------------------- JWT and installation tokens


def test_app_jwt_claims(rsa_key: tuple[str, str]) -> None:
    token = app_jwt("12345", rsa_key[0], now=NOW)
    claims = jwt.decode(
        token, rsa_key[1], algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False}
    )
    assert claims["iss"] == "12345"
    assert claims["iat"] == NOW - 60  # backdated for clock drift
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's 10-minute maximum
    assert jwt.get_unverified_header(token)["alg"] == "RS256"


async def test_installation_token_is_scoped_to_one_repo_and_cached(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    client = _client(rsa_key, fake)
    first = await client.installation_token(REPO)
    second = await client.installation_token(REPO)
    assert first == second
    assert fake.token_calls == 1
    lookup, create = fake.requests
    assert lookup.headers["authorization"].startswith("Bearer eyJ")  # the App JWT
    assert lookup.headers["x-github-api-version"] == API_VERSION
    assert fake.body(1) == {"repositories": ["sandbox"], "permissions": TOKEN_PERMISSIONS}
    assert create.url.path == "/app/installations/777/access_tokens"


async def test_installation_token_is_refreshed_before_it_expires(rsa_key: tuple[str, str]) -> None:
    from datetime import datetime

    fake = FakeGitHub()  # its tokens expire at 2027-01-15T09:00:00Z
    expiry = datetime.fromisoformat("2027-01-15T09:00:00+00:00").timestamp()
    clock = [expiry - 3600]
    client = _client(rsa_key, fake, clock)
    await client.installation_token(REPO)
    clock[0] = expiry - 6 * 60  # 6 minutes left: still cached
    await client.installation_token(REPO)
    assert fake.token_calls == 1
    clock[0] = expiry - 4 * 60  # 4 minutes left: refreshed
    await client.installation_token(REPO)
    assert fake.token_calls == 2


async def test_tokens_only_for_configured_repos(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    with pytest.raises(GitHubError, match="not one of the configured pilot repos"):
        await _client(rsa_key, fake).installation_token("acme/production")
    assert fake.requests == []


# ---------------------------------------------------------------- REST calls


async def test_draft_pr_request(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    pr = await _client(rsa_key, fake).create_draft_pr(
        REPO, head="agent/R-0001-x", base="main", title="[Agent] x (R-0001)", body="body"
    )
    assert pr.number == 42
    assert pr.url.endswith("/pull/42")
    request = fake.requests[-1]
    assert request.headers["authorization"] == f"Bearer {INSTALLATION_TOKEN}1"
    assert fake.body(-1) == {
        "title": "[Agent] x (R-0001)",
        "head": "agent/R-0001-x",
        "base": "main",
        "body": "body",
        "draft": True,
    }


async def test_long_bodies_are_truncated(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    await _client(rsa_key, fake).comment(REPO, 42, "x" * 100_000)
    body = fake.body(-1)["body"]
    assert len(body) <= MAX_BODY_CHARS
    assert body.endswith("_(truncated)_\n")


async def test_update_body_and_comment(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    client = _client(rsa_key, fake)
    await client.update_pr_body(REPO, 42, "new body")
    await client.comment(REPO, 42, "hello")
    assert [(r.method, r.url.path) for r in fake.requests[-2:]] == [
        ("PATCH", f"/repos/{REPO}/pulls/42"),
        ("POST", f"/repos/{REPO}/issues/42/comments"),
    ]


async def test_find_open_pr(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    client = _client(rsa_key, fake)
    assert await client.find_open_pr(REPO, head="agent/R-0001-x") is None
    fake.open_prs = [{"number": 9, "html_url": "https://github.com/acme/sandbox/pull/9"}]
    found = await client.find_open_pr(REPO, head="agent/R-0001-x")
    assert found is not None
    assert found.number == 9
    assert fake.requests[-1].url.params["head"] == "acme:agent/R-0001-x"


async def test_errors_carry_githubs_message_but_no_token(rsa_key: tuple[str, str]) -> None:
    fake = FakeGitHub()
    fake.fail[f"POST /repos/{REPO}/pulls"] = httpx.Response(
        422, json={"message": "Validation Failed", "errors": [{"message": "No commits between main and x"}]}
    )
    with pytest.raises(GitHubError) as caught:
        await _client(rsa_key, fake).create_draft_pr(REPO, head="agent/h", base="main", title="t", body="b")
    assert caught.value.status == 422
    assert "Validation Failed" in str(caught.value)
    assert INSTALLATION_TOKEN not in str(caught.value)


async def test_network_errors_become_github_errors(rsa_key: tuple[str, str]) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client = GitHubClient(
        settings=SETTINGS,
        credentials=GitHubCredentials(app_id="12345", private_key=rsa_key[0], webhook_secret="s"),  # noqa: S106
        client=httpx.AsyncClient(transport=httpx.MockTransport(broken)),
    )
    with pytest.raises(GitHubError, match="ConnectError"):
        await client.comment(REPO, 1, "x")


# ---------------------------------------------------------------- credentials


def test_credentials_from_a_key_file(rsa_key: tuple[str, str], tmp_path: Path) -> None:
    key_file = tmp_path / "app.pem"
    key_file.write_text(rsa_key[0])
    creds = load_credentials(SETTINGS, {PRIVATE_KEY_FILE_ENV: str(key_file), WEBHOOK_SECRET_ENV: "s"})
    assert creds.app_id == "12345"
    assert "PRIVATE KEY" not in repr(creds)  # the key and secret never show in logs or tracebacks
    assert "'s'" not in repr(creds)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({WEBHOOK_SECRET_ENV: "s"}, "private key is missing"),
        ({PRIVATE_KEY_ENV: "not a key", WEBHOOK_SECRET_ENV: "s"}, "private key is missing"),
        ({PRIVATE_KEY_FILE_ENV: "/nonexistent/app.pem", WEBHOOK_SECRET_ENV: "s"}, "cannot read"),
        ({PRIVATE_KEY_ENV: "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----"}, WEBHOOK_SECRET_ENV),
    ],
)
def test_missing_credentials_are_refused(env: dict[str, str], message: str) -> None:
    with pytest.raises(GitHubNotConfiguredError, match=message):
        load_credentials(SETTINGS, env)


def test_github_must_be_configured() -> None:
    with pytest.raises(GitHubNotConfiguredError, match="not configured"):
        load_credentials(GitHubSettings(), {})


def test_allowlist_is_case_insensitive() -> None:
    assert SETTINGS.is_allowed("alice")
    assert SETTINGS.is_allowed("ALICE")
    assert not SETTINGS.is_allowed("mallory")
    assert not GitHubSettings().is_allowed("alice")


def test_repo_names_are_validated() -> None:
    with pytest.raises(ValueError, match="repos"):
        GitHubSettings(app_id="1", repos=("not a repo",))


# ---------------------------------------------------------------- git auth and webhook signatures


def test_git_auth_env_uses_a_header_not_the_url() -> None:
    env = git_auth_env("ghs_secret_value_0000000000000000", "https://github.com/")
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    scheme, encoded = env["GIT_CONFIG_VALUE_0"].removeprefix("Authorization: ").split(" ")
    assert scheme == "Basic"
    assert base64.b64decode(encoded).decode() == "x-access-token:ghs_secret_value_0000000000000000"
    assert "ghs_secret" not in redact(env["GIT_CONFIG_VALUE_0"])


def test_signature_matches_githubs_documented_example() -> None:
    # docs.github.com "Validating webhook deliveries": test values
    secret = "It's a Secret to Everybody"  # noqa: S105 - published test vector
    header = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    assert verify_signature(secret, b"Hello, World!", header)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "sha256=0000",
        "sha1=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        "757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
    ],
)
def test_bad_signatures_are_refused(header: str | None) -> None:
    assert not verify_signature("It's a Secret to Everybody", b"Hello, World!", header)


def test_no_secret_refuses_everything() -> None:
    assert not verify_signature("", b"x", "sha256=" + "0" * 64)


def test_github_tokens_are_redacted_in_logs() -> None:
    stateless = "ghs_12345_eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9.c2lnbmF0dXJlc2lnbmF0dXJl"
    assert "eyJ" not in redact(f"token {stateless} leaked")
    assert redact("ghs_" + "a" * 36) == "[REDACTED]"
    assert "eyJhbGci" not in redact("jwt eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9.c2lnbmF0dXJlc2ln")
