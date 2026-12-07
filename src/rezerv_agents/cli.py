"""``rezerv-agents`` command-line interface."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer

from rezerv_agents import __version__
from rezerv_agents.agents.planner import render_plan_markdown, run_planner
from rezerv_agents.checks import CheckRunner, RepoCheckRunner
from rezerv_agents.config import ConfigFileError, Settings, load_settings
from rezerv_agents.db.engine import make_engine
from rezerv_agents.db.store import RunNotFoundError, RunStore, StoreError
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, RepoConfigError, config_path, load_repo_config
from rezerv_agents.domain.run import Decision, Run
from rezerv_agents.domain.task import Task, TaskType, task_from_markdown
from rezerv_agents.jobs import Approval, JobRunner
from rezerv_agents.logs import configure_logging
from rezerv_agents.pipeline import Services
from rezerv_agents.reporting import exit_code, render_history, render_summary, run_record, usage_line
from rezerv_agents.runtime.base import AgentRuntime, AgentRuntimeError
from rezerv_agents.statemachine import TERMINAL, InvalidTransitionError, RunState
from rezerv_agents.workspace import Workspace, WorkspaceError, next_run_id

app = typer.Typer(
    name="rezerv-agents",
    help="Rezerv agentic development system: Asana task -> plan -> tests -> code -> review -> PR.",
    no_args_is_help=True,
    add_completion=False,
)


class MissingCredentialsError(Exception):
    pass


def default_runtime_factory(settings: Settings) -> AgentRuntime:
    """Real model runtime. Before the M4 gateway, the key comes from ANTHROPIC_API_KEY (BUILD_SPEC.md §4)."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise MissingCredentialsError(
            "ANTHROPIC_API_KEY is not set. Export the company API key in this shell to run agents."
        )
    from rezerv_agents.runtime.claude_sdk import ClaudeSdkRuntime  # imported lazily: heavy SDK

    return ClaudeSdkRuntime(
        command_settings=settings.commands,
        transcripts_dir=settings.transcripts_dir,
        env={"ANTHROPIC_API_KEY": key},
    )


def default_checks_factory(workspace: Path, repo_config: RepoConfig, settings: Settings) -> CheckRunner:
    return RepoCheckRunner(workspace=workspace, repo_config=repo_config, command_settings=settings.commands)


@dataclass
class AppContext:
    settings: Settings
    runtime_factory: Callable[[Settings], AgentRuntime] = default_runtime_factory
    checks_factory: Callable[[Path, RepoConfig, Settings], CheckRunner] = default_checks_factory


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


RepoOption = Annotated[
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


@app.command("validate-config")
def validate_config(repo: RepoOption) -> None:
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
    """Run the Planner on a task and print the plan as Markdown (JSON is saved under var/runs/)."""
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        repo_config = load_repo_config(repo)
        task = _load_task(task_file, task_type, title)
        runtime = app_ctx.runtime_factory(settings)
        run_id = next_run_id(settings.workspaces_dir, settings.runs_dir)
        workspace = asyncio.run(
            Workspace.create(
                source=str(repo),
                run_id=run_id,
                title=task.title,
                base_branch=repo_config.base_branch,
                workspaces_dir=settings.workspaces_dir,
                git=settings.git,
            )
        )
        result = asyncio.run(
            run_planner(
                runtime=runtime,
                settings=settings,
                workspace=workspace.path,
                repo_config=repo_config,
                task=task,
            )
        )
    except (RepoConfigError, WorkspaceError, MissingCredentialsError, AgentRuntimeError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    markdown = render_plan_markdown(result.output, title=task.title)
    out_dir = settings.runs_dir / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id,
        "task": task.model_dump(),
        "workspace": str(workspace.path),
        "branch": workspace.branch,
        "base_sha": workspace.base_sha,
        "model": settings.models.planner,
        "plan": result.output.model_dump(),
        "usage": result.usage.model_dump(),
        "cost_usd": result.cost_usd,
        "turns": result.turns,
        "attempts": result.attempts,
        "transcripts": [str(p) for p in result.transcript_paths],
    }
    (out_dir / "plan.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    (out_dir / "plan.md").write_text(markdown, encoding="utf-8")

    typer.echo(markdown)
    typer.echo(
        f"[{run_id}] plan saved to {out_dir / 'plan.json'} | cost ${result.cost_usd:.4f} | "
        f"{result.turns} turns | {result.attempts} attempt(s) | {usage_line(result.usage)}",
        err=True,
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


def _services(app_ctx: AppContext, runtime: AgentRuntime) -> Services:
    return Services(
        settings=app_ctx.settings, runtime=runtime, checks_factory=app_ctx.checks_factory, notify=_notify
    )


async def _finish(store: RunStore, settings: Settings, run: Run) -> str:
    """Summary for the terminal; when the run has stopped, also save run.json and plan.md."""
    results = await store.stage_results(run.id)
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


async def _submit(store: RunStore, settings: Settings, repo: Path, task: Task) -> Run:
    return await store.create_run(
        task=task, repo=str(repo), created_by=_actor(), min_number=_min_number(settings)
    )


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
        load_repo_config(repo)
        task = _load_task(task_file, task_type, title)
        run = asyncio.run(_with_store(settings, lambda store: _submit(store, settings, repo, task)))
    except (RepoConfigError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    typer.echo(f"{run.id} queued: {task.title}")


@app.command()
def serve(ctx: typer.Context) -> None:
    """Run queued jobs until stopped. Ctrl-C once: finish the current stage. Twice: interrupt it."""
    import signal

    app_ctx: AppContext = ctx.obj
    try:
        runtime = app_ctx.runtime_factory(app_ctx.settings)
    except MissingCredentialsError as exc:
        raise _fail(exc) from exc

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
        runner = JobRunner(store, _services(app_ctx, runtime))
        _notify(f"serving jobs from {_db_location(app_ctx.settings.database_url)} as {runner.worker_id}")
        try:
            await runner.serve(stop)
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
    """Submit a task and run it here: plan, approval in the terminal, tests, code, review. Local branch only.

    Exit code: 0 done or cancelled, 1 failed, 3 needs a human (manual-only, checks or review not passing).
    """
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    run_id: str | None = None
    try:
        load_repo_config(repo)
        task = _load_task(task_file, task_type, title)
        runtime = app_ctx.runtime_factory(settings)

        async def main(store: RunStore) -> tuple[Run, str]:
            nonlocal run_id
            created = await _submit(store, settings, repo, task)
            run_id = created.id
            _notify(f"[{created.id}] submitted: {task.title}")
            runner = JobRunner(store, _services(app_ctx, runtime))
            final = await runner.drive(created.id, _terminal_approver, actor=_actor())
            return final, await _finish(store, settings, final)

        final, summary = asyncio.run(_with_store(settings, main))
    except (RepoConfigError, MissingCredentialsError, DatabaseUnavailableError) as exc:
        raise _fail(exc) from exc
    except KeyboardInterrupt:
        raise _interrupted(run_id) from None
    typer.echo(summary)
    raise typer.Exit(code=exit_code(final.state))


RunIdArgument = Annotated[str, typer.Argument(help="Run ID, e.g. R-0005.")]


@app.command()
def resume(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Continue a run here: answer its plan approval in the terminal and run its queued stages."""
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        runtime = app_ctx.runtime_factory(settings)

        async def main(store: RunStore) -> tuple[Run, str]:
            run = await store.get_run(run_id)
            if run.state in TERMINAL:
                return run, await _finish(store, settings, run)
            _notify(f"[{run.id}] resuming in {run.state.value}")
            runner = JobRunner(store, _services(app_ctx, runtime))
            final = await runner.drive(run.id, _terminal_approver, actor=_actor())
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
        if run.state == RunState.AWAITING_APPROVAL:
            latest = (await store.plans(run_id))[-1]
            parts.append(render_plan_markdown(latest.plan, title=run.task.title))
            parts.append(
                f"Decide with: rezerv-agents approve {run_id} | "
                f"revise {run_id} --feedback '...' | stop {run_id}"
            )
        return "\n\n".join(parts)

    try:
        typer.echo(asyncio.run(_with_store(settings, main)))
    except (DatabaseUnavailableError, RunNotFoundError) as exc:
        raise _fail(exc) from exc


def _decide(ctx: typer.Context, run_id: str, decision: Decision, feedback: str = "") -> None:
    settings: Settings = ctx.obj.settings

    async def main(store: RunStore) -> Run:
        return await store.decide(run_id, decision, actor=_actor(), feedback=feedback)

    try:
        run = asyncio.run(_with_store(settings, main))
    except (DatabaseUnavailableError, StoreError, InvalidTransitionError) as exc:
        raise _fail(exc) from exc
    typer.echo(f"{run.id}: {run.state.value} ({run.reason})")


@app.command()
def approve(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Approve the plan of a run waiting for approval; `serve` (or `resume`) continues it."""
    _decide(ctx, run_id, "approve")


@app.command()
def revise(
    ctx: typer.Context,
    run_id: RunIdArgument,
    feedback: Annotated[str, typer.Option("--feedback", help="What the Planner should change.")],
) -> None:
    """Send the plan back to the Planner with feedback."""
    _decide(ctx, run_id, "revise", feedback)


@app.command()
def stop(ctx: typer.Context, run_id: RunIdArgument) -> None:
    """Stop a run waiting for plan approval (CANCELLED)."""
    _decide(ctx, run_id, "stop")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
