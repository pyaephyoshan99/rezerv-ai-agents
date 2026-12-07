"""Rule loading (BUILD_SPEC.md section 9.3).

Each rule is a ``##`` section in ``.agents/rules/<area>.md``::

    ## Always compare booking times in the venue's time zone
    - Use VenueClock.ToVenueTime(); never DateTime.Now or DateTime.UtcNow.
    - Why: R-0142, booking crossing midnight failed in production.
    - Applies to: src/Reservations/**, src/Waitlist/**
    - Status: active

``general.md`` is always loaded; ``<area>.md`` only if the task's relevant files match that area's globs.
Only rules with ``Status: active`` are loaded. Pure, synchronous logic.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from rezerv_agents.domain.repo_config import AGENTS_DIR, RepoConfig
from rezerv_agents.policy import matches_any

RULES_DIR = "rules"
GENERAL_AREA = "general"

_HEADING = re.compile(r"^##\s+(?P<title>.+?)\s*$")
_FIELD = re.compile(r"^-\s*(?P<key>Status|Applies to|Why)\s*:\s*(?P<value>.*)$", re.IGNORECASE)


@dataclass(frozen=True)
class Rule:
    area: str
    title: str
    body: tuple[str, ...]
    status: str
    applies_to: tuple[str, ...] = field(default_factory=tuple)

    @property
    def anchor(self) -> str:
        """GitHub-style heading anchor."""
        slug = re.sub(r"[^\w\- ]", "", self.title.lower()).strip()
        return re.sub(r"\s", "-", slug)

    @property
    def ref(self) -> str:
        return f"{RULES_DIR}/{self.area}.md#{self.anchor}"

    def render(self) -> str:
        return "\n".join([f"## {self.title}", *self.body])


def parse_rules(text: str, area: str) -> list[Rule]:
    """Parse every ``##`` section. Sections without a ``Status`` line get status ``missing``."""
    rules: list[Rule] = []
    title: str | None = None
    body: list[str] = []

    def flush() -> None:
        if title is None:
            return
        status = "missing"
        applies: tuple[str, ...] = ()
        for line in body:
            m = _FIELD.match(line.strip())
            if m is None:
                continue
            key = m.group("key").lower()
            if key == "status":
                status = m.group("value").strip().lower()
            elif key == "applies to":
                applies = tuple(g.strip() for g in m.group("value").split(",") if g.strip())
        rules.append(Rule(area=area, title=title, body=tuple(_trim(body)), status=status, applies_to=applies))

    for line in text.splitlines():
        heading = _HEADING.match(line)
        if heading is not None:
            flush()
            title, body = heading.group("title"), []
        elif title is not None:
            body.append(line.rstrip())
    flush()
    return rules


def _trim(lines: list[str]) -> list[str]:
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return lines


def areas_for_paths(paths: Iterable[str], config: RepoConfig) -> list[str]:
    """Areas whose globs match any of ``paths``, in config order."""
    paths = list(paths)
    return [area for area, globs in config.areas.items() if matches_any(paths, globs)]


def load_rules(repo_root: Path, config: RepoConfig, areas: Iterable[str]) -> list[Rule]:
    """Active rules from ``general.md`` plus the given areas (unknown areas are ignored)."""
    wanted = [GENERAL_AREA] + [a for a in dict.fromkeys(areas) if a in config.areas and a != GENERAL_AREA]
    rules_dir = repo_root / AGENTS_DIR / RULES_DIR
    loaded: list[Rule] = []
    for area in wanted:
        path = rules_dir / f"{area}.md"
        if not path.is_file():
            continue
        loaded.extend(r for r in parse_rules(path.read_text(encoding="utf-8"), area) if r.status == "active")
    return loaded


def render_rules(rules: Iterable[Rule]) -> str:
    return "\n\n".join(rule.render() for rule in rules)
