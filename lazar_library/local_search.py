"""Search by word on this computer, with no account.

Notes and Git files are read from their saved word indexes, `word_index` and `git_words`, which are
brought up to date first. Both are ranked together by BM25 over the texts that pass the filters, so
a hidden or filtered text never weighs on the order of the others.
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
from lazar_library.git_files import CheckoutUnavailable
from lazar_library.git_index import GitPointer
from lazar_library.git_search import GitFileKey, IndexState
from lazar_library.git_words import GitMatches, GitSection, match_git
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
from lazar_library.word_index import ask_notes, occurrences, tokens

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
    workspace: str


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


def search_local(
    session: Session,
    *,
    catalog: Catalog,
    text: str,
    top_k: int,
    filters: SearchFilters | None = None,
) -> Result[Answer, SearchFailure]:
    """Every hit is `current` and nothing waits: the word indexes are brought up to date first."""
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
    git = match_git(session, catalog.git, wanted=wanted, phrases=phrases)
    ranked = _ranked(notes, git)
    scores = fuse([[key if isinstance(key, int) else key.key for key in ranked]])
    versions = {note.id: note.version for note in notes.matched}
    numbers = (
        versions
        if catalog.repeats is no_repeats
        else without_repeats(catalog, notes.records, scores=scores)
    )
    workspaces = {note.id: note.workspace for note in notes.matched}
    hits: list[RecordHit | GitHit] = [
        RecordHit(
            number, versions[number], scores[number], None, IndexState.CURRENT, workspaces[number]
        )
        for number in numbers
    ]
    hits.extend(_git_hits(git, ranked, scores=scores))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return Success(
        Answer(
            mode=SearchMode.LOCAL,
            hits=tuple(hits[:top_k]),
            records=_NOTHING_WAITS,
            git={
                name: GitSearched(None, project.reason, _NOTHING_WAITS)
                if isinstance(project, CheckoutUnavailable)
                else GitSearched(project, None, _NOTHING_WAITS)
                for name, project in git.projects.items()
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
AND (:workspaces IS NULL OR workspace IN (SELECT value FROM json_each(:workspaces)))
AND (:collection IS NULL OR collection = :collection)
AND (:author IS NULL OR author = :author)
AND (:own IS NULL OR own = :own)
AND (:since IS NULL OR day >= :since)
AND (:until IS NULL OR day < :until)
AND (:required IS NULL OR id IN (SELECT value FROM json_each(:required)))
AND (:excluded IS NULL OR id NOT IN (SELECT value FROM json_each(:excluded)))
"""
"""`filters.accepts` for the index's notes. The two must agree. The corpus BM25 weighs a word
against is counted with the same conditions, so a note outside the asked workspaces never changes
another's score."""
_CORPUS_OF_PASSING = " ".join(
    ("SELECT count(*), coalesce(sum(length), 0) FROM notes WHERE", _PASSING)
)
_PASSING_AMONG = " ".join(
    (
        "SELECT doc, id, version, length, workspace FROM notes",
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
        "workspaces": None if asked.workspaces is None else json.dumps(sorted(asked.workspaces)),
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


def _ranked(notes: _Notes, git: GitMatches) -> list[int | GitSection]:
    """The ids and sections that hold any of the words, the best first. A section's doc counts down
    from zero here, so none is taken for a note's."""
    lengths = {note.doc: note.length for note in notes.matched}
    lengths |= {-section.doc: section.length for section in git.matched}
    counts = [
        in_notes | {-doc: count for doc, count in in_git.items()}
        for in_notes, in_git in zip(notes.counts, git.counts, strict=True)
    ]
    corpus = Corpus(notes.corpus.texts + git.corpus.texts, notes.corpus.words + git.corpus.words)
    scores = bm25(counts, lengths=lengths, corpus=corpus)
    places: list[tuple[int, int | GitSection]] = [
        *((note.doc, note.id) for note in notes.matched),
        *((-section.doc, section) for section in git.matched),
    ]
    places.sort(key=lambda place: scores[place[0]], reverse=True)
    return [found for _, found in places]


def _git_hits(
    git: GitMatches, ranked: Iterable[int | GitSection], *, scores: Mapping[HitKey, float]
) -> Iterator[GitHit]:
    """One pointer for each file, to its best section."""
    seen = set[GitFileKey]()
    for found in ranked:
        if isinstance(found, int) or found.key in seen:
            continue
        key = found.key
        seen.add(key)
        commit = git.projects[key.repo]
        if not isinstance(commit, CheckoutUnavailable):
            pointer = GitPointer(
                repo=key.repo,
                path=key.path,
                heading=found.heading,
                title=found.title,
                git_sha=commit,
            )
            yield GitHit(pointer, scores[key], IndexState.CURRENT)
