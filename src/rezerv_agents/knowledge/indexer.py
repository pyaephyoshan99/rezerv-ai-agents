"""Builds and caches symbol indexes with ``tools/roslyn-indexer`` (BUILD_SPEC.md section 16, M9).

- The indexer is our own .NET app. It is built once into ``knowledge.indexer_build_dir`` (again when its
  sources change) and run as ``dotnet <dll> --root <repo> --out <file>``: an argv list, no shell, a timeout,
  and only the allowlisted environment variables (no credentials).
- It only parses the target's ``.cs`` files. It never builds the target, restores its packages or runs its
  code.
- One index per repo and commit SHA, cached in ``knowledge.cache_dir/<repo>/<sha>.json``. For a new SHA, the
  newest cached index of the same repo is reused when no ``.cs`` file changed (a merge that only touched other
  files); otherwise the repository is parsed again. A full parse takes seconds, and Roslyn needs the whole
  compilation to resolve references, so there is no per-file update. Folder summaries, which cost model calls,
  are the incremental part (``summaries.py``).
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from pathlib import Path

from rezerv_agents.config import CommandSettings, KnowledgeSettings
from rezerv_agents.knowledge.index import (
    KnowledgeError,
    SymbolIndex,
    read_index,
    repo_key,
    source_fingerprint,
    write_index,
)
from rezerv_agents.logs import get_logger

_log = get_logger(__name__)
DLL_NAME = "RoslynIndexer.dll"
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
_OUTPUT_CAP = 4000


class RoslynIndexer:
    def __init__(
        self,
        settings: KnowledgeSettings,
        commands: CommandSettings,
        *,
        dotnet: str = "dotnet",
        host_env: Mapping[str, str] | None = None,
    ) -> None:
        self.settings = settings
        self._commands = commands
        self._dotnet = dotnet
        self._host_env = dict(os.environ if host_env is None else host_env)
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ public

    def cache_path(self, repo: str, sha: str) -> Path:
        if not _SHA.match(sha):
            raise KnowledgeError(f"not a commit SHA: {sha!r}")
        return self.settings.cache_dir / repo_key(repo) / f"{sha}.json"

    async def index(self, *, repo: str, root: Path, sha: str) -> Path:
        """The index file for ``repo`` at ``sha`` (checked out in ``root``), built or reused."""
        target = self.cache_path(repo, sha)
        async with self._lock:
            if target.is_file():
                read_index(target, max_bytes=self.settings.max_index_bytes)  # still valid?
                return target
            reused = self._reuse_previous(target, root)
            if reused is not None:
                write_index(reused, target)
                _log.info("symbol index reused", extra={"repo": repo, "sha": sha})
                return target
            await self._ensure_built()
            tmp = target.with_suffix(".building")
            tmp.parent.mkdir(parents=True, exist_ok=True)
            await self._run([self._dotnet, str(self._dll()), "--root", str(root), "--out", str(tmp)])
            index = read_index(tmp, max_bytes=self.settings.max_index_bytes)
            tmp.replace(target)
            _log.info(
                "symbol index built",
                extra={"repo": repo, "sha": sha, "files": len(index.files), "symbols": len(index.symbols)},
            )
            return target

    # ------------------------------------------------------------------ internals

    def _reuse_previous(self, target: Path, root: Path) -> SymbolIndex | None:
        folder = target.parent
        if not folder.is_dir():
            return None
        previous = sorted(
            (p for p in folder.glob("*.json") if p != target), key=lambda p: p.stat().st_mtime, reverse=True
        )
        if not previous:
            return None
        try:
            index = read_index(previous[0], max_bytes=self.settings.max_index_bytes)
        except KnowledgeError:
            return None
        return index if index.file_hashes() == source_fingerprint(root) else None

    def _dll(self) -> Path:
        return self.settings.indexer_build_dir.resolve() / DLL_NAME

    def _sources_newer_than(self, built: Path) -> bool:
        project = self.settings.indexer_project
        stamp = built.stat().st_mtime
        return any(
            p.stat().st_mtime > stamp
            for p in project.iterdir()
            if p.is_file() and p.suffix in {".cs", ".csproj", ".json"}
        )

    async def _ensure_built(self) -> None:
        dll = self._dll()
        project = self.settings.indexer_project
        if not (project / "RoslynIndexer.csproj").is_file():
            raise KnowledgeError(f"indexer project not found: {project}")
        if dll.is_file() and not self._sources_newer_than(dll):
            return
        _log.info("building the Roslyn indexer", extra={"project": str(project)})
        await self._run(
            [
                self._dotnet,
                "build",
                str(project / "RoslynIndexer.csproj"),
                "-c",
                "Release",
                "--nologo",
                "-o",
                str(dll.parent),
            ]
        )

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in self._host_env.items() if k in self._commands.env_allowlist}
        env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
        env.setdefault("DOTNET_NOLOGO", "1")
        return env

    async def _run(self, argv: list[str]) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env(),
            )
        except OSError as exc:
            raise KnowledgeError(f"cannot run {argv[0]}: {exc.strerror or exc}") from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.settings.timeout_seconds)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise KnowledgeError(f"{argv[1]} timed out after {self.settings.timeout_seconds}s") from exc
        if proc.returncode != 0:
            text = out.decode("utf-8", errors="replace")[-_OUTPUT_CAP:]
            raise KnowledgeError(f"{Path(argv[1]).name} failed (exit {proc.returncode}):\n{text}")
