"""Give the candidates from readable namespaces one order per search signal."""

import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from heapq import heappop, heappush

from pydantic import FiniteFloat, TypeAdapter, ValidationError
from returns.result import Failure, Result, Success
from turbopuffer import NotFoundError, TurbopufferError
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import NamespaceMultiQueryResponse
from turbopuffer.types.row import Row

from lazar_library.filters import Scope, index_filter
from lazar_library.namespace import ContentNamespace
from lazar_library.ranking import TERM

_DISTANCE = TypeAdapter(FiniteFloat)
_PARALLEL_QUERIES = 8


type Asked = NamespaceMultiQueryResponse | NotFoundError | TurbopufferError


def ask_each(namespaces: Sequence[ContentNamespace], *, queries: list[Query]) -> list[Asked]:
    """Each namespace's answer or failure, in their order."""

    def ask(namespace: ContentNamespace) -> Asked:
        try:
            return namespace.multi_query(queries=queries)
        except (NotFoundError, TurbopufferError) as error:
            return error

    with ThreadPoolExecutor(max_workers=_PARALLEL_QUERIES) as pool:
        return list(pool.map(ask, namespaces))


def query(
    rank: tuple[str, str, list[float]] | tuple[str, str, str], *, width: int, wanted: Scope
) -> Query:
    """`exclude_attributes`, because TurboPuffer refuses to include a name no row has carried yet,
    as before the first Git row."""
    return {
        "rank_by": rank,
        "top_k": width,
        "exclude_attributes": ["vector", "content"] if rank[0] == "vector" else ["vector"],
        "filters": index_filter(wanted),
    }


def by_distance(rows: Iterable[Row]) -> Result[list[Row], str]:
    """Cosine distances share a scale across namespaces using the same query vector."""
    scored: list[tuple[float, str, Row]] = []
    for row in rows:
        try:
            distance = _DISTANCE.validate_python((row.model_extra or {}).get("$dist"), strict=True)
        except ValidationError:
            return Failure("TurboPuffer returned a vector match without a finite distance.")
        scored.append((distance, str(row.id), row))
    ordered: dict[str, Row] = {}
    for _, key, row in sorted(scored, key=lambda match: match[:2]):
        _ = ordered.setdefault(key, row)
    return Success(list(ordered.values()))


def by_keyword(runs: Iterable[Sequence[Row]], words: str) -> Iterator[Row]:
    """Use common text evidence only to choose the next namespace, never to reorder one."""
    nonempty = [rows for rows in runs if rows]
    if len(nonempty) == 1:
        yield from nonempty[0]
        return
    scores = _keyword_scores((row for run in nonempty for row in run), words)
    heads: list[tuple[float, str, int, Row]] = []
    tails = [iter(run) for run in nonempty]

    def enqueue(row: Row, run: int) -> None:
        key = str(row.id)
        heappush(heads, (scores.get(key, 0.0), key, run, row))

    for run, tail in enumerate(tails):
        enqueue(next(tail), run)
    seen: set[str] = set()
    while heads:
        _, key, run, row = heappop(heads)
        if key not in seen:
            seen.add(key)
            yield row
        if (following := next(tails[run], None)) is not None:
            enqueue(following, run)


def _keyword_scores(rows: Iterable[Row], words: str) -> dict[str, float]:
    """TurboPuffer's BM25 scores use different corpora, so they cannot compare the heads."""
    texts = {str(row.id): (row.model_extra or {}).get("content") for row in rows}
    ids = list(texts)
    terms = dict.fromkeys(TERM.findall(words.casefold()))
    if not ids or not terms:
        return {}
    query = " OR ".join(f'"{term}"' for term in terms)
    with closing(sqlite3.connect(":memory:")) as index:
        _ = index.execute(
            "CREATE VIRTUAL TABLE candidates USING fts5(text, tokenize='porter unicode61')"
        )
        _ = index.executemany(
            "INSERT INTO candidates (rowid, text) VALUES (?, ?)",
            enumerate(texts.values(), start=1),
        )
        held = index.execute(
            "SELECT rowid, bm25(candidates) FROM candidates WHERE candidates MATCH ?", (query,)
        )
        return {ids[int(number) - 1]: float(score) for number, score in held}
