"""Setting up the Asana integration: ``rezerv-agents asana check`` and ``asana webhook create``.

The webhook covers the pilot project and only the events this service uses (Asana filters them):
custom field changes on tasks, and comments added.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rezerv_agents.api.app import ASANA_WEBHOOK_PATH
from rezerv_agents.config import Settings
from rezerv_agents.db.asana_store import AsanaStore
from rezerv_agents.domain.repo_config import RepoConfigError
from rezerv_agents.integrations.asana import AsanaClient
from rezerv_agents.integrations.asana_events import READY, resolve_repo
from rezerv_agents.statemachine import RunState, asana_status

WEBHOOK_FILTERS: list[dict[str, Any]] = [
    {"resource_type": "task", "action": "changed", "fields": ["custom_fields"]},
    {"resource_type": "story", "action": "added", "resource_subtype": "comment_added"},
]
RISKS = ("low", "medium", "high")
TASK_TYPES = ("bug", "feature", "chore")


@dataclass
class SetupReport:
    lines: list[str] = field(default_factory=list)
    problems: int = 0

    def ok(self, text: str) -> None:
        self.lines.append(f"ok       {text}")

    def note(self, text: str) -> None:
        self.lines.append(f"note     {text}")

    def problem(self, text: str) -> None:
        self.lines.append(f"PROBLEM  {text}")
        self.problems += 1


def status_options() -> list[str]:
    """Every "Agent status" option the system reads or writes (section 5 mapping + the trigger)."""
    names = [READY]
    for state in RunState:
        name = asana_status(state)
        if name not in names:
            names.append(name)
    return names


def _missing(wanted: list[str] | tuple[str, ...], options: dict[str, str]) -> list[str]:
    have = {name.strip().lower() for name in options}
    return [name for name in wanted if name.lower() not in have]


async def check_setup(client: AsanaClient, settings: Settings) -> SetupReport:
    report = SetupReport()
    me = await client.me()
    report.ok(f"token works: bot user {me['name']!r} ({me['gid']})")
    asana = settings.asana
    fields = asana.fields
    if asana.project_gid is None or fields is None:
        report.problem("set asana.project_gid and asana.fields (the four custom field GIDs)")
        return report

    project = await client.get_project(asana.project_gid)
    report.ok(f"project {project.get('name')!r} ({asana.project_gid}) is readable")
    workspace = (project.get("workspace") or {}).get("gid")
    if asana.workspace_gid is None:
        report.note(f"asana.workspace_gid is not set (the project is in workspace {workspace})")
    elif workspace != asana.workspace_gid:
        report.problem(
            f"the project is in workspace {workspace}, not asana.workspace_gid {asana.workspace_gid}"
        )
    on_project = {
        str((s.get("custom_field") or {}).get("gid")) for s in project.get("custom_field_settings") or []
    }
    named = {
        "Agent status": fields.agent_status,
        "Repo": fields.repo,
        "Risk": fields.risk,
        "Run ID": fields.run_id,
    }
    if fields.task_type:
        named["Task type"] = fields.task_type
    for label, gid in named.items():
        if gid in on_project:
            report.ok(f"{label} field ({gid}) is on the project")
        else:
            report.problem(f"{label} field ({gid}) is not on the project")

    missing = _missing(status_options(), await client.enum_options(fields.agent_status))
    if missing:
        report.problem(f"Agent status is missing options: {', '.join(missing)}")
    else:
        report.ok("Agent status has every option")
    missing = _missing(RISKS, await client.enum_options(fields.risk))
    if missing:
        report.problem(f"Risk is missing options: {', '.join(missing)}")
    else:
        report.ok("Risk has low, medium and high")
    run_id = await client.custom_field(fields.run_id)
    if run_id.get("resource_subtype") != "text":
        report.problem(f"Run ID must be a text field (it is {run_id.get('resource_subtype')})")
    else:
        report.ok("Run ID is a text field")
    if fields.task_type:
        missing = _missing(TASK_TYPES, await client.enum_options(fields.task_type))
        if missing:
            report.note(f"Task type has no option for: {', '.join(missing)} (tags decide for those)")

    repo_options = await client.enum_options(fields.repo)
    if not asana.repos:
        report.problem("asana.repos is empty: no Repo option starts a run")
    for option, target in asana.repos.items():
        if option not in repo_options:
            report.problem(f"asana.repos lists {option!r}, but the Repo field has no such option")
            continue
        try:
            resolved = resolve_repo(settings, target)
        except RepoConfigError as exc:
            report.problem(f"Repo {option!r} -> {target}: {exc}")
        else:
            report.ok(f"Repo {option!r} -> {resolved}")
    unmapped = sorted(set(repo_options) - set(asana.repos))
    if unmapped:
        report.note(f"Repo options not set up for agents (tasks get a reply): {', '.join(unmapped)}")

    if asana.allowed_users:
        report.ok(f"{len(asana.allowed_users)} user(s) on the allowlist")
    else:
        report.problem("asana.allowed_users is empty: nobody can start runs or use commands")
    return report


async def create_webhook(client: AsanaClient, store: AsanaStore, settings: Settings, target: str) -> str:
    """Register the project webhook. Asana confirms it with a handshake to ``target`` before answering,
    so ``serve`` must be running and reachable there. Returns the webhook's GID."""
    project = settings.asana.project_gid
    if project is None or settings.asana.fields is None:
        raise ValueError("Asana is not configured: set asana.project_gid and asana.fields")
    if not target.startswith("https://"):
        raise ValueError("--target must be an https:// URL (Asana only calls HTTPS endpoints)")
    if not target.rstrip("/").endswith(ASANA_WEBHOOK_PATH):
        raise ValueError(f"--target must end with {ASANA_WEBHOOK_PATH}")
    if settings.asana.workspace_gid:
        existing = await client.list_webhooks(workspace=settings.asana.workspace_gid, resource=project)
        if existing:
            gids = ", ".join(str(h.get("gid")) for h in existing)
            raise ValueError(
                f"the project already has webhook(s) {gids}; delete them first "
                "(`rezerv-agents asana webhook delete <gid>`): only one secret is kept"
            )
    before = await store.webhook_secret()
    await store.open_handshake(settings.asana.handshake_window_seconds)
    try:
        hook = await client.create_webhook(resource=project, target=target, filters=WEBHOOK_FILTERS)
    finally:
        await store.close_handshake()
    after = await store.webhook_secret()
    if after is None or after == before:
        raise ValueError(
            f"Asana created webhook {hook.get('gid')}, but this service did not receive its handshake; "
            "check that --target reaches the `serve` process using this database"
        )
    return str(hook.get("gid"))
