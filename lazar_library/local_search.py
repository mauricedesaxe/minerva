"""Search by word on this computer, with no account: SQLite's FTS5 ranks the text.

The word index is built in memory from the records and Git files as they are now, for one search,
and is gone after it. So it can never be stale or need a backup, and a host's schema does not
change. The price is that each search reads everything that passes the filters.
"""

import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing
from typing import NamedTuple

from pydantic import TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters, scope
from lazar_library.git_index import GitPointer
from lazar_library.git_search import GitFileKey, GitView, IndexState, view_git_unindexed
from lazar_library.index import record_document
from lazar_library.ranking import TERM, fuse, without_filler
from lazar_library.search import (
    Answer,
    Catalog,
    GitHit,
    GitSearched,
    HitKey,
    RecordHit,
    SearchFailure,
    SearchMode,
    Waiting,
    accepted,
    refusal,
    without_repeats,
)
from lazar_library.store_records_models import Record

_POSSESSIVE = re.compile(r"['\u2019]s$", re.IGNORECASE)
_NOTHING_WAITS = Waiting(0, ())
_ROWS = TypeAdapter(list[tuple[int]])


class _Passage(NamedTuple):
    key: HitKey
    heading: str
    text: str


def search_local(
    session: Session,
    *,
    catalog: Catalog,
    text: str,
    top_k: int,
    filters: SearchFilters | None = None,
) -> Result[Answer, SearchFailure]:
    """Every hit is `current` and nothing waits, because no stored index takes part."""
    wanted = scope(SearchFilters() if filters is None else filters, catalog.kinds)
    refused = refusal(session, catalog, filters=wanted.filters)
    if refused is not None:
        return Failure(refused)
    records = accepted(
        session, select(Record).where(Record.collection.in_(catalog.searchable)), wanted=wanted
    )
    view = view_git_unindexed(catalog.git, wanted=wanted)
    ranked = _ranked([*_record_passages(records), *_git_passages(view)], text)
    scores = fuse([[passage.key for passage in ranked]])
    matched = {number: row for number, row in records.items() if number in scores}
    hits: list[RecordHit | GitHit] = [
        RecordHit(number, records[number].version, scores[number], None, IndexState.CURRENT)
        for number in without_repeats(catalog, matched, scores=scores)
    ]
    hits.extend(_git_hits(view, ranked, scores=scores))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return Success(
        Answer(
            mode=SearchMode.LOCAL,
            hits=tuple(hits[:top_k]),
            records=_NOTHING_WAITS,
            git={
                name: GitSearched(
                    None if project.checkout is None else project.checkout.commit,
                    project.unavailable,
                    _NOTHING_WAITS,
                )
                for name, project in view.items()
            },
        )
    )


def _record_passages(records: Mapping[int, Record]) -> Iterator[_Passage]:
    for number, row in records.items():
        yield _Passage(number, "", record_document(row).content)


def _git_passages(view: GitView) -> Iterator[_Passage]:
    for repo, project in view.items():
        for path, file in project.waiting.items():
            for section in file.sections:
                yield _Passage(GitFileKey(repo, path), section.heading, section.text)


def _ranked(passages: list[_Passage], query: str) -> list[_Passage]:
    """Those that hold any of the query's words, the best by BM25 first. Word endings are ignored,
    as in the TurboPuffer index."""
    match = _match(query)
    if not match:
        return []
    with closing(sqlite3.connect(":memory:")) as words:
        _ = words.execute(
            "CREATE VIRTUAL TABLE passages USING fts5("
            + "text, content='', tokenize='porter unicode61 remove_diacritics 2')"
        )
        _ = words.executemany(
            "INSERT INTO passages (rowid, text) VALUES (?, ?)",
            ((number, passage.text) for number, passage in enumerate(passages)),
        )
        found = words.execute(
            "SELECT rowid FROM passages WHERE passages MATCH ? ORDER BY rank, rowid", (match,)
        )
        return [passages[number] for (number,) in _ROWS.validate_python(found.fetchall())]


def _match(query: str) -> str:
    """The query in FTS5's own syntax. Each word is quoted, so none of them can act as an operator,
    and "visitor's" loses its ending, or it would match only text that holds the "s" too."""
    asked = dict.fromkeys(
        _POSSESSIVE.sub("", term) for term in TERM.findall(without_filler(query) or query)
    )
    return " OR ".join(f'"{term}"' for term in asked)


def _git_hits(
    view: GitView, ranked: Iterable[_Passage], *, scores: Mapping[HitKey, float]
) -> Iterator[GitHit]:
    """One pointer for each file, to its best section."""
    seen = set[GitFileKey]()
    for key, heading, _ in ranked:
        if isinstance(key, int) or key in seen:
            continue
        seen.add(key)
        project = view[key.repo]
        if project.checkout is not None:
            pointer = GitPointer(
                repo=key.repo,
                path=key.path,
                heading=heading,
                title=project.waiting[key.path].title,
                git_sha=project.checkout.commit,
            )
            yield GitHit(pointer, scores[key], IndexState.CURRENT)
