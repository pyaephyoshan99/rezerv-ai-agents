"""The tools agents may call. Policy is enforced here, in our code, never by prompt.

The SDK's built-in tools (Read, Grep, Bash, …) are disabled: they would bypass the path policy (a Grep over
the repo root would print ``.env``) and Bash would inherit the host environment. Instead every agent gets a
subset of these tools, served to the SDK as an in-process MCP server (``claude_sdk.py``) and called directly
by ``FakeRuntime``:

- ``read_file``, ``list_files``, ``search_code``: reads go through ``WritePolicy.check_read``.
- ``write_file``, ``edit_file``: writes go through ``WritePolicy.check_write``.
- ``run_command``: argv goes through the M1 ``CommandRunner`` allowlist.
- ``find_symbol``, ``show_symbol``, ``find_references`` (M9): lookups in the run's symbol index
  (``knowledge/index.py``). Symbols and references in files the read policy blocks are never shown, and
  ``show_symbol`` reads the source through ``check_read`` like ``read_file``. Offered only when the workspace
  has an index.

A refused call returns an error result to the agent (so it can adjust) and is recorded in
``ToolContext.refusals``. Nothing is written or run when a call is refused.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from rezerv_agents.commands import CommandNotAllowedError, CommandRunner
from rezerv_agents.config import AgentRole
from rezerv_agents.knowledge.index import (
    KnowledgeError,
    SymbolIndex,
    has_workspace_index,
    read_index,
    workspace_index_path,
)
from rezerv_agents.knowledge.lookup import best_matches, describe, find_symbols
from rezerv_agents.policy import PolicyViolation, WritePolicy, matches_deny

MAX_READ_BYTES = 200_000
MAX_LIST_ENTRIES = 500
MAX_SEARCH_MATCHES = 200
MAX_SEARCH_FILE_BYTES = 1_000_000
MAX_LINE_CHARS = 400
MAX_SYMBOL_LINES = 400
MAX_SYMBOL_RESULTS = 30
MAX_REFERENCES_SHOWN = 100
MAX_INDEX_BYTES = 50_000_000
SKIP_DIRS = frozenset({".git", "bin", "obj", "node_modules", "TestResults", ".vs", ".idea", "__pycache__"})

READ_TOOLS = ("read_file", "list_files", "search_code")
WRITE_TOOLS = ("write_file", "edit_file")
COMMAND_TOOLS = ("run_command",)
KNOWLEDGE_TOOLS = ("find_symbol", "show_symbol", "find_references")

DEFAULT_TOOLS: Mapping[AgentRole, tuple[str, ...]] = {
    AgentRole.INTAKE: (),
    AgentRole.CONTEXT: READ_TOOLS,
    AgentRole.PLANNER: READ_TOOLS,
    AgentRole.TESTER: READ_TOOLS + WRITE_TOOLS + COMMAND_TOOLS,
    AgentRole.CODER: READ_TOOLS + WRITE_TOOLS + COMMAND_TOOLS,
    AgentRole.REVIEWER: READ_TOOLS + COMMAND_TOOLS,
    AgentRole.RULE_DRAFTER: (),
}


def default_tools_for(role: AgentRole, workspace: Path | None = None) -> list[str]:
    """The role's tools; roles that read code also get the lookup tools when ``workspace`` has an index."""
    tools = list(DEFAULT_TOOLS[role])
    if workspace is not None and "read_file" in tools and has_workspace_index(workspace):
        tools += KNOWLEDGE_TOOLS
    return tools


@dataclass
class ToolOutput:
    text: str
    is_error: bool = False


@dataclass
class ToolCallRecord:
    tool: str
    args: dict[str, Any]
    is_error: bool
    summary: str


@dataclass
class ToolContext:
    policy: WritePolicy
    runner: CommandRunner | None
    allowed_tools: frozenset[str]
    calls: list[ToolCallRecord] = field(default_factory=list)
    refusals: list[ToolCallRecord] = field(default_factory=list)
    _index: SymbolIndex | None = None

    @property
    def workspace(self) -> Path:
        return self.policy.workspace

    def symbol_index(self) -> SymbolIndex:
        """The run's symbol index (read once per context). Raises ``KnowledgeError`` when there is none."""
        if self._index is None:
            if not has_workspace_index(self.workspace):
                raise KnowledgeError("this workspace has no symbol index; use search_code and read_file")
            self._index = read_index(workspace_index_path(self.workspace), max_bytes=MAX_INDEX_BYTES)
        return self._index


# --------------------------------------------------------------------------------------------------
# Argument models (also used as the JSON schemas advertised to the model)
# --------------------------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadFileArgs(_Args):
    path: str = Field(description="File path relative to the repository root.")
    start_line: int | None = Field(default=None, ge=1, description="First line to return (1-based).")
    end_line: int | None = Field(default=None, ge=1, description="Last line to return (inclusive).")


class ListFilesArgs(_Args):
    path: str = Field(default=".", description="Directory relative to the repository root.")
    max_depth: int = Field(default=3, ge=1, le=10, description="How many directory levels to list.")


class SearchCodeArgs(_Args):
    pattern: str = Field(description="Python regular expression to search for.")
    path: str = Field(
        default=".", description="Directory or file to search, relative to the repository root."
    )
    file_glob: str | None = Field(default=None, description="Only search files whose name matches, e.g. *.cs")
    ignore_case: bool = False


class WriteFileArgs(_Args):
    path: str = Field(description="File path relative to the repository root.")
    content: str = Field(description="Complete new file content.")


class EditFileArgs(_Args):
    path: str = Field(description="File path relative to the repository root.")
    old_text: str = Field(min_length=1, description="Exact text to replace; must occur exactly once.")
    new_text: str = Field(description="Replacement text.")


class FindSymbolArgs(_Args):
    query: str = Field(
        min_length=1,
        max_length=300,
        description="A name (Book), a qualified name (ReservationService.Book) or part of one.",
    )
    kind: str | None = Field(
        default=None, description="Only this kind: class, record, interface, enum, method, property, …"
    )


class SymbolNameArgs(_Args):
    name: str = Field(
        min_length=1,
        max_length=300,
        description="The symbol's qualified name (ReservationService.Book) or its id from find_symbol.",
    )


class RunCommandArgs(_Args):
    argv: list[str] = Field(min_length=1, description='Command as an argv list, e.g. ["dotnet", "test"].')


# --------------------------------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------------------------------


def _rel(ctx: ToolContext, path: Path) -> str:
    return path.relative_to(ctx.workspace.resolve()).as_posix()


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


async def _read_file(ctx: ToolContext, args: ReadFileArgs) -> ToolOutput:
    path = ctx.policy.check_read(args.path)
    if not path.is_file():
        return ToolOutput(f"not a file: {args.path}", is_error=True)
    data = path.read_bytes()
    if _is_binary(data):
        return ToolOutput(f"binary file not shown: {args.path}", is_error=True)
    lines = data.decode("utf-8", errors="replace").splitlines()
    start = (args.start_line or 1) - 1
    end = args.end_line if args.end_line is not None else len(lines)
    selected = lines[start:end]
    out: list[str] = []
    size = 0
    for number, line in enumerate(selected, start=start + 1):
        rendered = f"{number:>5}  {line}"
        size += len(rendered) + 1
        if size > MAX_READ_BYTES:
            out.append(f"... [truncated at line {number - 1}; use start_line to read more]")
            break
        out.append(rendered)
    header = f"{_rel(ctx, path)} (lines {start + 1}-{start + len(selected)} of {len(lines)})"
    return ToolOutput(header + "\n" + "\n".join(out))


def _visible(ctx: ToolContext, rel: str) -> bool:
    return matches_deny(rel, ctx.policy.blocked) is None


async def _list_files(ctx: ToolContext, args: ListFilesArgs) -> ToolOutput:
    root = ctx.policy.check_read(args.path)
    if not root.is_dir():
        return ToolOutput(f"not a directory: {args.path}", is_error=True)
    ws_root = ctx.workspace.resolve()
    entries: list[str] = []
    base_depth = len(root.relative_to(ws_root).parts)
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        depth = len(here.relative_to(ws_root).parts) - base_depth
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and not (here / d).is_symlink()
            and _visible(ctx, (here / d).relative_to(ws_root).as_posix())
        )
        if depth + 1 >= args.max_depth:
            entries.extend(f"{(here / d).relative_to(ws_root).as_posix()}/" for d in dirnames)
            dirnames[:] = []
        for name in sorted(filenames):
            rel = (here / name).relative_to(ws_root).as_posix()
            if _visible(ctx, rel):
                entries.append(rel)
        if len(entries) >= MAX_LIST_ENTRIES:
            break
    entries.sort()
    truncated = len(entries) > MAX_LIST_ENTRIES
    shown = entries[:MAX_LIST_ENTRIES]
    text = "\n".join(shown) if shown else "(empty)"
    if truncated:
        text += f"\n... [more than {MAX_LIST_ENTRIES} entries; list a subdirectory]"
    return ToolOutput(text)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    return re.compile("^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$")


async def _search_code(ctx: ToolContext, args: SearchCodeArgs) -> ToolOutput:
    try:
        regex = re.compile(args.pattern, re.IGNORECASE if args.ignore_case else 0)
    except re.error as exc:
        return ToolOutput(f"invalid regular expression: {exc}", is_error=True)
    root = ctx.policy.check_read(args.path)
    name_filter = _glob_to_regex(args.file_glob) if args.file_glob else None
    ws_root = ctx.workspace.resolve()
    files: list[Path]
    if root.is_file():
        files = [root]
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in SKIP_DIRS
                and not (here / d).is_symlink()
                and _visible(ctx, (here / d).relative_to(ws_root).as_posix())
            )
            files.extend(here / f for f in sorted(filenames))
    matches: list[str] = []
    for file in files:
        if file.is_symlink() or not file.is_file():
            continue
        rel = file.relative_to(ws_root).as_posix()
        if not _visible(ctx, rel):
            continue  # never search blocked files
        if name_filter is not None and not name_filter.match(file.name):
            continue
        if file.stat().st_size > MAX_SEARCH_FILE_BYTES:
            continue
        data = file.read_bytes()
        if _is_binary(data):
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), start=1):
            if regex.search(line):
                matches.append(f"{rel}:{number}: {line.strip()[:MAX_LINE_CHARS]}")
                if len(matches) >= MAX_SEARCH_MATCHES:
                    matches.append(f"... [stopped at {MAX_SEARCH_MATCHES} matches; narrow the search]")
                    return ToolOutput("\n".join(matches))
    return ToolOutput("\n".join(matches) if matches else "no matches")


async def _write_file(ctx: ToolContext, args: WriteFileArgs) -> ToolOutput:
    path = ctx.policy.check_write(args.path)
    if path.is_dir():
        return ToolOutput(f"is a directory: {args.path}", is_error=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    path.write_text(args.content, encoding="utf-8")
    return ToolOutput(f"{'updated' if existed else 'created'} {_rel(ctx, path)} ({len(args.content)} chars)")


async def _edit_file(ctx: ToolContext, args: EditFileArgs) -> ToolOutput:
    path = ctx.policy.check_write(args.path)
    if not path.is_file():
        return ToolOutput(f"not a file: {args.path}", is_error=True)
    text = path.read_text(encoding="utf-8")
    count = text.count(args.old_text)
    if count != 1:
        return ToolOutput(f"old_text must occur exactly once in {args.path}; found {count}", is_error=True)
    path.write_text(text.replace(args.old_text, args.new_text, 1), encoding="utf-8")
    return ToolOutput(f"edited {_rel(ctx, path)}")


async def _run_command(ctx: ToolContext, args: RunCommandArgs) -> ToolOutput:
    if ctx.runner is None:
        return ToolOutput("running commands is not available to this agent", is_error=True)
    is_test = args.argv[:2] == ["dotnet", "test"]
    result = await ctx.runner.run(args.argv, kind="test" if is_test else "generic")
    status = "timed out" if result.timed_out else f"exit code {result.exit_code}"
    return ToolOutput(f"$ {' '.join(result.argv)}\n[{status}, {result.duration_s}s]\n{result.output}")


def _symbol_visible(ctx: ToolContext) -> Callable[[str], bool]:
    return lambda path: _visible(ctx, path)


def _ambiguous(name: str, found: list[Any]) -> ToolOutput:
    listed = "\n".join(f"- {s.id}: {describe(s)}" for s in found[:MAX_SYMBOL_RESULTS])
    return ToolOutput(f"{len(found)} symbols match {name!r}; pass one of these ids:\n{listed}", is_error=True)


async def _find_symbol(ctx: ToolContext, args: FindSymbolArgs) -> ToolOutput:
    index = ctx.symbol_index()
    found = find_symbols(
        index, args.query, visible=_symbol_visible(ctx), kind=args.kind, limit=MAX_SYMBOL_RESULTS + 1
    )
    if not found:
        return ToolOutput(f"no symbol matches {args.query!r}")
    lines = [f"{s.id}\n  {describe(s)}" for s in found[:MAX_SYMBOL_RESULTS]]
    if len(found) > MAX_SYMBOL_RESULTS:
        lines.append(f"... [more than {MAX_SYMBOL_RESULTS} matches; be more specific]")
    return ToolOutput("\n".join(lines))


def _stale_note(ctx: ToolContext, path: str, index: SymbolIndex) -> str:
    """A warning when the file changed since it was indexed (line numbers may have moved)."""
    expected = index.file_hashes().get(path)
    current = hashlib.sha256((ctx.workspace / path).read_bytes()).hexdigest()
    if expected is not None and expected != current:
        return f"\nNote: {path} changed since it was indexed; lines may have moved (check with read_file)."
    return ""


async def _show_symbol(ctx: ToolContext, args: SymbolNameArgs) -> ToolOutput:
    index = ctx.symbol_index()
    found = best_matches(index, args.name, visible=_symbol_visible(ctx))
    if not found:
        return ToolOutput(f"no symbol matches {args.name!r}", is_error=True)
    if len(found) > 1:
        return _ambiguous(args.name, found)
    symbol = found[0]
    path = ctx.policy.check_read(symbol.path)
    if not path.is_file():
        return ToolOutput(f"{symbol.path} no longer exists", is_error=True)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = symbol.line
    while start > 1 and lines[start - 2].lstrip().startswith(("///", "[")):  # doc comment and attributes
        start -= 1
    end = min(symbol.end_line, len(lines), start + MAX_SYMBOL_LINES - 1)
    body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
    more = f"\n... [truncated; read_file {symbol.path} from line {end + 1}]" if end < symbol.end_line else ""
    header = f"{describe(symbol)}\n"
    return ToolOutput(header + body + more + _stale_note(ctx, symbol.path, index))


async def _find_references(ctx: ToolContext, args: SymbolNameArgs) -> ToolOutput:
    index = ctx.symbol_index()
    found = best_matches(index, args.name, visible=_symbol_visible(ctx))
    if not found:
        return ToolOutput(f"no symbol matches {args.name!r}", is_error=True)
    if len(found) > 1:
        return _ambiguous(args.name, found)
    symbol = found[0]
    texts: dict[str, list[str]] = {}
    out: list[str] = []
    hidden = 0
    for ref in symbol.references:
        if not _visible(ctx, ref.path):
            hidden += 1
            continue
        if ref.path not in texts:
            file = ctx.workspace / ref.path
            texts[ref.path] = (
                file.read_text(encoding="utf-8", errors="replace").splitlines()
                if file.is_file() and not file.is_symlink()
                else []
            )
        lines = texts[ref.path]
        code = lines[ref.line - 1].strip()[:MAX_LINE_CHARS] if ref.line <= len(lines) else ""
        out.append(f"{ref.path}:{ref.line}: {code}")
        if len(out) >= MAX_REFERENCES_SHOWN:
            out.append(f"... [stopped at {MAX_REFERENCES_SHOWN} references]")
            break
    head = f"{describe(symbol)}\n"
    if not out:
        return ToolOutput(head + "no references in readable files")
    return ToolOutput(head + "\n".join(out))


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[_Args]
    handler: Callable[[ToolContext, Any], Awaitable[ToolOutput]]

    def input_schema(self) -> dict[str, Any]:
        return self.args_model.model_json_schema()


TOOL_SPECS: Mapping[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            "read_file",
            "Read a text file from the repository (with line numbers). Optionally a line range.",
            ReadFileArgs,
            _read_file,
        ),
        ToolSpec(
            "list_files",
            "List files and directories under a directory of the repository.",
            ListFilesArgs,
            _list_files,
        ),
        ToolSpec(
            "search_code",
            "Search repository files with a regular expression. Returns path:line: text matches.",
            SearchCodeArgs,
            _search_code,
        ),
        ToolSpec(
            "write_file",
            "Create or overwrite a file with the given content (only paths your role may write).",
            WriteFileArgs,
            _write_file,
        ),
        ToolSpec(
            "edit_file",
            "Replace one exact occurrence of old_text with new_text in a file.",
            EditFileArgs,
            _edit_file,
        ),
        ToolSpec(
            "find_symbol",
            "Find C# types and members by name in the symbol index: signature, file, lines, reference count. "
            "Cheaper than searching and reading whole files.",
            FindSymbolArgs,
            _find_symbol,
        ),
        ToolSpec(
            "show_symbol",
            "Show the source of one type or member (with its doc comment), by qualified name or id.",
            SymbolNameArgs,
            _show_symbol,
        ),
        ToolSpec(
            "find_references",
            "List where a type or member is used in the repository (path:line: code).",
            SymbolNameArgs,
            _find_references,
        ),
        ToolSpec(
            "run_command",
            "Run an allowlisted command (argv list, no shell) in the repository, e.g. dotnet test.",
            RunCommandArgs,
            _run_command,
        ),
    )
}


async def execute_tool(ctx: ToolContext, name: str, args: Mapping[str, Any]) -> ToolOutput:
    """Validate arguments, enforce policy and run one tool call. Never raises for refusals."""
    record_args = dict(args)
    if name not in ctx.allowed_tools or name not in TOOL_SPECS:
        out = ToolOutput(f"tool not available to this agent: {name}", is_error=True)
        ctx.refusals.append(ToolCallRecord(name, record_args, True, out.text))
        ctx.calls.append(ToolCallRecord(name, record_args, True, out.text))
        return out
    spec = TOOL_SPECS[name]
    try:
        parsed = spec.args_model.model_validate(dict(args))
        out = await spec.handler(ctx, parsed)
    except ValidationError as exc:
        out = ToolOutput(f"invalid arguments: {exc}", is_error=True)
    except (PolicyViolation, CommandNotAllowedError) as exc:
        out = ToolOutput(f"refused by policy: {exc}", is_error=True)
        ctx.refusals.append(ToolCallRecord(name, record_args, True, out.text))
    except KnowledgeError as exc:
        out = ToolOutput(str(exc), is_error=True)
    except OSError as exc:
        out = ToolOutput(f"{type(exc).__name__}: {exc.strerror or exc}", is_error=True)
    summary = out.text.splitlines()[0][:200] if out.text else ""
    ctx.calls.append(ToolCallRecord(name, record_args, out.is_error, summary))
    return out
