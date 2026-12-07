"""``rezerv-agents`` command-line interface."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from rezerv_agents import __version__
from rezerv_agents.config import ConfigFileError, Settings, load_settings
from rezerv_agents.domain.repo_config import RepoConfigError, config_path, load_repo_config
from rezerv_agents.logs import configure_logging

app = typer.Typer(
    name="rezerv-agents",
    help="Rezerv agentic development system: Asana task -> plan -> tests -> code -> review -> PR.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Optional YAML settings file (environment variables override it)."),
    ] = None,
) -> None:
    try:
        settings = load_settings(config)
    except ConfigFileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    configure_logging(settings.log_level)
    ctx.obj = settings


@app.command()
def version() -> None:
    """Print the rezerv-agents version."""
    typer.echo(__version__)


@app.command("show-models")
def show_models(ctx: typer.Context) -> None:
    """Print the model ID configured for each agent role."""
    settings: Settings = ctx.obj
    for role, model in settings.models.model_dump().items():
        typer.echo(f"{role}: {model}")


@app.command("validate-config")
def validate_config(
    repo: Annotated[
        Path,
        typer.Option(
            "--repo",
            help="Path to the target repo (must contain .agents/config.yaml).",
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ],
) -> None:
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


def main() -> None:
    app()


if __name__ == "__main__":
    main()
