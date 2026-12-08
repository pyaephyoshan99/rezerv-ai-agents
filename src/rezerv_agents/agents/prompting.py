"""Prompt assembly shared by all agents (BUILD_SPEC.md sections 12.1 and 14.5).

System prompt = role prompt + repo ``AGENTS.md`` + loaded rules + repo map, in that order. It contains no task
text, so it is a stable, cacheable prefix and untrusted text can never reach it.

The variable part (task, context, feedback) goes in the user message. Untrusted text (task descriptions,
comments, attachments) is wrapped in delimited blocks; closing delimiters inside the text are neutralised so
it cannot break out of its block.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

from rezerv_agents.domain.plan import Plan
from rezerv_agents.domain.repo_config import AGENTS_DIR, RepoConfig
from rezerv_agents.policy import ALWAYS_BLOCKED, matches_deny
from rezerv_agents.rules import Rule, areas_for_paths, load_rules, render_rules
from rezerv_agents.runtime.tools import SKIP_DIRS

AGENTS_MD = "AGENTS.md"
MAX_REPO_MAP_ENTRIES = 400


class PromptNotFoundError(FileNotFoundError):
    pass


def load_role_prompt(prompts_dir: Path, role: str) -> str:
    path = prompts_dir / f"{role}.md"
    if not path.is_file():
        raise PromptNotFoundError(f"role prompt not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def load_agents_md(repo_root: Path) -> str:
    path = repo_root / AGENTS_DIR / AGENTS_MD
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def repo_map(repo_root: Path, config: RepoConfig, max_entries: int = MAX_REPO_MAP_ENTRIES) -> str:
    """Sorted list of repository files agents may read (blocked paths and build output excluded)."""
    blocked = ALWAYS_BLOCKED + tuple(config.paths.blocked)
    root = repo_root.resolve()
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIRS and matches_deny((here / d).relative_to(root).as_posix(), blocked) is None
        ]
        for name in filenames:
            rel = (here / name).relative_to(root).as_posix()
            if matches_deny(rel, blocked) is None:
                entries.append(rel)
    entries.sort()
    if len(entries) > max_entries:
        return "\n".join(entries[:max_entries]) + f"\n... [{len(entries) - max_entries} more files]"
    return "\n".join(entries)


REPO_FILES_TITLE = "Repository files"
REPO_OVERVIEW_TITLE = "Repository overview (code folders; use list_files for the rest)"


def build_system_prompt(
    *,
    role_prompt: str,
    agents_md: str,
    rules: Iterable[Rule],
    repo_map_text: str,
    repo_map_title: str = REPO_FILES_TITLE,
) -> str:
    """Section 12.1 order. With the knowledge layer (M9) the repo map is the folder overview instead."""
    rules_text = render_rules(rules)
    sections = [
        role_prompt,
        "# About this repository (AGENTS.md)\n\n" + (agents_md or "(no AGENTS.md provided)"),
        "# Team rules you must follow\n\n" + (rules_text or "(no rules loaded)"),
        f"# {repo_map_title}\n\n" + (repo_map_text or "(empty)"),
    ]
    return "\n\n---\n\n".join(sections)


def delimit(tag: str, text: str) -> str:
    """Wrap untrusted ``text`` in ``<tag>`` … ``</tag>``; neutralise any closing tag inside it."""
    if not re.fullmatch(r"[a-z_]+", tag):
        raise ValueError(f"invalid tag: {tag}")
    safe = re.sub(rf"</\s*{tag}\s*>", f"&lt;/{tag}&gt;", text, flags=re.IGNORECASE)
    return f"<{tag}>\n{safe}\n</{tag}>"


_PATH_TOKEN = re.compile(r"[\w.\-]+(?:/[\w.\-]+)+")


def areas_for_task_text(text: str, config: RepoConfig) -> list[str]:
    """Best-effort areas for a task before the Context agent exists (M9).

    An area is relevant if a path mentioned in the text matches its globs, or if the text mentions the area's
    name (``reservations`` also matches "reservation").
    """
    paths = _PATH_TOKEN.findall(text)
    by_path = set(areas_for_paths(paths, config))
    lowered = text.lower()
    by_name = {
        area
        for area in config.areas
        if re.search(rf"\b{re.escape(area.rstrip('s').replace('-', ' '))}", lowered.replace("-", " "))
    }
    return [area for area in config.areas if area in by_path or area in by_name]


def areas_for_plan(plan: Plan, task_text: str, config: RepoConfig) -> list[str]:
    """Areas touched by the approved plan's files and steps, plus areas the task text names."""
    paths = [f.path for f in plan.files] + [p for step in plan.steps for p in step.files]
    found = set(areas_for_paths(paths, config)) | set(areas_for_task_text(task_text, config))
    return [area for area in config.areas if area in found]


def system_prompt_for(
    *, role: str, workspace: Path, repo_config: RepoConfig, prompts_dir: Path, areas: Iterable[str]
) -> tuple[str, list[Rule]]:
    """The stable, cacheable system prompt for ``role`` (section 12.1 order) and the rules it contains."""
    rules = load_rules(workspace, repo_config, areas)
    prompt = build_system_prompt(
        role_prompt=load_role_prompt(prompts_dir, role),
        agents_md=load_agents_md(workspace),
        rules=rules,
        repo_map_text=repo_map(workspace, repo_config),
    )
    return prompt, rules
