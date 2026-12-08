"""Queries over a ``SymbolIndex``: pure functions, used by the agents' lookup tools and the summaries.

Matching is by name, case-insensitive: exact name or qualified name first (``Book``,
``ReservationService.Book``), then names containing the query. A documentation-comment id
(``M:Ns.Type.Method(...)``) matches exactly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from rezerv_agents.knowledge.index import Symbol, SymbolIndex

Visible = Callable[[str], bool]


def _rank(symbol: Symbol, query: str) -> int | None:
    q = query.lower()
    if symbol.id == query:
        return 0
    if symbol.qualified_name.lower() == q:
        return 1
    if symbol.name.lower() == q:
        return 2
    if symbol.qualified_name.lower().endswith("." + q):
        return 3
    if q in symbol.qualified_name.lower():
        return 4
    return None


def find_symbols(
    index: SymbolIndex,
    query: str,
    *,
    visible: Visible,
    kind: str | None = None,
    limit: int = 30,
) -> list[Symbol]:
    """Symbols matching ``query``, best matches first, only in files ``visible`` allows."""
    query = query.strip()
    if not query:
        return []
    ranked: list[tuple[int, str, int, Symbol]] = []
    for symbol in index.symbols:
        if kind is not None and symbol.kind != kind:
            continue
        rank = _rank(symbol, query)
        if rank is None or not visible(symbol.path):
            continue
        ranked.append((rank, symbol.path, symbol.line, symbol))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked[:limit]]


def best_matches(index: SymbolIndex, query: str, *, visible: Visible) -> list[Symbol]:
    """The symbols with the best rank only: one when the query is precise, several when it is ambiguous."""
    found = find_symbols(index, query, visible=visible, limit=200)
    if not found:
        return []
    top = _rank(found[0], query.strip())
    return [s for s in found if _rank(s, query.strip()) == top]


def symbols_in(index: SymbolIndex, paths: Iterable[str]) -> list[Symbol]:
    wanted = set(paths)
    return [s for s in index.symbols if s.path in wanted]


def describe(symbol: Symbol) -> str:
    """One line: kind, signature, location, reference count and summary."""
    refs = len(symbol.references)
    text = f"{symbol.kind} {symbol.signature}  [{symbol.path}:{symbol.line}-{symbol.end_line}, {refs} refs]"
    if symbol.summary:
        text += f"  {symbol.summary[:160]}"
    return text
