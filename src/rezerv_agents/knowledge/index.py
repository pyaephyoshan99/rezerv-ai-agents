"""The symbol index (BUILD_SPEC.md section 16, M9): models, files, and where a run's copy lives.

``tools/roslyn-indexer`` writes the JSON; this module reads and checks it. One index exists per repo and
commit SHA (``knowledge.cache_dir/<repo>/<sha>.json``). A run gets a copy inside its workspace's ``.git``
folder (``INDEX_IN_WORKSPACE``): agents' lookup tools can read it there, it never appears in a diff or commit,
and the worker process needs no extra plumbing.

The index covers the whole repository, blocked paths included. The lookup tools filter by the read policy
before anything reaches an agent.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

FORMAT_VERSION = 1
INDEX_IN_WORKSPACE = Path(".git") / "rezerv-knowledge" / "index.json"
# Same folders the indexer skips (tools/roslyn-indexer/Program.cs).
SKIP_DIRS = frozenset({".git", "bin", "obj", "node_modules", "TestResults", ".vs", ".idea", "packages"})
MAX_SOURCE_FILE_BYTES = 1_000_000

SymbolKind = Literal[
    "class",
    "record",
    "struct",
    "interface",
    "enum",
    "delegate",
    "constructor",
    "method",
    "property",
    "event",
    "enum_member",
    "other",
]
TYPE_KINDS = frozenset({"class", "record", "struct", "interface", "enum", "delegate"})


class KnowledgeError(Exception):
    """The index could not be built, read or used."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FileEntry(_Model):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Reference(_Model):
    path: str
    line: int = Field(ge=1)


class Symbol(_Model):
    id: str  # Roslyn documentation-comment id, e.g. "M:Ns.Type.Method(System.Int32)"
    name: str
    qualified_name: str  # "Type.Method", "Outer.Inner"
    kind: SymbolKind
    signature: str
    container: str | None = None
    path: str
    line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    summary: str | None = None
    references: tuple[Reference, ...] = ()


class SymbolIndex(_Model):
    version: int
    files: tuple[FileEntry, ...]
    symbols: tuple[Symbol, ...]

    def file_hashes(self) -> dict[str, str]:
        return {f.path: f.sha256 for f in self.files}


def parse_index(text: str, *, source: str) -> SymbolIndex:
    try:
        index = SymbolIndex.model_validate_json(text)
    except ValidationError as exc:
        raise KnowledgeError(f"{source}: not a valid symbol index: {exc.error_count()} errors") from exc
    if index.version != FORMAT_VERSION:
        raise KnowledgeError(f"{source}: index format {index.version}, expected {FORMAT_VERSION}")
    return index


def read_index(path: Path, *, max_bytes: int | None = None) -> SymbolIndex:
    try:
        size = path.stat().st_size
        if max_bytes is not None and size > max_bytes:
            raise KnowledgeError(f"{path}: index is {size} bytes, more than {max_bytes}")
        return parse_index(path.read_text(encoding="utf-8"), source=str(path))
    except OSError as exc:
        raise KnowledgeError(f"{path}: {exc.strerror or exc}") from exc


def write_index(index: SymbolIndex, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(index.model_dump_json(), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------------------------------
# A run's copy
# --------------------------------------------------------------------------------------------------


def workspace_index_path(workspace: Path) -> Path:
    return workspace / INDEX_IN_WORKSPACE


def install_index(workspace: Path, index_file: Path) -> Path:
    """Copy the index into the workspace's ``.git`` folder, where the lookup tools find it."""
    git_dir = workspace / ".git"
    if not git_dir.is_dir():
        raise KnowledgeError(f"{workspace} has no .git folder to keep the index in")
    target = workspace_index_path(workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(index_file, target)
    return target


def has_workspace_index(workspace: Path) -> bool:
    path = workspace_index_path(workspace)
    return path.is_file() and not path.is_symlink()


# --------------------------------------------------------------------------------------------------
# Cache keys
# --------------------------------------------------------------------------------------------------


def repo_key(repo: str) -> str:
    """A folder name for ``repo`` (a path or ``owner/name``): a readable part plus a short hash."""
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", repo).strip("._")[-60:] or "repo"
    return f"{readable}-{hashlib.sha256(repo.encode()).hexdigest()[:12]}"


def source_fingerprint(root: Path) -> dict[str, str]:
    """SHA-256 of every ``.cs`` file the indexer would read, by relative path."""
    root = root.resolve()
    found: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not (here / d).is_symlink()]
        for name in filenames:
            if not name.endswith(".cs"):
                continue
            file = here / name
            if file.is_symlink() or file.stat().st_size > MAX_SOURCE_FILE_BYTES:
                continue
            found[file.relative_to(root).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return found
