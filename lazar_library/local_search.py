"""Search by word on this computer, with no account.

Notes are read from the saved word index, `word_index`, which is brought up to date first. Git
files are read as they are now. Both are ranked together by BM25 over the texts that pass the
filters, so a hidden or filtered note never weighs on the order of the others.
"""

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from itertools import batched
from typing import NamedTuple

from pydantic import TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lazar_library.filters import Scope, SearchFilters, scope
from lazar_library.git_index import GitPointer
from lazar_library.git_search import GitFileKey, GitView, IndexState, view_git_unindexed
from lazar_library.ranking import TERM, Corpus, bm25, fuse, without_filler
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
    no_repeats,
    refusal,
    without_repeats,
)
from lazar_library.store_records_models import Record, RecordTag
from lazar_library.word_index import add_texts, ask_notes, occurrences, tokens, words_in_memory

_POSSESSIVE = re.compile(r"['\u2019]s$", re.IGNORECASE)
_NOTHING_WAITS = Waiting(0, ())
_IDS_PER_STATEMENT = 500

type _Phrases = list[tuple[str, ...]]


class _Matched(NamedTuple):
    """A note that passes the filters and holds one of the words."""

    doc: int
    id: int
    version: int
    length: int


_MATCHED = TypeAdapter(list[_Matched])
_CORPUS = TypeAdapter(Corpus)


class _Notes(NamedTuple):
    matched: list[_Matched]
    """By collection and key, which decides between equal scores."""
    counts: list[dict[int, int]]
    """For each phrase, how often each matched doc holds it."""
    corpus: Corpus
    """Every note that passes the filters, matched or not."""
    records: dict[int, Record]
    """The matched ones, read only for a host that names repeats."""


class _Passage(NamedTuple):
    key: GitFileKey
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
    """Every hit is `current` and nothing waits: the word index is brought up to date first."""
    wanted = scope(SearchFilters() if filters is None else filters, catalog.kinds)
    refused = refusal(session, catalog, filters=wanted.filters)
    if refused is not None:
        return Failure(refused)
    phrases = _phrases(text)
    notes = ask_notes(
        session,
        catalog.searchable,
        ask=lambda index: _matching(
            index, session, phrases=phrases, wanted=wanted, catalog=catalog
        ),
    )
    view = view_git_unindexed(catalog.git, wanted=wanted)
    ranked = _ranked(notes, list(_git_passages(view)), phrases=phrases)
    scores = fuse([[key if isinstance(key, int) else key.key for key in ranked]])
    versions = {note.id: note.version for note in notes.matched}
    numbers = (
        versions
        if catalog.repeats is no_repeats
        else without_repeats(catalog, notes.records, scores=scores)
    )
    hits: list[RecordHit | GitHit] = [
        RecordHit(number, versions[number], scores[number], None, IndexState.CURRENT)
        for number in numbers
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


def _phrases(query: str) -> _Phrases:
    """The query's words as the index holds them. One such as "O'Brien" is two words side by side,
    and "visitor's" loses its ending, or it would match only text that holds the "s" too."""
    asked = dict.fromkeys(
        _POSSESSIVE.sub("", term) for term in TERM.findall(without_filler(query) or query)
    )
    return [phrase for phrase in tokens(list(asked)) if phrase]


def _matching(
    index: sqlite3.Connection,
    session: Session,
    *,
    phrases: _Phrases,
    wanted: Scope,
    catalog: Catalog,
) -> _Notes:
    asked = _asked(session, wanted, catalog=catalog)
    corpus = index.execute(_CORPUS_OF_PASSING, asked).fetchone()
    found = {phrase: occurrences(index, phrase) for phrase in dict.fromkeys(phrases)}
    docs = json.dumps(list(set[int]().union(*found.values())))
    rows = index.execute(_PASSING_AMONG, {**asked, "docs": docs})
    matched = _MATCHED.validate_python(rows.fetchall())
    kept = {note.doc for note in matched}
    narrowed = {
        phrase: {doc: count for doc, count in held.items() if doc in kept}
        for phrase, held in found.items()
    }
    records = {} if catalog.repeats is no_repeats else _records(session, matched)
    return _Notes(
        matched,
        [narrowed[phrase] for phrase in phrases],
        _CORPUS.validate_python(corpus),
        records,
    )


def _records(session: Session, matched: list[_Matched]) -> dict[int, Record]:
    rows = {
        row.id: row
        for some in batched(matched, _IDS_PER_STATEMENT)
        for row in session.scalars(
            select(Record)
            .where(Record.id.in_([note.id for note in some]))
            .execution_options(populate_existing=True)
        )
    }
    return {note.id: rows[note.id] for note in matched}


_PASSING = """
collection IN (SELECT value FROM json_each(:searchable))
AND (:collection IS NULL OR collection = :collection)
AND (:author IS NULL OR author = :author)
AND (:own IS NULL OR own = :own)
AND (:since IS NULL OR day >= :since)
AND (:until IS NULL OR day < :until)
AND (:required IS NULL OR id IN (SELECT value FROM json_each(:required)))
AND (:excluded IS NULL OR id NOT IN (SELECT value FROM json_each(:excluded)))
"""
"""`filters.accepts` for the index's notes. The two must agree."""
_CORPUS_OF_PASSING = " ".join(
    ("SELECT count(*), coalesce(sum(length), 0) FROM notes WHERE", _PASSING)
)
_PASSING_AMONG = " ".join(
    (
        "SELECT doc, id, version, length FROM notes",
        "WHERE doc IN (SELECT value FROM json_each(:docs)) AND",
        _PASSING,
        "ORDER BY collection, key",
    )
)


def _asked(session: Session, wanted: Scope, *, catalog: Catalog) -> dict[str, str | int | None]:
    """The values `_PASSING` names, None for what was not asked.

    Tags are read from the store, because a host may change them without a new version."""
    asked = wanted.filters
    return {
        "searchable": json.dumps(sorted(catalog.searchable)),
        "collection": asked.collection,
        "author": wanted.author,
        "own": asked.own,
        "since": None if asked.since is None else asked.since.isoformat(),
        "until": None if asked.until is None else asked.until.isoformat(),
        "required": _tagged(session, wanted.required, every=True),
        "excluded": _tagged(session, wanted.excluded, every=False),
    }


def _tagged(session: Session, tags: Iterable[str], *, every: bool) -> str | None:
    """The ids that hold every one of these tags, or any of them, as a JSON list."""
    names = set(tags)
    if not names:
        return None
    ids = (
        select(RecordTag.record_id)
        .where(RecordTag.tag.in_(names))
        .group_by(RecordTag.record_id)
        .having(func.count() >= (len(names) if every else 1))
        .subquery()
    )
    listed: str = session.scalars(select(func.json_group_array(ids.c.record_id))).one()
    return listed


def _git_passages(view: GitView) -> Iterator[_Passage]:
    for repo, project in view.items():
        for path, file in project.waiting.items():
            for section in file.sections:
                yield _Passage(GitFileKey(repo, path), section.heading, section.text)


def _ranked(notes: _Notes, passages: list[_Passage], *, phrases: _Phrases) -> list[int | _Passage]:
    """The ids and passages that hold any of the words, the best first."""
    lengths = {note.doc: note.length for note in notes.matched}
    counts, corpus = notes.counts, notes.corpus
    if passages:
        sizes, held = _words_of(passages, phrases)
        lengths |= sizes
        counts = [in_notes | in_git for in_notes, in_git in zip(counts, held, strict=True)]
        corpus = Corpus(corpus.texts + len(sizes), corpus.words + sum(sizes.values()))
    scores = bm25(counts, lengths=lengths, corpus=corpus)
    places: list[tuple[int, int | _Passage]] = [
        *((note.doc, note.id) for note in notes.matched),
        *((-doc, passage) for doc, passage in enumerate(passages, start=1) if -doc in scores),
    ]
    places.sort(key=lambda place: scores[place[0]], reverse=True)
    return [found for _, found in places]


def _words_of(
    passages: list[_Passage], phrases: _Phrases
) -> tuple[dict[int, int], list[dict[int, int]]]:
    """Each passage's length, and for each phrase how often each passage holds it. The first passage
    is -1, the next one -2, so none is taken for a note's doc."""
    with words_in_memory() as index:
        sizes = add_texts(index, [passage.text for passage in passages], after=0)
        held = {phrase: occurrences(index, phrase) for phrase in dict.fromkeys(phrases)}
    return (
        {-doc: length for doc, length in sizes.items()},
        [{-doc: count for doc, count in held[phrase].items()} for phrase in phrases],
    )


def _git_hits(
    view: GitView, ranked: Iterable[int | _Passage], *, scores: Mapping[HitKey, float]
) -> Iterator[GitHit]:
    """One pointer for each file, to its best section."""
    seen = set[GitFileKey]()
    for found in ranked:
        if isinstance(found, int) or found.key in seen:
            continue
        key = found.key
        seen.add(key)
        project = view[key.repo]
        if project.checkout is not None:
            pointer = GitPointer(
                repo=key.repo,
                path=key.path,
                heading=found.heading,
                title=project.waiting[key.path].title,
                git_sha=project.checkout.commit,
            )
            yield GitHit(pointer, scores[key], IndexState.CURRENT)
