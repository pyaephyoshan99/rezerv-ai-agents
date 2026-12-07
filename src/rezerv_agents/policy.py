"""Path policy: what each agent role may read and write (BUILD_SPEC.md section 7.2 and 14.6).

This module is pure, synchronous logic. The runtime (M2) calls ``WritePolicy.check_read`` and
``WritePolicy.check_write`` from its permission hooks, so a refused action never runs. Policy never depends
on what a prompt says.

Matching rules
- Patterns are relative to the workspace root and use ``/``. ``**`` as a whole segment matches zero or more
  directories; ``*`` and ``?`` never cross ``/``; ``[...]`` is a character class.
- **Deny lists** (always-blocked, ``paths.blocked``, ``coder_cannot_write``, write-protected config) match
  case-insensitively, and match if the path **or any parent directory** matches. This is deliberately
  conservative: ``.ENV`` is still ``.env`` on a case-insensitive file system, and a ``secrets/`` folder blocks
  everything in it.
- **Allow lists** (``tester_can_write``) match case-sensitively and only against the path itself.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath

from rezerv_agents.config import AgentRole
from rezerv_agents.domain.repo_config import RepoConfig

# Section 7.2: blocked for every agent, for reads and writes.
ALWAYS_BLOCKED: tuple[str, ...] = (
    ".git/**",
    ".github/**",
    ".agents/**",
    "**/*.pem",
    "**/*.key",
    "**/.env*",
    "**/appsettings.*.json",
    "**/secrets*",
)

# Section 14.6: agents cannot edit CI config, build/test infrastructure config or package sources.
# These stay readable (agents need to understand the build) but are never writable.
WRITE_PROTECTED: tuple[str, ...] = (
    "**/.gitlab-ci.yml",
    "**/azure-pipelines*.yml",
    "**/Jenkinsfile",
    "**/.circleci/**",
    "**/global.json",
    "**/nuget.config",
    "**/Directory.Build.props",
    "**/Directory.Build.targets",
    "**/Directory.Packages.props",
    "**/*.runsettings",
    "**/.editorconfig",
    "**/.config/dotnet-tools.json",
    "**/.gitattributes",
    "**/.gitmodules",
)

WRITING_ROLES = frozenset({AgentRole.TESTER, AgentRole.CODER})


class PolicyViolation(Exception):  # noqa: N818 - "violation" reads better than "error" here
    """Base class for every refusal by the path policy."""


class PathEscapeError(PolicyViolation):
    """The path resolves outside the workspace (``..``, absolute path or symlink)."""


class BlockedPathError(PolicyViolation):
    """The path matches a glob that is blocked for this role."""


class WriteNotAllowedError(PolicyViolation):
    """The role may not write this path (read-only role, or outside its writable area)."""


# --------------------------------------------------------------------------------------------------
# Glob matching
# --------------------------------------------------------------------------------------------------


def _translate(pattern: str) -> str:
    """Translate a ``**``-aware glob into a regular expression (without anchors)."""
    if pattern == "**":
        return ".*"
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        at_segment_start = i == 0 or pattern[i - 1] == "/"
        if at_segment_start and pattern.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif pattern[i:] == "/**":
            out.append("(?:/[^/]+)*")
            i += 3
        elif pattern[i] == "*":
            while i < n and pattern[i] == "*":  # a stray "**" inside a segment acts like "*"
                i += 1
            out.append("[^/]*")
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 2 if pattern.startswith("[!", i) else i + 1)
            if end == -1:
                out.append(re.escape("["))
                i += 1
                continue
            body = pattern[i + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            body = body.replace("\\", "\\\\")
            out.append(f"(?!/)[{body}]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


@lru_cache(maxsize=1024)
def _compile(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    if not pattern or pattern.startswith("/"):
        raise ValueError(f"glob must be non-empty and relative: {pattern!r}")
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile(rf"\A{_translate(pattern)}\Z", flags)


def glob_match(path: str, pattern: str, *, ignore_case: bool = False) -> bool:
    """True if the workspace-relative POSIX ``path`` matches ``pattern``."""
    return _compile(pattern, ignore_case).match(path) is not None


def _self_and_parents(path: str) -> Iterable[str]:
    parts = PurePosixPath(path).parts
    for i in range(len(parts), 0, -1):
        yield "/".join(parts[:i])


def matches_deny(path: str, patterns: Iterable[str]) -> str | None:
    """Return the first deny pattern matching ``path`` or one of its parents (case-insensitive)."""
    patterns = tuple(patterns)
    for candidate in _self_and_parents(path):
        for pattern in patterns:
            if glob_match(candidate, pattern, ignore_case=True):
                return pattern
    return None


def matches_allow(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_match(path, pattern) for pattern in patterns)


def matches_any(paths: Iterable[str], patterns: Sequence[str]) -> list[str]:
    """Return the paths that match (deny-style) any of ``patterns``. Used by risk rules."""
    return [p for p in paths if matches_deny(p, patterns) is not None]


# --------------------------------------------------------------------------------------------------
# Resolving paths inside the workspace
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedPath:
    absolute: Path
    relative: str  # POSIX, relative to the workspace root; "" for the root itself


def resolve_in_workspace(workspace: Path, path: str | os.PathLike[str]) -> ResolvedPath:
    """Resolve ``path`` (relative to the workspace, or absolute) and require it to stay inside.

    Every symlink in the path is followed, including dangling ones, so a link pointing outside the
    workspace is refused even if its target does not exist yet.
    """
    raw = os.fspath(path)
    if "\x00" in raw:
        raise PathEscapeError("path contains a NUL byte")
    root = workspace.resolve(strict=True)
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = Path(os.path.realpath(candidate))
    if resolved != root and not resolved.is_relative_to(root):
        raise PathEscapeError(f"path escapes the workspace: {raw}")
    relative = resolved.relative_to(root).as_posix()
    return ResolvedPath(absolute=resolved, relative="" if relative == "." else relative)


def _lexical_relative(workspace: Path, path: str | os.PathLike[str]) -> str | None:
    """The requested path, normalised without following symlinks, relative to the workspace."""
    raw = Path(os.fspath(path))
    root = workspace.resolve()
    absolute = raw if raw.is_absolute() else root / raw
    normal = Path(os.path.normpath(absolute))
    if not normal.is_relative_to(root):
        return None
    rel = normal.relative_to(root).as_posix()
    return "" if rel == "." else rel


# --------------------------------------------------------------------------------------------------
# Per-role policy
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WritePolicy:
    """What one agent role may read and write in one workspace.

    ``write_allow`` is ``None`` when the role may write anywhere not denied (Coder), a tuple of globs when
    it may write only there (Tester), and the role is read-only when ``can_write`` is False.
    """

    role: AgentRole
    workspace: Path
    blocked: tuple[str, ...]
    write_deny: tuple[str, ...]
    write_allow: tuple[str, ...] | None
    can_write: bool

    def _check_blocked(self, path: str | os.PathLike[str]) -> ResolvedPath:
        resolved = resolve_in_workspace(self.workspace, path)
        # Check both the requested path and where it really points, so a symlink can't be used to
        # reach a blocked file, and a blocked name can't be used as a link to somewhere else.
        lexical = _lexical_relative(self.workspace, path)
        for rel in {resolved.relative, lexical or ""}:
            if not rel:
                continue
            pattern = matches_deny(rel, self.blocked)
            if pattern is not None:
                raise BlockedPathError(f"{rel} is blocked for all agents ({pattern})")
        return resolved

    def check_read(self, path: str | os.PathLike[str]) -> Path:
        """Return the absolute path if ``role`` may read it; raise a ``PolicyViolation`` otherwise."""
        return self._check_blocked(path).absolute

    def check_write(self, path: str | os.PathLike[str]) -> Path:
        """Return the absolute path if ``role`` may write it; raise a ``PolicyViolation`` otherwise."""
        if not self.can_write:
            raise WriteNotAllowedError(f"{self.role.value} is read-only")
        resolved = self._check_blocked(path)
        lexical = _lexical_relative(self.workspace, path) or resolved.relative
        if not resolved.relative:
            raise WriteNotAllowedError("cannot write the workspace root")
        for rel in {resolved.relative, lexical}:
            pattern = matches_deny(rel, self.write_deny)
            if pattern is not None:
                raise WriteNotAllowedError(f"{self.role.value} may not write {rel} ({pattern})")
            if self.write_allow is not None and not matches_allow(rel, self.write_allow):
                raise WriteNotAllowedError(
                    f"{self.role.value} may only write {list(self.write_allow)}; refused {rel}"
                )
        return resolved.absolute


def build_write_policy(role: AgentRole, workspace: Path, repo_config: RepoConfig) -> WritePolicy:
    blocked = ALWAYS_BLOCKED + tuple(repo_config.paths.blocked)
    if role is AgentRole.TESTER:
        return WritePolicy(
            role=role,
            workspace=workspace,
            blocked=blocked,
            write_deny=WRITE_PROTECTED,
            write_allow=tuple(repo_config.paths.tester_can_write),
            can_write=True,
        )
    if role is AgentRole.CODER:
        return WritePolicy(
            role=role,
            workspace=workspace,
            blocked=blocked,
            write_deny=WRITE_PROTECTED + tuple(repo_config.paths.coder_cannot_write),
            write_allow=None,
            can_write=True,
        )
    return WritePolicy(
        role=role,
        workspace=workspace,
        blocked=blocked,
        write_deny=WRITE_PROTECTED,
        write_allow=(),
        can_write=False,
    )
