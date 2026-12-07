"""``rezerv-agents`` command-line interface."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer

from rezerv_agents import __version__
from rezerv_agents.agents.planner import render_plan_markdown, run_planner
from rezerv_agents.checks import CheckRunner, RepoCheckRunner
from rezerv_agents.config import ConfigFileError, Settings, load_settings
from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import RepoConfig, RepoConfigError, config_path, load_repo_config
from rezerv_agents.domain.run import RunReport
from rezerv_agents.domain.task import Task, TaskType, task_from_markdown
from rezerv_agents.logs import configure_logging
from rezerv_agents.pipeline import ApprovalDecision, Pipeline
from rezerv_agents.runtime.base import AgentRuntime, AgentRuntimeError, Usage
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


def _usage_line(usage: Usage) -> str:
    return (
        f"input {usage.input_tokens} (cache write {usage.cache_write_tokens}, "
        f"cache read {usage.cache_read_tokens}) / output {usage.output_tokens} tokens"
    )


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
        f"{result.turns} turns | {result.attempts} attempt(s) | {_usage_line(result.usage)}",
        err=True,
    )


EXIT_CODES = {"done": 0, "cancelled": 0, "failed": 1, "needs_human": 3, "manual_only": 3}


def _discard_typeahead() -> None:
    """Drop keys typed while agents were working, so a stray Enter is never read as the answer."""
    if not sys.stdin.isatty():
        return
    try:
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (ImportError, OSError):  # not a POSIX terminal: nothing to flush
        return


async def _terminal_approver(plan: Plan, markdown: str) -> ApprovalDecision:
    typer.echo(markdown)
    _discard_typeahead()
    answer = typer.prompt("Approve? [y/N/revise]", default="N", show_default=False).strip().lower()
    if answer in ("y", "yes"):
        return ApprovalDecision(action="approve")
    if answer in ("r", "revise"):
        feedback = typer.prompt("What should the planner change?").strip()
        return ApprovalDecision(action="revise", feedback=feedback)
    return ApprovalDecision(action="stop")


@app.command()
def run(
    ctx: typer.Context,
    repo: RepoOption,
    task_file: TaskFileOption,
    task_type: TaskTypeOption = "feature",
    title: TitleOption = None,
) -> None:
    """Plan, ask for approval, then write tests, code and review. Leaves a local agent/* branch (no push).

    Exit code: 0 done or cancelled, 1 failed, 3 needs a human (manual-only, checks or review not passing).
    """
    app_ctx: AppContext = ctx.obj
    settings = app_ctx.settings
    try:
        repo_config = load_repo_config(repo)
        task = _load_task(task_file, task_type, title)
        runtime = app_ctx.runtime_factory(settings)
        run_id = next_run_id(settings.workspaces_dir, settings.runs_dir)

        async def main() -> RunReport:
            workspace = await Workspace.create(
                source=str(repo),
                run_id=run_id,
                title=task.title,
                base_branch=repo_config.base_branch,
                workspaces_dir=settings.workspaces_dir,
                git=settings.git,
            )
            pipeline = Pipeline(
                runtime=runtime,
                settings=settings,
                checks=app_ctx.checks_factory(workspace.path, repo_config, settings),
                approve=_terminal_approver,
                notify=lambda message: typer.echo(message, err=True),
            )
            return await pipeline.run(workspace, repo_config, task)

        report = asyncio.run(main())
    except (RepoConfigError, WorkspaceError, MissingCredentialsError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    out_dir = settings.runs_dir / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    record = report.model_dump(mode="json") | {
        "cost_usd": report.cost_usd,
        "cost_by_stage": report.cost_by_stage(),
        "usage": report.usage.model_dump(),
        "models": settings.models.model_dump(),
    }
    (out_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if report.plan is not None:
        plan_md = render_plan_markdown(report.plan, title=task.title)
        (out_dir / "plan.md").write_text(plan_md, encoding="utf-8")
    typer.echo(_render_summary(report, out_dir))
    raise typer.Exit(code=EXIT_CODES.get(report.outcome, 1))


def _render_summary(report: RunReport, out_dir: Path) -> str:
    by_stage = ", ".join(f"{stage} ${cost:.4f}" for stage, cost in report.cost_by_stage().items())
    lines = [
        "",
        f"Run {report.run_id}: {report.outcome.upper()}: {report.reason}",
        f"Branch: {report.branch} (local only, nothing pushed)",
        f"Workspace: {report.workspace}",
    ]
    if report.commits:
        lines.append("Commits: " + ", ".join(sha[:10] for sha in report.commits))
        lines.append(f"See the change: git -C {report.workspace} diff {report.base_sha[:10]}")
    if report.tests is not None:
        lines.append("Tests added: " + ", ".join(t.name for t in report.tests.tests_added))
    if report.review is not None:
        lines.append(f"Review: {report.review.verdict}: {report.review.summary}")
        for issue in report.review.issues:
            lines.append(f"  - [{issue.severity}] {issue.path}: {issue.description}")
    lines.append(f"Cost: ${report.cost_usd:.4f}" + (f" ({by_stage})" if by_stage else ""))
    lines.append(f"Tokens: {_usage_line(report.usage)}")
    lines.append(f"Saved: {out_dir / 'run.json'}")
    return "\n".join(lines)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
