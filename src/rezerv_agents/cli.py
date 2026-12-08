"""``rezerv-agents`` command-line interface."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

import typer

from rezerv_agents import __version__
from rezerv_agents.agents.planner import render_plan_markdown
from rezerv_agents.api.asana_webhooks import AsanaWebhooks
from rezerv_agents.checks import CheckRunner, RepoCheckRunner
from rezerv_agents.config import ConfigFileError, Settings, load_settings
from rezerv_agents.db.engine import make_engine
from rezerv_agents.db.store import KillSwitch, RunNotFoundError, RunStore, StoreError
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, RepoConfigError, config_path, load_repo_config
from rezerv_agents.domain.run import Decision, Run
from rezerv_agents.domain.task import Task, TaskType, task_from_markdown
from rezerv_agents.hosts import is_loopback_host
from rezerv_agents.integrations.asana import AsanaClient, AsanaError, AsanaNotConfiguredError
from rezerv_agents.integrations.github import GitHubCredentials, GitHubNotConfiguredError, load_credentials
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.logs import configure_logging
from rezerv_agents.pipeline import GatewayAccess, Services
from rezerv_agents.reporting import exit_code, render_history, render_llm_calls, render_summary, run_record
from rezerv_agents.rule_proposals import RuleProposals
from rezerv_agents.runtime.base import AgentRuntime
from rezerv_agents.runtime.subprocess import SubprocessRuntime
from rezerv_agents.statemachine import TERMINAL, InvalidTransitionError, RunState
from rezerv_agents.workspace import next_run_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from rezerv_agents.evals.report import EvalReport
    from rezerv_agents.knowledge.base import KnowledgeBase

app = typer.Typer(
    name="rezerv-agents",
    help="Rezerv agentic development system: Asana task -> plan -> tests -> code -> review -> PR.",
    no_args_is_help=True,
    add_completion=False,
)


class MissingCredentialsError(Exception):
    pass


AnyRuntime = AgentRuntime | SubprocessRuntime


def default_runtime_factory(settings: Settings) -> AnyRuntime:
    """Real agents: each model attempt runs in a worker process that reaches Claude only via the gateway."""
    return SubprocessRuntime(settings=settings)


def upstream_api_key() -> str:
    """The Claude API key, for the gateway only (section 11). Never passed to agents or workers.

    Until the secret store is set up (open item 3) it comes from this process's ANTHROPIC_API_KEY.
    """
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise MissingCredentialsError(
            "ANTHROPIC_API_KEY is not set. Export the company API key in this shell to run agents "
            "(only the gateway in this process uses it; agents never see it)."
        )
    return key


def default_github_credentials(settings: Settings) -> GitHubCredentials:
    """The GitHub App's key and webhook secret, from this process's environment (section 8.2)."""
    return load_credentials(settings.github, os.environ)


def default_asana_token(settings: Settings) -> str:
    """The Asana bot user's personal access token, from this process's environment (section 8.1)."""
    from rezerv_agents.integrations.asana import load_token

    return load_token(settings.asana, os.environ)


def default_knowledge_factory(settings: Settings, engine: AsyncEngine) -> KnowledgeBase | None:
    """The knowledge layer (M9) when ``knowledge.enabled``: Roslyn indexer plus the summaries table."""
    if not settings.knowledge.enabled:
        return None
    from rezerv_agents.db.knowledge_store import FolderSummaryStore
    from rezerv_agents.knowledge.base import Knowledge
    from rezerv_agents.knowledge.indexer import RoslynIndexer

    return Knowledge(RoslynIndexer(settings.knowledge, settings.commands), FolderSummaryStore(engine))


def default_checks_factory(workspace: Path, repo_config: RepoConfig, settings: Settings) -> CheckRunner:
    return RepoCheckRunner(workspace=workspace, repo_config=repo_config, command_settings=settings.commands)


@dataclass
class AppContext:
    settings: Settings
    runtime_factory: Callable[[Settings], AnyRuntime] = default_runtime_factory
    checks_factory: Callable[[Path, RepoConfig, Settings], CheckRunner] = default_checks_factory
    github_credentials: Callable[[Settings], GitHubCredentials] = default_github_credentials
    github_transport: Any = None  # an httpx transport for GitHub API calls (tests); None = the network
    asana_token: Callable[[Settings], str] = default_asana_token
    asana_transport: Any = None  # an httpx transport for Asana API calls and downloads (tests)
    knowledge_factory: Callable[[Settings, AsyncEngine], KnowledgeBase | None] = default_knowledge_factory


@app.callback()
def _root(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Optional YAML settings file (environment variables override it)."),
    ] = None,
) -> None:
    if isinstance(ctx.obj, AppContext):  # injected (tests)
        return
    try:
        settings = load_settings(config)
    except ConfigFileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    configure_logging(settings.log_level)
    ctx.obj = AppContext(settings=settings)


@app.command()
def version() -> None:
    """Print the rezerv-agents version."""
    typer.echo(__version__)


@app.command("show-models")
def show_models(ctx: typer.Context) -> None:
    """Print the model ID configured for each agent role."""
    settings = ctx.obj.settings
    for role, model in settings.models.model_dump().items():
        typer.echo(f"{role}: {model}")


RepoPathOption = Annotated[
    Path,
    typer.Option(
        "--repo",
        help="Path to the target repo (a git repository containing .agents/config.yaml).",
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
    ),
]
RepoOption = Annotated[
    str,
    typer.Option(
        "--repo",
        help="The target repo: a local path (the branch stays local), or owner/name of a GitHub repo listed "
        "in github.repos (the branch is pushed and a draft PR opened).",
    ),
]


def _target_repo(settings: Settings, repo: str) -> str:
    """``owner/name`` for a configured GitHub repo; otherwise a local repo path, resolved and checked."""
    if settings.github.is_github_repo(repo):
        return repo
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        hint = (
            " (to use a GitHub repo, list it in github.repos)"
            if "/" in repo and not path.parent.exists()
            else ""
        )
        raise RepoConfigError(f"{repo}: not a directory{hint}")
    load_repo_config(path)
    return str(path)


@app.command("validate-config")
def validate_config(repo: RepoPathOption) -> None:
    """Validate a target repo's .agents/config.yaml."""
    try:
        cfg = load_repo_config(repo)
    except RepoConfigError as exc:
        typer.echo(f"invalid: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"ok: {config_path(repo)} (base_branch={cfg.base_branch}, "
        f"{len(cfg.commands.allowed)} allowed command prefixes, {len(cfg.areas)} areas)"
    )


@app.command("index")
def index_command(ctx: typer.Context, repo: RepoPathOption) -> None:
    """Build (or reuse) the symbol index for a local repo's checked-out commit and print what it holds (M9).

    The same index the context stage uses; it is cached in knowledge.cache_dir. Builds the Roslyn indexer
    the first time (needs the .NET SDK).
    """
    from rezerv_agents.knowledge.index import KnowledgeError, read_index
    from rezerv_agents.knowledge.indexer import RoslynIndexer
    from rezerv_agents.workspace import WorkspaceError, run_git

    settings = ctx.ensure_object(AppContext).settings
    root = repo.resolve()

    async def main() -> Path:
        sha = (await run_git(["rev-parse", "HEAD"], cwd=root, git=settings.git)).strip()
        indexer = RoslynIndexer(settings.knowledge, settings.commands)
        return await indexer.index(repo=str(root), root=root, sha=sha)

    try:
        path = asyncio.run(main())
        index = read_index(path, max_bytes=settings.knowledge.max_index_bytes)
    except (KnowledgeError, WorkspaceError) as exc:
        raise _fail(exc) from exc
    kinds: dict[str, int] = {}
    for symbol in index.symbols:
        kinds[symbol.kind] = kinds.get(symbol.kind, 0) + 1
    listed = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items(), key=lambda item: -item[1]))
    references = sum(len(s.references) for s in index.symbols)
    typer.echo(f"{len(index.files)} files, {len(index.symbols)} symbols ({listed}), {references} references")
    typer.echo(f"Index: {path}")


TaskFileOption = Annotated[
    Path,
    typer.Option("--task-file", help="Markdown file describing the task.", exists=True, dir_okay=False),
]
TaskTypeOption = Annotated[Literal["bug", "feature", "chore"], typer.Option("--type", help="Task type.")]
TitleOption = Annotated[str | None, typer.Option("--title", help="Task title (default: first # heading).")]


def _load_task(task_file: Path, task_type: TaskType, title: str | None) -> Task:
    text = task_file.read_text(encoding="utf-8")
    task = task_from_markdown(text, task_type=task_type, fallback_title=title or task_file.stem)
    return task.model_copy(update={"title": title}) if title else task


@app.command()
def plan(
    ctx: typer.Context,
    repo: RepoOption,
    task_file: TaskFileOption,
    task_type: TaskTypeOption = "feature",
    title: TitleOption = None,
) -> None:
    """Submit a task and run it up to its plan: intake, baseline, Planner. Prints the plan.

    The run then waits for `approve` / `revise` / `stop`; `resume` (or `serve`) carries on after approval.
    """
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        target = _target_repo(settings, repo)
        task = _load_task(task_file, task_type, title)
        agents = _agents(app_ctx, github_needed=settings.github.is_github_repo(target))

        async def main(store: RunStore) -> tuple[Run, str]:
            created = await _submit(store, settings, target, task)
            _notify(f"[{created.id}] submitted: {task.title}")
            async with _agent_services(app_ctx, agents, store, port=0) as services:
                final = await JobRunner(store, services).run_until_idle(created.id)
            if final.state != RunState.AWAITING_APPROVAL:
                return final, await _finish(store, settings, final)
            latest = (await store.plans(final.id))[-1]
            return final, "\n\n".join(
                [
                    render_plan_markdown(latest.plan, title=final.task.title),
                    render_summary(final, await store.stage_results(final.id)).strip(),
                    _decide_hint(final.id, latest.version),
                ]
            )

        final, output = asyncio.run(_with_store(settings, main))
    except (RepoConfigError, MissingCredentialsError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    typer.echo(output)
    raise typer.Exit(code=0 if final.state == RunState.AWAITING_APPROVAL else exit_code(final.state))


def _decide_hint(run_id: str, version: int) -> str:
    return (
        f"Decide with: rezerv-agents approve {run_id} --plan-version {version}"
        f" | revise {run_id} --feedback '...' | stop {run_id}"
        f" (then `rezerv-agents resume {run_id}`, or let `serve` continue it)"
    )


# ---------------------------------------------------------------------------------------------- database


class DatabaseUnavailableError(Exception):
    pass


def _db_location(url: str) -> str:
    from sqlalchemy.engine import make_url

    return make_url(url).render_as_string(hide_password=True)


async def _with_store[T](settings: Settings, body: Callable[[RunStore], Awaitable[T]]) -> T:
    """Open the database, run ``body`` with a store, and always close the engine."""
    from sqlalchemy.exc import DBAPIError, OperationalError

    engine = make_engine(settings.database_url)
    try:
        return await body(RunStore(engine))
    except (OperationalError, DBAPIError, OSError) as exc:
        if (
            isinstance(exc, DBAPIError)
            and not exc.connection_invalidated
            and "connect" not in str(exc).lower()
        ):
            raise
        raise DatabaseUnavailableError(
            f"cannot reach the database at {_db_location(settings.database_url)} ({type(exc).__name__}). "
            "Start the local one with: docker compose -f docker/compose.dev.yml up -d "
            "&& uv run rezerv-agents db upgrade"
        ) from exc
    finally:
        await engine.dispose()


def _fail(exc: Exception, code: int = 1) -> typer.Exit:
    typer.echo(f"error: {exc}", err=True)
    return typer.Exit(code=code)


def _notify(message: str) -> None:
    typer.echo(message, err=True)


def _actor() -> str:
    import getpass

    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "engineer"


db_app = typer.Typer(help="Database maintenance.", no_args_is_help=True)
app.add_typer(db_app, name="db")


@db_app.command("upgrade")
def db_upgrade(ctx: typer.Context) -> None:
    """Apply database migrations (safe to run repeatedly)."""
    from rezerv_agents.db.migrate import upgrade

    settings: Settings = ctx.obj.settings
    try:
        upgrade(settings.database_url)
    except Exception as exc:
        raise _fail(
            DatabaseUnavailableError(f"migration failed on {_db_location(settings.database_url)}: {exc}")
        ) from exc
    typer.echo(f"database at {_db_location(settings.database_url)} is up to date")


# ---------------------------------------------------------------------------------------------- runs


def _discard_typeahead() -> None:
    """Drop keys typed while agents were working, so a stray Enter is never read as the answer."""
    if not sys.stdin.isatty():
        return
    try:
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (ImportError, OSError):  # not a POSIX terminal: nothing to flush
        return


async def _terminal_approver(plan: Plan, markdown: str) -> Approval:
    typer.echo(markdown)
    _discard_typeahead()
    answer = typer.prompt("Approve? [y/N/revise]", default="N", show_default=False).strip().lower()
    if answer in ("y", "yes"):
        return Approval(action="approve")
    if answer in ("r", "revise"):
        feedback = typer.prompt("What should the planner change?").strip()
        return Approval(action="revise", feedback=feedback)
    return Approval(action="stop")


@dataclass(frozen=True)
class Agents:
    runtime: AnyRuntime
    api_key: str | None  # set for real agents: the gateway needs it
    github: GitHubCredentials | None = None  # set when GitHub is configured and its credentials are present


def _agents(app_ctx: AppContext, *, github_needed: bool = False) -> Agents:
    """The agent runtime, the upstream key (real agents) and GitHub credentials. Fails before any work."""
    settings = app_ctx.settings
    github: GitHubCredentials | None = None
    if settings.github.enabled or github_needed:
        try:
            github = app_ctx.github_credentials(settings)
        except GitHubNotConfiguredError as exc:
            if github_needed:
                raise MissingCredentialsError(str(exc)) from exc
    runtime = app_ctx.runtime_factory(settings)
    if isinstance(runtime, SubprocessRuntime):
        return Agents(runtime=runtime, api_key=upstream_api_key(), github=github)
    return Agents(runtime=runtime, api_key=None, github=github)


def _require_github(settings: Settings, agents: Agents, run: Run) -> None:
    if settings.github.is_github_repo(run.repo) and agents.github is None:
        raise MissingCredentialsError(
            f"{run.id} works on {run.repo}, but the GitHub App's credentials are not set in this shell"
        )


@asynccontextmanager
async def _agent_services(
    app_ctx: AppContext,
    agents: Agents,
    store: RunStore,
    *,
    port: int,
    webhook_port: int | None = None,
    asana: AsanaWebhooks | None = None,
) -> AsyncIterator[Services]:
    """Services for stage jobs, open for the duration.

    Real agents get the LLM gateway on localhost. With GitHub credentials, jobs get a GitHub client. With
    ``webhook_port`` (``serve``) the webhook endpoints are served too: GitHub's when its credentials are set,
    Asana's when ``asana`` is given.
    """
    import httpx

    from rezerv_agents.api.github_webhooks import GitHubWebhooks

    settings = app_ctx.settings
    async with contextlib.AsyncExitStack() as stack:
        github = None
        github_hooks: GitHubWebhooks | None = None
        if agents.github is not None:
            from rezerv_agents.integrations.github import GitHubClient

            http = await stack.enter_async_context(
                httpx.AsyncClient(timeout=settings.github.timeout_seconds, transport=app_ctx.github_transport)
            )
            github = GitHubClient(settings=settings.github, credentials=agents.github, client=http)
            if webhook_port is not None:
                github_hooks = GitHubWebhooks(
                    store=store, settings=settings, github=github, secret=agents.github.webhook_secret
                )
        if webhook_port is not None and (github_hooks is not None or asana is not None):
            from rezerv_agents.api.app import ASANA_WEBHOOK_PATH, GITHUB_WEBHOOK_PATH, create_api_app
            from rezerv_agents.gateway.server import LocalServer

            api_url = await stack.enter_async_context(
                LocalServer(
                    create_api_app(github=github_hooks, asana=asana),
                    host=settings.github.webhook_host,
                    port=webhook_port,
                )
            )
            if github_hooks is not None:
                _notify(f"GitHub webhooks at {api_url}{GITHUB_WEBHOOK_PATH}")
            if asana is not None:
                _notify(f"Asana webhooks at {api_url}{ASANA_WEBHOOK_PATH}")
        gateway = None
        if agents.api_key is not None:
            from rezerv_agents.gateway.app import create_gateway_app
            from rezerv_agents.gateway.server import GatewayServer
            from rezerv_agents.gateway.store import GatewayStore

            gateway_store = GatewayStore(store.engine)
            timeout = httpx.Timeout(settings.gateway.upstream_timeout_seconds, connect=30)
            client = await stack.enter_async_context(httpx.AsyncClient(timeout=timeout))
            gateway_app = create_gateway_app(
                store=gateway_store,
                runs=store,
                settings=settings.gateway,
                api_key=agents.api_key,
                client=client,
            )
            base_url = await stack.enter_async_context(
                GatewayServer(gateway_app, host=settings.gateway.host, port=port)
            )
            gateway = GatewayAccess(base_url=base_url, store=gateway_store)
        yield Services(
            settings=settings,
            runtime=agents.runtime,
            checks_factory=app_ctx.checks_factory,
            notify=_notify,
            gateway=gateway,
            github=github,
            knowledge=app_ctx.knowledge_factory(settings, store.engine),
        )


async def _finish(store: RunStore, settings: Settings, run: Run) -> str:
    """Summary for the terminal; when the run has stopped, also save run.json and plan.md."""
    results = await store.stage_results(run.id)
    if run.state == RunState.PR_OPEN and run.pr_number is not None:
        url = f"{settings.github.git_url.rstrip('/')}/{run.repo}/pull/{run.pr_number}"
        return render_summary(run, results) + (
            f"\nPull request: {url}\n`rezerv-agents serve` handles `/agent fix`, `/remember` and the merge."
        )
    if run.state not in TERMINAL:
        return render_summary(run, results)
    plans = await store.plans(run.id)
    record = run_record(run, results, plans, await store.events(run.id), settings.models.model_dump())
    out_dir = settings.runs_dir / run.id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if plans:
        markdown = render_plan_markdown(plans[-1].plan, title=run.task.title)
        (out_dir / "plan.md").write_text(markdown, encoding="utf-8")
    return render_summary(run, results, out_dir / "run.json")


def _interrupted(run_id: str | None) -> typer.Exit:
    where = f" {run_id}" if run_id else ""
    typer.echo(
        f"\ninterrupted. A stage that was running is recorded as interrupted (NEEDS_HUMAN); a run waiting"
        f" for approval keeps waiting: continue it with `rezerv-agents resume{where}`.",
        err=True,
    )
    return typer.Exit(code=130)


def _min_number(settings: Settings) -> int:
    """Keep database run numbers above run folders left by the M2/M3 CLI."""
    return int(next_run_id(settings.workspaces_dir, settings.runs_dir)[2:]) - 1


async def _submit(store: RunStore, settings: Settings, repo: str, task: Task) -> Run:
    return await store.create_run(task=task, repo=repo, created_by=_actor(), min_number=_min_number(settings))


@app.command()
def submit(
    ctx: typer.Context,
    repo: RepoOption,
    task_file: TaskFileOption,
    task_type: TaskTypeOption = "feature",
    title: TitleOption = None,
) -> None:
    """Queue a task. `serve` picks it up; approve the plan with `approve`/`revise`/`stop`."""
    settings: Settings = ctx.obj.settings
    try:
        target = _target_repo(settings, repo)
        task = _load_task(task_file, task_type, title)
        run = asyncio.run(_with_store(settings, lambda store: _submit(store, settings, target, task)))
    except (RepoConfigError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    typer.echo(f"{run.id} queued: {task.title}")


@asynccontextmanager
async def _asana_client(app_ctx: AppContext, token: str) -> AsyncIterator[AsanaClient]:
    """An Asana API client. Attachment downloads use a second HTTP client that never carries the token."""
    import httpx

    from rezerv_agents.integrations.asana import AsanaClient

    settings = app_ctx.settings.asana
    transport = app_ctx.asana_transport
    async with (
        httpx.AsyncClient(timeout=settings.timeout_seconds, transport=transport) as api,
        httpx.AsyncClient(timeout=settings.timeout_seconds, transport=transport) as downloads,
    ):
        yield AsanaClient(settings=settings, token=token, client=api, downloads=downloads)


def _asana_token(app_ctx: AppContext) -> str:
    try:
        return app_ctx.asana_token(app_ctx.settings)
    except AsanaNotConfiguredError as exc:
        raise MissingCredentialsError(str(exc)) from exc


AsanaPollOption = Annotated[
    bool,
    typer.Option(
        "--asana-poll",
        help="Read Asana events by polling the Events API instead of receiving webhooks "
        "(for when Asana cannot reach this service).",
    ),
]


def _rule_proposals(store: RunStore, services: Services) -> RuleProposals:
    """Drafts rule proposals and opens rules PRs for approved ones (section 9.4)."""
    from rezerv_agents.db.rule_store import RuleStore
    from rezerv_agents.integrations.github import GitHubClient
    from rezerv_agents.integrations.rules_repo import RulesRepos

    github = services.github if isinstance(services.github, GitHubClient) else None
    return RuleProposals(
        rules=RuleStore(store.engine),
        runs=store,
        repos=RulesRepos(services.settings, github),
        settings=services.settings,
        runtime=services.runtime,
        gateway=services.gateway,
    )


@app.command()
def serve(ctx: typer.Context, asana_poll: AsanaPollOption = False) -> None:
    """Run queued jobs until stopped. Ctrl-C once: finish the current stage. Twice: interrupt it.

    With GitHub configured, also serves its webhook endpoint (`/agent fix`, `/remember`, merged/closed PRs).
    Also drafts rule proposals (`/remember`, "save as rule", `/agent fix`) and opens a rules PR for each one
    approved in the Console.
    With Asana configured, also serves the Asana webhook endpoint (or polls, with --asana-poll), starts runs
    from tasks, handles comment commands, and keeps each task's status and comments up to date.
    """
    import signal

    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        agents = _agents(app_ctx, github_needed=settings.github.enabled)
        asana_token = _asana_token(app_ctx) if settings.asana.enabled else None
    except MissingCredentialsError as exc:
        raise _fail(exc) from exc
    if asana_poll and asana_token is None:
        raise _fail(
            MissingCredentialsError("--asana-poll needs Asana configured (asana.project_gid, fields)")
        )

    async def main(store: RunStore) -> None:
        stop = asyncio.Event()
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()

        def on_signal() -> None:
            if stop.is_set() and task is not None:
                task.cancel()
                return
            stop.set()
            _notify("stopping after the current stage (Ctrl-C again to interrupt it)")

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, on_signal)
        async with contextlib.AsyncExitStack() as stack:
            sync = None
            hooks = None
            if asana_token is not None:
                from rezerv_agents.db.asana_store import AsanaStore
                from rezerv_agents.integrations.asana_sync import AsanaSync

                client = await stack.enter_async_context(_asana_client(app_ctx, asana_token))
                asana_store = AsanaStore(store.engine)
                sync = AsanaSync(
                    runs=store,
                    store=asana_store,
                    client=client,
                    settings=settings,
                    min_number=_min_number(settings),
                    poll=asana_poll,
                )
                hooks = None if asana_poll else AsanaWebhooks(store=asana_store)
            webhook_port = settings.github.webhook_port if agents.github or hooks else None
            services = await stack.enter_async_context(
                _agent_services(
                    app_ctx, agents, store, port=settings.gateway.port, webhook_port=webhook_port, asana=hooks
                )
            )
            runner = JobRunner(store, services)
            rules = _rule_proposals(store, services)
            where = f", gateway at {services.gateway.base_url}" if services.gateway else ""
            asana_mode = "" if sync is None else (", polling Asana" if asana_poll else ", Asana webhooks on")
            _notify(
                f"serving jobs from {_db_location(settings.database_url)} "
                f"as {runner.worker_id}{where}{asana_mode}"
            )
            try:
                await asyncio.gather(
                    runner.serve(stop), rules.serve(stop), *([sync.serve(stop)] if sync else [])
                )
            except asyncio.CancelledError:
                _notify("interrupted")

    try:
        asyncio.run(_with_store(app_ctx.settings, main))
    except DatabaseUnavailableError as exc:
        raise _fail(exc) from exc


@app.command()
def run(
    ctx: typer.Context,
    repo: RepoOption,
    task_file: TaskFileOption,
    task_type: TaskTypeOption = "feature",
    title: TitleOption = None,
) -> None:
    """Submit a task and run it here: plan, approval in the terminal, tests, code, review.

    A local --repo path ends with a local branch. A GitHub repo (owner/name in github.repos) ends with the
    branch pushed and a draft PR open; `serve` then handles `/agent fix` and the merge.

    Exit code: 0 done, cancelled or PR open; 1 failed; 3 needs a human (manual-only, checks or review not
    passing).
    """
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    run_id: str | None = None
    try:
        target = _target_repo(settings, repo)
        task = _load_task(task_file, task_type, title)
        agents = _agents(app_ctx, github_needed=settings.github.is_github_repo(target))

        async def main(store: RunStore) -> tuple[Run, str]:
            nonlocal run_id
            created = await _submit(store, settings, target, task)
            run_id = created.id
            _notify(f"[{created.id}] submitted: {task.title}")
            async with _agent_services(app_ctx, agents, store, port=0) as services:
                final = await JobRunner(store, services).drive(created.id, _terminal_approver, actor=_actor())
            return final, await _finish(store, settings, final)

        final, summary = asyncio.run(_with_store(settings, main))
    except (RepoConfigError, MissingCredentialsError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    except KeyboardInterrupt:
        raise _interrupted(run_id) from None
    typer.echo(summary)
    raise typer.Exit(code=exit_code(final.state))


@app.command("eval")
def eval_command(
    ctx: typer.Context,
    repo: RepoPathOption,
    rules: Annotated[
        str | None,
        typer.Option(
            "--rules",
            help="Rule set to use: a git ref (its .agents/rules) or a folder of <area>.md files. "
            "Default: .agents/rules on the base branch.",
        ),
    ] = None,
    compare: Annotated[
        str | None,
        typer.Option("--compare", help="A second rule set (git ref or folder): every task runs with both."),
    ] = None,
    proposal: Annotated[
        int | None,
        typer.Option(
            "--proposal",
            help="Compare the rules with and without this rule proposal's draft, and save the result on it.",
        ),
    ] = None,
    task_ids: Annotated[
        list[str] | None, typer.Option("--task", help="Only this task id (repeatable). Default: all tasks.")
    ] = None,
    repeat: Annotated[int, typer.Option("--repeat", help="Runs per task and rule set.", min=1, max=10)] = 1,
    max_cost_usd: Annotated[
        float, typer.Option("--max-cost-usd", help="No new task starts once the eval has spent this much.")
    ] = 25.0,
    ref: Annotated[
        str | None,
        typer.Option("--ref", help="Where to read .agents/ and tasks.yaml (default: base branch)."),
    ] = None,
    keep: Annotated[bool, typer.Option("--keep", help="Keep each task's copy and workspace.")] = False,
) -> None:
    """Run the past solved tasks in .agents/evals/tasks.yaml and report pass rate, review rounds and cost.

    Each task runs through the whole pipeline (real agents, billed through the gateway) on a copy of the repo
    at the task's base commit, with today's .agents/ setup. Plans are approved automatically and nothing is
    pushed. A task passes when the Reviewer approves and the build and tests pass with the fix commit's
    tests added. Exit code: 0 when the eval finished, 1 on errors, 2 when it stopped early.
    """
    from rezerv_agents.db.rule_store import ProposalNotFoundError, RuleStore
    from rezerv_agents.evals.report import proposal_result, render_report
    from rezerv_agents.evals.runner import EvalError, EvalRunner, new_eval_id, plan_eval
    from rezerv_agents.evals.sandbox import SourceRepo

    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    if settings.github.is_github_repo(str(repo)):
        raise _fail(EvalError("eval needs a local clone: pass --repo <path>"))
    eval_id = new_eval_id()
    out_dir = settings.evals_dir.resolve() / eval_id

    async def main(store: RunStore) -> EvalReport:
        source = SourceRepo(repo, settings.git)
        rule_store = RuleStore(store.engine)
        draft = await rule_store.get(proposal) if proposal is not None else None
        plan = await plan_eval(
            repo=repo,
            source=source,
            eval_id=eval_id,
            out_dir=out_dir,
            ref=ref,
            rules=rules,
            compare=compare,
            proposal=draft,
            only=task_ids,
            repeat=repeat,
            max_cost_usd=max_cost_usd,
            keep=keep,
        )
        agents = _agents(app_ctx)
        _notify(
            f"[{eval_id}] {len(plan.tasks)} task(s) x {len(plan.rule_sets)} rule set(s) x {repeat}; "
            f"cap ${max_cost_usd:.2f}; output in {out_dir}"
        )
        async with _agent_services(app_ctx, agents, store, port=0) as services:
            runner = EvalRunner(
                store=store,
                services=services,
                plan=plan,
                source=source,
                min_number=_min_number(settings),
                notify=_notify,
            )
            report = await runner.run()
        if draft is not None:
            await rule_store.set_eval_result(draft.id, proposal_result(report, str(out_dir / "report.json")))
        return report

    try:
        report = asyncio.run(_with_store(settings, main))
    except (EvalError, MissingCredentialsError, DatabaseUnavailableError, ProposalNotFoundError) as exc:
        raise _fail(exc) from exc
    except KeyboardInterrupt:
        raise _interrupted(None) from None
    typer.echo(render_report(report))
    typer.echo(f"\nFull report: {out_dir / 'report.json'}")
    raise typer.Exit(code=2 if report.stopped else 0)


RunIdArgument = Annotated[str, typer.Argument(help="Run ID, e.g. R-0005.")]


@app.command()
def resume(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Continue a run here: answer its plan approval in the terminal and run its queued stages."""
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        agents = _agents(app_ctx)

        async def main(store: RunStore) -> tuple[Run, str]:
            run = await store.get_run(run_id)
            if run.state in TERMINAL:
                return run, await _finish(store, settings, run)
            _require_github(settings, agents, run)
            _notify(f"[{run.id}] resuming in {run.state.value}")
            async with _agent_services(app_ctx, agents, store, port=0) as services:
                final = await JobRunner(store, services).drive(run.id, _terminal_approver, actor=_actor())
            return final, await _finish(store, settings, final)

        final, summary = asyncio.run(_with_store(settings, main))
    except (MissingCredentialsError, DatabaseUnavailableError, RunNotFoundError) as exc:
        raise _fail(exc) from exc
    except KeyboardInterrupt:
        raise _interrupted(run_id) from None
    typer.echo(summary)
    raise typer.Exit(code=exit_code(final.state))


@app.command("runs")
def list_runs(
    ctx: typer.Context, limit: Annotated[int, typer.Option("--limit", help="How many runs.")] = 20
) -> None:
    """List recent runs, newest first."""
    settings: Settings = ctx.obj.settings

    async def main(store: RunStore) -> list[tuple[Run, float]]:
        return [(run, await store.spent_usd(run.id)) for run in await store.list_runs(limit)]

    try:
        rows = asyncio.run(_with_store(settings, main))
    except DatabaseUnavailableError as exc:
        raise _fail(exc) from exc
    if not rows:
        typer.echo("no runs yet")
    for run, spent in rows:
        typer.echo(
            f"{run.id}  {run.state.value:<17} ${spent:>7.4f}  "
            f"{run.created_at:%Y-%m-%d %H:%M}  {run.task.title}"
        )


@app.command()
def show(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Show a run: state, history, stage results, cost, and the plan waiting for approval."""
    settings: Settings = ctx.obj.settings

    async def main(store: RunStore) -> str:
        run = await store.get_run(run_id)
        results = await store.stage_results(run_id)
        parts = [
            render_summary(run, results).lstrip("\n"),
            render_history(await store.events(run_id), results),
        ]
        from rezerv_agents.gateway.store import GatewayStore

        calls = await GatewayStore(store.engine).calls(run_id)
        if calls:
            parts.append(render_llm_calls(calls))
        if run.state == RunState.AWAITING_APPROVAL:
            latest = (await store.plans(run_id))[-1]
            parts.append(render_plan_markdown(latest.plan, title=run.task.title))
            parts.append(_decide_hint(run_id, latest.version))
        return "\n\n".join(parts)

    try:
        typer.echo(asyncio.run(_with_store(settings, main)))
    except (DatabaseUnavailableError, RunNotFoundError) as exc:
        raise _fail(exc) from exc


def _decide(
    ctx: typer.Context, run_id: str, decision: Decision, plan_version: int | None, feedback: str = ""
) -> None:
    settings: Settings = ctx.obj.settings

    async def main(store: RunStore) -> Run:
        return await store.decide(
            run_id, decision, actor=_actor(), plan_version=plan_version, feedback=feedback
        )

    try:
        run = asyncio.run(_with_store(settings, main))
    except (DatabaseUnavailableError, StoreError, InvalidTransitionError) as exc:
        raise _fail(exc) from exc
    typer.echo(f"{run.id}: {run.state.value} ({run.reason})")


PlanVersionOption = Annotated[
    int | None,
    typer.Option(
        "--plan-version",
        min=1,
        help="The plan version you read (`show` prints it). Refused if a newer plan exists. "
        "Needed to approve once the plan has been revised.",
    ),
]


@app.command()
def approve(ctx: typer.Context, run_id: RunIdArgument, plan_version: PlanVersionOption = None) -> None:
    """Approve the plan of a run waiting for approval; `serve` (or `resume`) continues it."""
    _decide(ctx, run_id, "approve", plan_version)


@app.command()
def revise(
    ctx: typer.Context,
    run_id: RunIdArgument,
    feedback: Annotated[str, typer.Option("--feedback", help="What the Planner should change.")],
    plan_version: PlanVersionOption = None,
) -> None:
    """Send the plan back to the Planner with feedback."""
    _decide(ctx, run_id, "revise", plan_version, feedback)


@app.command()
def stop(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Stop a run waiting for plan approval (CANCELLED)."""
    _decide(ctx, run_id, "stop", None)


@app.command("kill-switch")
def kill_switch(
    ctx: typer.Context,
    action: Annotated[Literal["on", "off", "status"], typer.Argument(help="on, off or status.")] = "status",
) -> None:
    """Stop every model call now (on), allow them again (off), or show the state.

    While on, the gateway refuses all calls and no stage starts: runs that are working move to NEEDS_HUMAN.
    Runs waiting for approval keep waiting.
    """
    settings: Settings = ctx.obj.settings

    async def main(store: RunStore) -> KillSwitch:
        if action == "status":
            return await store.kill_switch()
        return await store.set_kill_switch(action == "on", actor=_actor())

    try:
        state = asyncio.run(_with_store(settings, main))
    except DatabaseUnavailableError as exc:
        raise _fail(exc) from exc
    label = "ON: all model calls are refused" if state.on else "off"
    who = (
        f" (set by {state.changed_by} at {state.changed_at:%Y-%m-%d %H:%M:%S %Z})" if state.changed_at else ""
    )
    typer.echo(f"kill switch {label}{who}")


# ---------------------------------------------------------------------------------------------- Console


@app.command("console")
def console_command(
    ctx: typer.Context,
    port: Annotated[int | None, typer.Option("--port", help="Port (default: console.port, 8790).")] = None,
) -> None:
    """Serve the Agent Console (approvals, runs, kill switch) on this machine until Ctrl-C.

    Needs only the database: no Claude, GitHub or Asana credentials. There is no login until company SSO is
    configured, so it listens on a loopback address only, and acts as the OS user who started it.
    """
    import signal

    settings: Settings = ctx.obj.settings
    host = settings.console.host
    if not is_loopback_host(host):
        raise _fail(
            ValueError(
                f"console.host is {host!r}: until company SSO is configured the Console only listens on "
                "127.0.0.1 / localhost"
            )
        )
    actor = f"console:{_actor()}"

    async def main(store: RunStore) -> None:
        from rezerv_agents.api.console import create_console_app
        from rezerv_agents.gateway.server import LocalServer
        from rezerv_agents.gateway.store import GatewayStore

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        static_dir = settings.console.static_dir
        console_app = create_console_app(
            store=store,
            gateway=GatewayStore(store.engine),
            settings=settings,
            actor=actor,
            static_dir=static_dir,
        )
        listen = settings.console.port if port is None else port
        async with LocalServer(console_app, host=host, port=listen) as url:
            _notify(f"Agent Console at {url}/ (acting as {actor}; Ctrl-C to stop)")
            if not (static_dir / "index.html").is_file():
                _notify(f"the UI is not built ({static_dir}): cd console && npm ci && npm run build")
            await stop.wait()

    try:
        asyncio.run(_with_store(settings, main))
    except DatabaseUnavailableError as exc:
        raise _fail(exc) from exc


# ---------------------------------------------------------------------------------------------- Asana

asana_app = typer.Typer(help="Asana integration: check the setup, manage the webhook.", no_args_is_help=True)
webhook_app = typer.Typer(help="The project webhook that tells this service about task changes.")
asana_app.add_typer(webhook_app, name="webhook")
app.add_typer(asana_app, name="asana")


def _asana_call[T](ctx: typer.Context, body: Callable[[AsanaClient], Awaitable[T]]) -> T:
    app_ctx: AppContext = ctx.obj
    try:
        token = _asana_token(app_ctx)

        async def main() -> T:
            async with _asana_client(app_ctx, token) as client:
                return await body(client)

        return asyncio.run(main())
    except (MissingCredentialsError, AsanaError) as exc:
        raise _fail(exc) from exc


@asana_app.command("check")
def asana_check(ctx: typer.Context) -> None:
    """Check the Asana setup: token, project, custom fields and their options, repo mapping, allowlist."""
    from rezerv_agents.integrations.asana_setup import check_setup

    settings: Settings = ctx.obj.settings
    report = _asana_call(ctx, lambda client: check_setup(client, settings))
    for line in report.lines:
        typer.echo(line)
    if report.problems:
        typer.echo(f"\n{report.problems} problem(s) found", err=True)
        raise typer.Exit(code=1)
    typer.echo("\nAsana setup looks good")


TargetOption = Annotated[
    str,
    typer.Option(
        "--target",
        help="Public HTTPS URL that reaches this service's /webhooks/asana (`serve` must be running).",
    ),
]


@webhook_app.command("create")
def asana_webhook_create(ctx: typer.Context, target: TargetOption) -> None:
    """Create the pilot project's webhook. `serve` must be running and reachable at --target."""
    from rezerv_agents.integrations.asana_setup import create_webhook

    settings: Settings = ctx.obj.settings

    async def body(client: AsanaClient) -> str:
        async def run(store: RunStore) -> str:
            from rezerv_agents.db.asana_store import AsanaStore

            return await create_webhook(client, AsanaStore(store.engine), settings, target)

        return await _with_store(settings, run)

    try:
        gid = _asana_call(ctx, body)
    except (ValueError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    typer.echo(f"webhook {gid} created for project {settings.asana.project_gid} -> {target}")


@webhook_app.command("list")
def asana_webhook_list(ctx: typer.Context) -> None:
    """List the bot's webhooks in the workspace (asana.workspace_gid)."""
    settings: Settings = ctx.obj.settings
    workspace = settings.asana.workspace_gid
    if not workspace:
        raise _fail(ValueError("set asana.workspace_gid to list webhooks"))
    hooks = _asana_call(ctx, lambda client: client.list_webhooks(workspace=workspace))
    if not hooks:
        typer.echo("no webhooks")
    for hook in hooks:
        resource = (hook.get("resource") or {}).get("gid", "?")
        state = "active" if hook.get("active") else "inactive"
        failure = (
            f" (last failure: {hook['last_failure_content']})" if hook.get("last_failure_content") else ""
        )
        typer.echo(f"{hook.get('gid')}  {state}  resource {resource} -> {hook.get('target')}{failure}")


@webhook_app.command("delete")
def asana_webhook_delete(
    ctx: typer.Context, webhook_gid: Annotated[str, typer.Argument(help="The webhook's GID.")]
) -> None:
    """Delete a webhook and forget its secret."""
    settings: Settings = ctx.obj.settings

    async def body(client: AsanaClient) -> None:
        await client.delete_webhook(webhook_gid)

        async def forget(store: RunStore) -> None:
            from rezerv_agents.db.asana_store import AsanaStore

            await AsanaStore(store.engine).forget_webhook_secret()

        await _with_store(settings, forget)

    try:
        _asana_call(ctx, body)
    except DatabaseUnavailableError as exc:
        raise _fail(exc) from exc
    typer.echo(f"webhook {webhook_gid} deleted")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
