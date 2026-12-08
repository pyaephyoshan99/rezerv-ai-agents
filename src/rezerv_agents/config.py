"""Service settings: environment variables plus an optional YAML config file.

Precedence (highest first): explicit keyword arguments, environment variables (``REZERV_`` prefix,
``__`` for nesting, e.g. ``REZERV_MODELS__PLANNER``), the YAML config file, then the defaults below.

No secrets live here. Credentials (Claude API key, GitHub App key, Asana token) are read at runtime from
the environment or the secret store by the components that need them, never from a committed file.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)


class AgentRole(StrEnum):
    """Every role that makes model calls. Section 6.2 of BUILD_SPEC.md, plus rule drafting (9.4)."""

    INTAKE = "intake"
    CONTEXT = "context"
    PLANNER = "planner"
    TESTER = "tester"
    CODER = "coder"
    REVIEWER = "reviewer"
    RULE_DRAFTER = "rule_drafter"


class ModelSettings(BaseModel):
    """Model ID per agent role. Defaults follow BUILD_SPEC.md section 6.2; override per role via config."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intake: str = "claude-haiku-5-5"
    context: str = "claude-haiku-5-5"
    planner: str = "claude-opus-5-5"
    tester: str = "claude-sonnet-5-5"
    coder: str = "claude-sonnet-5-5"
    reviewer: str = "claude-opus-5-5"
    rule_drafter: str = "claude-haiku-5-5"

    def for_role(self, role: AgentRole) -> str:
        model: str = getattr(self, role.value)
        return model


class CommandSettings(BaseModel):
    """Defaults for the safe command runner (BUILD_SPEC.md section 7.3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_seconds: int = Field(default=600, gt=0)
    output_cap_bytes: int = Field(default=20_000, gt=0)
    env_allowlist: tuple[str, ...] = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "DOTNET_CLI_TELEMETRY_OPTOUT",
        "DOTNET_NOLOGO",
        "DOTNET_CLI_HOME",
        "NUGET_PACKAGES",
    )


class GitSettings(BaseModel):
    """Identity used for agent commits in run workspaces."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    author_name: str = Field(default="rezerv-agents", min_length=1)
    author_email: str = Field(default="rezerv-agents@localhost", min_length=3)


class JobSettings(BaseModel):
    """The Postgres-backed job runner (stages as resumable jobs)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    poll_interval_seconds: float = Field(default=1.0, gt=0)
    # A job still "running" after this long belonged to a process that died; its run goes to NEEDS_HUMAN.
    stale_after_seconds: int = Field(default=3 * 60 * 60, gt=0)


class TokenPrices(BaseModel):
    """USD per million tokens for one pricing tier of one model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_write_5m: float = Field(ge=0)
    cache_write_1h: float = Field(ge=0)
    cache_read: float = Field(ge=0)


class ModelPrice(TokenPrices):
    """Prices for one model. Some models charge more for long prompts (``long_prompt_over`` tokens, counting
    input, cache writes and cache reads); such a request is priced entirely at ``long_prompt``."""

    long_prompt_over: int | None = Field(default=None, gt=0)
    long_prompt: TokenPrices | None = None


# From https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-07): standard prices, global
# inference, no batch or fast mode. Override in config if prices change.
DEFAULT_PRICES: dict[str, ModelPrice] = {
    "claude-opus-5-5": ModelPrice(input=4, output=20, cache_write_5m=5, cache_write_1h=8, cache_read=0.20),
    "claude-sonnet-5-5": ModelPrice(
        input=2, output=10, cache_write_5m=2.5, cache_write_1h=4, cache_read=0.10
    ),
    "claude-haiku-5-5": ModelPrice(
        input=0.10,
        output=0.50,
        cache_write_5m=0.125,
        cache_write_1h=0.20,
        cache_read=0.01,
        long_prompt_over=100_000,
        long_prompt=TokenPrices(
            input=0.50, output=2.50, cache_write_5m=0.625, cache_write_1h=1, cache_read=0.05
        ),
    ),
}


class GatewaySettings(BaseModel):
    """The LLM gateway (BUILD_SPEC.md section 11). The upstream API key is NOT here: it comes from the
    control service's environment (``ANTHROPIC_API_KEY``) and is never given to workers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8787, ge=0, le=65535)  # `serve`; interactive commands use a free port
    upstream_url: str = "https://api.anthropic.com"
    upstream_timeout_seconds: float = Field(default=600, gt=0)
    daily_usd: float = Field(default=50, gt=0)  # UTC calendar day, all runs
    monthly_usd: float = Field(default=500, gt=0)  # UTC calendar month, all runs ("global" in section 10)
    max_request_bytes: int = Field(default=32 * 1024 * 1024, gt=0)  # the Messages API's own request limit
    # Each call reserves its worst-case cost before it is sent (budgets are a hard cap). The prompt is
    # estimated at one token per this many request bytes; real prompts average well over 3 bytes per token.
    reserve_bytes_per_token: float = Field(default=3, gt=0)
    # A reservation stops counting after this long; normally the call is recorded and it is released much
    # sooner. It only matters if the gateway dies mid-call.
    reservation_ttl_seconds: float = Field(default=3600, gt=0)
    # The most output tokens the agents' Claude CLI asks for in one call (CLAUDE_CODE_MAX_OUTPUT_TOKENS, set
    # in the worker). Left alone, the CLI asks for up to 128,000, so each call would reserve $1.28 (Sonnet) to
    # $2.56 (Opus) of output and a run would hit its budget early. Includes thinking. 1,024 is the CLI's
    # thinking floor; 128,000 its own cap.
    worker_max_output_tokens: int = Field(default=32_000, ge=1024, le=128_000)
    prices: dict[str, ModelPrice] = Field(default_factory=lambda: dict(DEFAULT_PRICES))


REPO_FULL_NAME = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$"


class GitHubSettings(BaseModel):
    """The GitHub integration (BUILD_SPEC.md section 8.2). Off until ``app_id`` and ``repos`` are set.

    No secrets here: the App's private key and the webhook secret come from the control service's environment
    (``GITHUB_APP_PRIVATE_KEY_FILE`` or ``GITHUB_APP_PRIVATE_KEY``, and ``GITHUB_WEBHOOK_SECRET``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str | None = None  # TODO(human): the GitHub App's ID or client ID (section 17, item 5)
    # Pilot repos as "owner/name". A run whose --repo is one of these goes through GitHub (draft PR).
    repos: tuple[Annotated[str, StringConstraints(pattern=REPO_FULL_NAME)], ...] = ()
    # TODO(human): GitHub logins allowed to use `/agent fix` and `/remember` (compared case-insensitively).
    allowed_users: tuple[str, ...] = ()
    api_url: str = "https://api.github.com"
    git_url: str = "https://github.com"  # clone/push base: <git_url>/<owner>/<name>.git
    # The webhook endpoint (`serve`): POST http://<webhook_host>:<webhook_port>/webhooks/github
    webhook_host: str = "127.0.0.1"
    webhook_port: int = Field(default=8788, ge=0, le=65535)
    timeout_seconds: float = Field(default=30, gt=0)

    @property
    def enabled(self) -> bool:
        return self.app_id is not None and bool(self.repos)

    def is_github_repo(self, repo: str) -> bool:
        return repo in self.repos

    def is_allowed(self, login: str) -> bool:
        return login.lower() in {user.lower() for user in self.allowed_users}


class AsanaFields(BaseModel):
    """GIDs of the pilot project's custom fields (section 8.1). Option GIDs are looked up by name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_status: str  # enum: "Ready for agent" + the section 5 statuses
    repo: str  # enum: one option per repo (see AsanaSettings.repos)
    risk: str  # enum: low / medium / high (written by the system)
    run_id: str  # text (written by the system)
    task_type: str | None = None  # optional enum: bug / feature / chore


class AsanaSettings(BaseModel):
    """The Asana integration (BUILD_SPEC.md section 8.1). Off until ``project_gid`` and ``fields`` are set.

    The access token is not here: it comes from ``ASANA_ACCESS_TOKEN`` in the control service's environment.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_gid: str | None = None  # TODO(human): section 17, item 6
    project_gid: str | None = None  # TODO(human): the pilot (or sandbox) project
    fields: AsanaFields | None = None  # TODO(human): the four custom fields' GIDs
    # TODO(human): Asana user GIDs allowed to trigger runs and use /approve, /revise, /stop, /remember.
    allowed_users: tuple[str, ...] = ()
    # Repo field option name -> repo: "owner/name" (one of github.repos) or a local path.
    repos: dict[str, str] = Field(default_factory=dict)
    console_url: str | None = None  # linked from comments once the Console exists (M7)
    api_url: str = "https://app.asana.com/api/1.0"
    timeout_seconds: float = Field(default=30, gt=0)
    poll_interval_seconds: float = Field(default=5, gt=0)  # `serve --asana-poll`
    sync_interval_seconds: float = Field(default=2, gt=0)  # status/comment outbox and event inbox
    handshake_window_seconds: int = Field(default=120, gt=0)
    max_attachment_bytes: int = Field(default=200_000, gt=0)  # per .txt/.md/.log attachment
    max_pdf_bytes: int = Field(default=5_000_000, gt=0)  # larger PDFs are listed by name only
    max_pdf_pages: int = Field(default=30, gt=0)
    max_task_chars: int = Field(default=60_000, gt=0)  # whole task text given to agents

    @property
    def enabled(self) -> bool:
        return self.project_gid is not None and self.fields is not None

    def is_allowed(self, user_gid: str | None) -> bool:
        return bool(user_gid) and user_gid in self.allowed_users


def _default_tools_dir() -> Path:
    # Same layout as the prompts: repository root /tools.
    return Path(__file__).resolve().parents[2] / "tools"


class KnowledgeSettings(BaseModel):
    """Knowledge layer (BUILD_SPEC.md sections 12.5 and 16, M9): symbol index, summaries, Context agent.

    ``enabled`` turns the context stage on in ``run`` and ``serve``. Off, runs go straight from intake to
    planning, as before M9 (useful to compare token use).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    cache_dir: Path = Path("var/knowledge")  # <repo>/<sha>.json
    indexer_project: Path = Field(default_factory=lambda: _default_tools_dir() / "roslyn-indexer")
    indexer_build_dir: Path = Path("var/tools/roslyn-indexer")
    timeout_seconds: int = Field(default=600, gt=0)
    max_index_bytes: int = Field(default=50_000_000, gt=0)
    summary_batch_size: int = Field(default=15, gt=0, le=50)  # folders per summary call
    max_new_summaries_per_run: int = Field(default=60, ge=0)  # the rest wait for the next run
    summary_max_cost_usd: float = Field(default=0.10, gt=0)  # per summary call (Haiku)
    context_max_cost_usd: float = Field(default=0.50, gt=0)  # the Context agent's call
    max_overview_chars: int = Field(default=12_000, gt=0)


class RulesSettings(BaseModel):
    """Rule proposals (BUILD_SPEC.md section 9.4, M8): drafting in ``serve``, approval, rules PRs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Section 9.4: the approver must not be the proposer "if more than one member exists". Set true only for a
    # one-person pilot, where nobody else could approve.
    single_member_pilot: bool = False
    draft_max_cost_usd: float = Field(default=0.10, gt=0)  # per drafting call (Haiku)
    draft_max_turns: int = Field(default=2, gt=0)
    max_draft_attempts: int = Field(default=3, gt=0)
    max_pr_attempts: int = Field(default=5, gt=0)
    retry_after_seconds: float = Field(default=60, ge=0)
    lease_seconds: float = Field(default=300, gt=0)  # a crashed process's claim expires after this
    interval_seconds: float = Field(default=5, gt=0)  # how often `serve` looks for work


def _default_console_dir() -> Path:
    # Repository root /console/dist (editable install). Override with REZERV_CONSOLE__STATIC_DIR.
    return Path(__file__).resolve().parents[2] / "console" / "dist"


class ConsoleSettings(BaseModel):
    """The Agent Console (``rezerv-agents console``, BUILD_SPEC.md section 16, M7).

    Until company SSO is configured (``TODO(human)``, section 17 item 7) the Console has no login, so it only
    listens on a loopback address: anyone who can reach it acts as the OS user running it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8790, ge=0, le=65535)
    static_dir: Path = Field(default_factory=lambda: _default_console_dir())  # `npm run build` output


# Local development database from docker/compose.dev.yml: bound to 127.0.0.1, no password (trust auth).
# Real deployments set REZERV_DATABASE_URL; credentials never live in code or config files.
DEV_DATABASE_URL = "postgresql+asyncpg://rezerv@127.0.0.1:5433/rezerv_agents"


class Settings(BaseSettings):
    """Top-level settings for the control service and CLI."""

    model_config = SettingsConfigDict(
        env_prefix="REZERV_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    models: ModelSettings = ModelSettings()
    commands: CommandSettings = CommandSettings()
    git: GitSettings = GitSettings()
    transcripts_dir: Path = Path("var/transcripts")
    workspaces_dir: Path = Path("var/workspaces")
    runs_dir: Path = Path("var/runs")
    evals_dir: Path = Path("var/evals")  # `eval`: one folder per eval (task copies, report.json)
    database_url: str = DEV_DATABASE_URL
    jobs: JobSettings = JobSettings()
    gateway: GatewaySettings = GatewaySettings()
    github: GitHubSettings = GitHubSettings()
    asana: AsanaSettings = AsanaSettings()
    console: ConsoleSettings = ConsoleSettings()
    rules: RulesSettings = RulesSettings()
    knowledge: KnowledgeSettings = KnowledgeSettings()
    prompts_dir: Path = Field(default_factory=lambda: _default_prompts_dir())

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # dotenv is deliberately not a source: .env files are a common way secrets end up in Git.
        return (
            init_settings,
            env_settings,
            YamlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )


def _default_prompts_dir() -> Path:
    # src/rezerv_agents/config.py -> repository root /prompts (editable install and the worker image's
    # /opt/rezerv-agents layout). Override with REZERV_PROMPTS_DIR when installed elsewhere.
    return Path(__file__).resolve().parents[2] / "prompts"


class ConfigFileError(Exception):
    """The settings file is missing or unreadable."""


def load_settings(config_file: Path | None = None) -> Settings:
    """Build settings from the environment and, optionally, a YAML file.

    Returns a fresh object every call; callers pass it explicitly (no global settings).
    """
    if config_file is None:
        return Settings()
    if not config_file.is_file():
        raise ConfigFileError(f"settings file not found: {config_file}")

    class _FileSettings(Settings):
        model_config = SettingsConfigDict(yaml_file=config_file)

    return _FileSettings()
