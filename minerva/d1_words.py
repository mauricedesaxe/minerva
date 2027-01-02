"""Cloudflare D1 FTS5 word search adapter (`_word_notes`, `_word_fts`, `_word_places`).

`d1_store.put` and `d1_store.delete` keep `_word_meta`, `_word_fts`, and `_word_notes` up to date
atomically inside their write batches, so `search_words` is always read-only (zero `records` scans
and zero writes per search). `sync_words` provides CAS-guarded catch-up and compaction for
imported stores or high churn past `SPARE_DOCS`.

Aggregates posting-list term counts inside D1 SQL (`_word_places` `fts5vocab` joined to
`_word_notes` and `record_tags`) so posting-list scans run in D1 C++ (0 ms Worker CPU) and Python
scores only the matched notes with Minerva's exact `minerva.ranking.bm25()` and `fuse()`.

Zero dependency on SQLAlchemy, `greenlet`, `fcntl`, `turbopuffer`, or threads.
"""

import json
from collections.abc import Collection as Group
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import NamedTuple

from returns.result import Failure, Result, Success

from minerva.d1_protocol import (
    D1Database,
    D1PreparedStatement,
    D1Result,
    as_int,
    as_opt_str,
    as_str,
    d1_rows,
    d1_statement,
)
from minerva.filters import Scope, SearchFilters, scope
from minerva.metadata import NOTE_KINDS, PROJECT_TAG, GitKind, NoteKinds
from minerva.ranking import Corpus, bm25, fuse
from minerva.record_domain import effective_at
from minerva.word_tokens import SPARE_DOCS, query_phrases, record_content, tokens
from minerva.workspaces import SHARED

_GIT_COLLECTION = "git_file"
_WRITE_CHUNK = 50
_MAX_SYNC_RETRIES = 6

type _Phrases = list[tuple[str, ...]]

_SELECT_STALE_RECORDS = """
SELECT r.id, r.workspace, r.collection, r."key", r.title, r.text, r.data,
       r.author, r.occurred_at, r.own, r.version, r.created_at
FROM records r
LEFT JOIN _word_notes n ON n.id = r.id
WHERE r.deleted_at IS NULL
  AND r.collection IN (SELECT value FROM json_each(?))
  AND (n.id IS NULL OR n.version != r.version OR n.workspace != r.workspace)
ORDER BY r.id
"""
_SELECT_REMOVED_WORD_NOTES = """
SELECT n.id FROM _word_notes n
LEFT JOIN records r ON r.id = n.id
WHERE r.id IS NULL OR r.deleted_at IS NOT NULL
   OR r.collection NOT IN (SELECT value FROM json_each(?))
"""
_SELECT_META = "SELECT last_doc FROM _word_meta WHERE id = 1"
_SELECT_KEPT = "SELECT count(*) AS kept FROM _word_notes"
_CAS_WORD_META = """
UPDATE _word_meta SET last_doc = ? WHERE id = 1 AND last_doc = ? RETURNING last_doc
"""
_INSERT_FTS_GUARDED = "INSERT INTO _word_fts (rowid, text) SELECT ?, ? WHERE changes() = 1"
_UPSERT_WORD_NOTE_GUARDED = """
INSERT INTO _word_notes
    (id, doc, version, workspace, collection, "key", author, own, day, length)
SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE changes() = 1
ON CONFLICT (id) DO UPDATE SET
    doc = excluded.doc,
    version = excluded.version,
    workspace = excluded.workspace,
    collection = excluded.collection,
    "key" = excluded."key",
    author = excluded.author,
    own = excluded.own,
    day = excluded.day,
    length = excluded.length
"""
_DELETE_WORD_NOTES_GUARDED = """
DELETE FROM _word_notes WHERE id IN (SELECT value FROM json_each(?)) AND changes() = 1
"""
_DELETE_ALL_FTS_GUARDED = (
    "INSERT INTO _word_fts (_word_fts) SELECT 'delete-all' WHERE changes() = 1"
)
_CLEAR_WORD_NOTES_GUARDED = "DELETE FROM _word_notes WHERE changes() = 1"
_FINISH_REBUILD_META = "UPDATE _word_meta SET last_doc = ? WHERE id = 1 AND last_doc = -1"
_SELECT_ALL_LIVE = """
SELECT id, workspace, collection, "key", title, text, data,
       author, occurred_at, own, version, created_at
FROM records
WHERE deleted_at IS NULL AND collection IN (SELECT value FROM json_each(?))
ORDER BY id
"""
_SELECT_WORKSPACES = """
SELECT DISTINCT workspace FROM records
WHERE workspace IN (SELECT value FROM json_each(?))
"""
_SELECT_PROJECT_TAG = "SELECT record_id FROM record_tags WHERE tag = ? LIMIT 1"

_CORPUS_SQL = """
SELECT count(*) AS texts, coalesce(sum(n.length), 0) AS words
FROM _word_notes n
WHERE n.collection IN (SELECT value FROM json_each(?))
  AND (? IS NULL OR n.workspace IN (SELECT value FROM json_each(?)))
  AND (? IS NULL OR n.collection = ?)
  AND (? IS NULL OR n.author = ?)
  AND (? IS NULL OR n.own = ?)
  AND (? IS NULL OR n.day >= ?)
  AND (? IS NULL OR n.day < ?)
  AND (? IS NULL OR (
      SELECT count(DISTINCT rt.tag) FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ) = ?)
  AND (? IS NULL OR NOT EXISTS (
      SELECT 1 FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ))
"""
_SINGLE_TERMS_SQL = """
SELECT n.doc, n.id, n.version, n.length, n.workspace, n.collection, n."key",
       p.term, count(*) AS tf
FROM _word_places p
JOIN _word_notes n ON n.doc = p.doc
WHERE p.term IN (SELECT value FROM json_each(?))
  AND n.collection IN (SELECT value FROM json_each(?))
  AND (? IS NULL OR n.workspace IN (SELECT value FROM json_each(?)))
  AND (? IS NULL OR n.collection = ?)
  AND (? IS NULL OR n.author = ?)
  AND (? IS NULL OR n.own = ?)
  AND (? IS NULL OR n.day >= ?)
  AND (? IS NULL OR n.day < ?)
  AND (? IS NULL OR (
      SELECT count(DISTINCT rt.tag) FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ) = ?)
  AND (? IS NULL OR NOT EXISTS (
      SELECT 1 FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ))
GROUP BY n.doc, p.term
ORDER BY n.collection, n."key"
"""
_MULTI_PHRASE_SQL = """
SELECT n.doc, n.id, n.version, n.length, n.workspace, n.collection, n."key",
       count(*) AS tf
FROM (
    SELECT p.doc, p.offset - CAST(t.key AS INTEGER) AS start_off
    FROM json_each(?) t
    JOIN _word_places p ON p.term = t.value
    GROUP BY p.doc, start_off
    HAVING count(DISTINCT t.key) = ?
) m
JOIN _word_notes n ON n.doc = m.doc
WHERE n.collection IN (SELECT value FROM json_each(?))
  AND (? IS NULL OR n.workspace IN (SELECT value FROM json_each(?)))
  AND (? IS NULL OR n.collection = ?)
  AND (? IS NULL OR n.author = ?)
  AND (? IS NULL OR n.own = ?)
  AND (? IS NULL OR n.day >= ?)
  AND (? IS NULL OR n.day < ?)
  AND (? IS NULL OR (
      SELECT count(DISTINCT rt.tag) FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ) = ?)
  AND (? IS NULL OR NOT EXISTS (
      SELECT 1 FROM record_tags rt
      WHERE rt.record_id = n.id AND rt.tag IN (SELECT value FROM json_each(?))
  ))
GROUP BY n.doc
ORDER BY n.collection, n."key"
"""


class D1SearchProblem(StrEnum):
    UNKNOWN_PROJECT = "unknown_project"
    UNKNOWN_KIND = "unknown_kind"
    UNKNOWN_WORKSPACE = "unknown_workspace"
    NOT_SEARCHABLE = "not_searchable"


@dataclass(frozen=True)
class D1SearchFailure:
    code: D1SearchProblem
    message: str

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


@dataclass(frozen=True)
class D1Catalog:
    """What a Cloudflare D1 deployment lets word search read."""

    searchable: Group[str]
    kinds: NoteKinds = NOTE_KINDS
    projects: Group[str] = ()


@dataclass(frozen=True)
class D1RecordHit:
    record_id: int
    version: int
    score: float
    workspace: str


@dataclass(frozen=True)
class D1SearchAnswer:
    hits: tuple[D1RecordHit, ...]
    mode: str = "local"


class _MatchedNote(NamedTuple):
    doc: int
    id: int
    version: int
    length: int
    workspace: str
    collection: str
    key: str


async def sync_words(db: D1Database, *, searchable: Iterable[str]) -> int:
    """Catch up or compact `_word_notes` and `_word_fts` in `MINERVA_DB` with CAS-guarded batches.

    Each write batch compare-and-sets `_word_meta.last_doc` first and chains every FTS5 insert,
    `_word_notes` upsert, and removal behind `WHERE changes() = 1`, retrying on a lost race so
    concurrent syncs or saves can never duplicate an FTS5 rowid.
    """
    collections = sorted(set(searchable))
    if not collections:
        return 0
    collections_json = json.dumps(collections)
    total_applied = 0
    lost_races = 0

    while True:
        results = await db.batch(
            [
                d1_statement(db, _SELECT_STALE_RECORDS, collections_json),
                d1_statement(db, _SELECT_REMOVED_WORD_NOTES, collections_json),
                d1_statement(db, _SELECT_META),
                d1_statement(db, _SELECT_KEPT),
            ]
        )
        stale_rows = d1_rows(results[0])
        removed_ids = [as_int(r["id"]) for r in d1_rows(results[1])]
        if not stale_rows and not removed_ids:
            return total_applied

        meta_rows = d1_rows(results[2])
        last_doc = as_int(meta_rows[0]["last_doc"]) if meta_rows else 0
        kept = as_int(d1_rows(results[3])[0]["kept"])

        if last_doc + len(stale_rows) > 2 * kept + SPARE_DOCS:
            rebuilt = await _rebuild_words(
                db, collections_json=collections_json, expected_last_doc=last_doc
            )
            if rebuilt is not None:
                return total_applied + rebuilt
            lost_races += 1
            if lost_races >= _MAX_SYNC_RETRIES:
                raise RuntimeError("word index sync lost too many concurrent CAS races")
            continue

        chunk = stale_rows[:_WRITE_CHUNK]
        batch_removals = removed_ids if len(stale_rows) <= _WRITE_CHUNK else []
        won = await _apply_sync_chunk(
            db, chunk=chunk, removed_ids=batch_removals, expected_last_doc=last_doc
        )
        if won:
            lost_races = 0
            total_applied += len(chunk) + len(batch_removals)
            if len(stale_rows) <= _WRITE_CHUNK:
                return total_applied
        else:
            lost_races += 1
            if lost_races >= _MAX_SYNC_RETRIES:
                raise RuntimeError("word index sync lost too many concurrent CAS races")


async def _apply_sync_chunk(
    db: D1Database,
    *,
    chunk: Sequence[dict[str, object]],
    removed_ids: Sequence[int],
    expected_last_doc: int,
) -> bool:
    """Atomically CAS `_word_meta.last_doc`, insert `chunk` into `_word_fts` and `_word_notes`,
    and remove `removed_ids` in a single `db.batch([...])` call."""
    new_last_doc = expected_last_doc + len(chunk)
    stmts: list[D1PreparedStatement] = [
        d1_statement(db, _CAS_WORD_META, new_last_doc, expected_last_doc)
    ]
    if chunk:
        contents = [record_content(as_str(r["title"]), as_str(r["text"])) for r in chunk]
        lengths = [len(terms) for terms in tokens(contents)]
        for offset, (row, content, length) in enumerate(
            zip(chunk, contents, lengths, strict=True), start=1
        ):
            doc = expected_last_doc + offset
            author = (as_opt_str(row["author"]) or "").casefold().removeprefix("@")
            day = (
                effective_at(
                    as_str(row["data"]),
                    occurred_at=as_opt_str(row["occurred_at"]),
                    created_at=as_str(row["created_at"]),
                )
                .date()
                .isoformat()
            )
            stmts.append(d1_statement(db, _INSERT_FTS_GUARDED, doc, content))
            stmts.append(
                d1_statement(
                    db,
                    _UPSERT_WORD_NOTE_GUARDED,
                    as_int(row["id"]),
                    doc,
                    as_int(row["version"]),
                    as_str(row["workspace"]),
                    as_str(row["collection"]),
                    as_str(row["key"]),
                    author,
                    as_int(row["own"]),
                    day,
                    length,
                )
            )
    if removed_ids:
        stmts.append(d1_statement(db, _DELETE_WORD_NOTES_GUARDED, json.dumps(list(removed_ids))))

    results = await db.batch(stmts)
    return bool(d1_rows(results[0]))


async def _rebuild_words(
    db: D1Database, *, collections_json: str, expected_last_doc: int
) -> int | None:
    """Compact `_word_fts` and `_word_notes` atomically in one CAS-guarded batch.

    Returns `None` if a concurrent save or rebuild advanced `_word_meta.last_doc` first, leaving
    `_word_fts` and `_word_notes` completely untouched so the caller can retry cleanly.
    """
    results = await db.batch([d1_statement(db, _SELECT_ALL_LIVE, collections_json)])
    live_rows = d1_rows(results[0])
    contents = [record_content(as_str(r["title"]), as_str(r["text"])) for r in live_rows]
    lengths = [len(terms) for terms in tokens(contents)]

    stmts: list[D1PreparedStatement] = [
        d1_statement(db, _CAS_WORD_META, -1, expected_last_doc),
        d1_statement(db, _DELETE_ALL_FTS_GUARDED),
        d1_statement(db, _CLEAR_WORD_NOTES_GUARDED),
        d1_statement(db, _FINISH_REBUILD_META, len(live_rows)),
    ]
    for doc, (row, content, length) in enumerate(
        zip(live_rows, contents, lengths, strict=True), start=1
    ):
        author = (as_opt_str(row["author"]) or "").casefold().removeprefix("@")
        day = (
            effective_at(
                as_str(row["data"]),
                occurred_at=as_opt_str(row["occurred_at"]),
                created_at=as_str(row["created_at"]),
            )
            .date()
            .isoformat()
        )
        stmts.append(d1_statement(db, _INSERT_FTS_GUARDED, doc, content))
        stmts.append(
            d1_statement(
                db,
                _UPSERT_WORD_NOTE_GUARDED,
                as_int(row["id"]),
                doc,
                as_int(row["version"]),
                as_str(row["workspace"]),
                as_str(row["collection"]),
                as_str(row["key"]),
                author,
                as_int(row["own"]),
                day,
                length,
            )
        )
    written = await db.batch(stmts)
    if not d1_rows(written[0]):
        return None
    return len(live_rows)


async def _check_refusal(
    db: D1Database, catalog: D1Catalog, *, filters: SearchFilters
) -> D1SearchFailure | None:
    workspaces = sorted(set(filters.workspaces or ()) - {SHARED})
    if workspaces:
        results = await db.batch([d1_statement(db, _SELECT_WORKSPACES, json.dumps(workspaces))])
        present = {as_str(r["workspace"]) for r in d1_rows(results[0])}
        for workspace in workspaces:
            if workspace not in present:
                return D1SearchFailure(
                    D1SearchProblem.UNKNOWN_WORKSPACE,
                    f"No record or Git project is in {workspace!r}.",
                )
    collection = filters.collection
    if collection not in (None, _GIT_COLLECTION, *catalog.searchable):
        return D1SearchFailure(
            D1SearchProblem.NOT_SEARCHABLE, f"{collection!r} is not a searchable collection."
        )
    if filters.kind is not None and filters.kind not in {*catalog.kinds.names, *GitKind}:
        return D1SearchFailure(D1SearchProblem.UNKNOWN_KIND, f"There is no kind {filters.kind!r}.")
    project = filters.project
    if project is not None and project not in catalog.projects:
        tag = f"{PROJECT_TAG}{project}"
        results = await db.batch([d1_statement(db, _SELECT_PROJECT_TAG, tag)])
        if not d1_rows(results[0]):
            return D1SearchFailure(
                D1SearchProblem.UNKNOWN_PROJECT, f"No note or Git project is named {project!r}."
            )
    return None


def _filter_params(wanted: Scope, *, searchable: Group[str]) -> tuple[object, ...]:
    """Fixed 18-parameter tuple matching the static `WHERE` clause in `_CORPUS_SQL`,
    `_SINGLE_TERMS_SQL`, and `_MULTI_PHRASE_SQL`."""
    asked = wanted.filters
    ws_json = None if asked.workspaces is None else json.dumps(sorted(asked.workspaces))
    own_val = None if asked.own is None else int(asked.own)
    since_iso = None if asked.since is None else asked.since.isoformat()
    until_iso = None if asked.until is None else asked.until.isoformat()
    req_tags = sorted(set(wanted.required))
    req_json = json.dumps(req_tags) if req_tags else None
    exc_tags = sorted(set(wanted.excluded))
    exc_json = json.dumps(exc_tags) if exc_tags else None
    return (
        json.dumps(sorted(searchable)),
        ws_json,
        ws_json,
        asked.collection,
        asked.collection,
        wanted.author,
        wanted.author,
        own_val,
        own_val,
        since_iso,
        since_iso,
        until_iso,
        until_iso,
        req_json,
        req_json,
        len(req_tags),
        exc_json,
        exc_json,
    )


async def search_words(
    db: D1Database,
    *,
    catalog: D1Catalog,
    text: str,
    top_k: int,
    filters: SearchFilters | None = None,
) -> Result[D1SearchAnswer, D1SearchFailure]:
    """Read-only word search in `MINERVA_DB` with SQL-side `fts5vocab` aggregation and exact BM25
    parity with `local_search.search_local`.

    Never writes and never scans `records`: `d1_store.put` and `d1_store.delete` maintain `_word_*`
    atomically on every write, and `sync_words` handles explicit maintenance or post-import catch-up."""
    wanted = scope(SearchFilters() if filters is None else filters, catalog.kinds)
    refused = await _check_refusal(db, catalog, filters=wanted.filters)
    if refused is not None:
        return Failure(refused)

    phrases = query_phrases(text)
    if not phrases:
        return Success(D1SearchAnswer(hits=()))

    stmts, single_idx, multi_indices = _build_search_batch(
        db, phrases=phrases, wanted=wanted, searchable=catalog.searchable
    )
    results = await db.batch(stmts)
    hits = _rank_search_results(
        results, phrases=phrases, single_idx=single_idx, multi_indices=multi_indices
    )
    return Success(D1SearchAnswer(hits=tuple(hits[:top_k])))


def _build_search_batch(
    db: D1Database,
    *,
    phrases: _Phrases,
    wanted: Scope,
    searchable: Group[str],
) -> tuple[list[D1PreparedStatement], int | None, list[tuple[tuple[str, ...], int]]]:
    params = _filter_params(wanted, searchable=searchable)
    single_terms = list(dict.fromkeys(phrase[0] for phrase in phrases if len(phrase) == 1))
    multi_phrases = list(dict.fromkeys(phrase for phrase in phrases if len(phrase) > 1))

    stmts: list[D1PreparedStatement] = [d1_statement(db, _CORPUS_SQL, *params)]
    single_idx: int | None = None
    if single_terms:
        single_idx = len(stmts)
        stmts.append(d1_statement(db, _SINGLE_TERMS_SQL, json.dumps(single_terms), *params))

    multi_indices: list[tuple[tuple[str, ...], int]] = []
    for phrase in multi_phrases:
        multi_indices.append((phrase, len(stmts)))
        stmts.append(
            d1_statement(db, _MULTI_PHRASE_SQL, json.dumps(list(phrase)), len(phrase), *params)
        )
    return stmts, single_idx, multi_indices


def _rank_search_results(
    results: Sequence[D1Result],
    *,
    phrases: _Phrases,
    single_idx: int | None,
    multi_indices: Sequence[tuple[tuple[str, ...], int]],
) -> list[D1RecordHit]:
    corpus_row = d1_rows(results[0])[0]
    corpus = Corpus(as_int(corpus_row["texts"]), as_int(corpus_row["words"]))

    matched_by_doc: dict[int, _MatchedNote] = {}
    counts_by_phrase: dict[tuple[str, ...], dict[int, int]] = {phrase: {} for phrase in phrases}

    if single_idx is not None:
        for row in d1_rows(results[single_idx]):
            doc = as_int(row["doc"])
            if doc not in matched_by_doc:
                matched_by_doc[doc] = _row_to_matched(row)
            counts_by_phrase[(as_str(row["term"]),)][doc] = as_int(row["tf"])

    for phrase, idx in multi_indices:
        for row in d1_rows(results[idx]):
            doc = as_int(row["doc"])
            if doc not in matched_by_doc:
                matched_by_doc[doc] = _row_to_matched(row)
            counts_by_phrase[phrase][doc] = as_int(row["tf"])

    if not matched_by_doc:
        return []

    ordered_notes = sorted(
        matched_by_doc.values(), key=lambda note: (note.collection, note.key, note.id)
    )
    lengths = {note.doc: note.length for note in ordered_notes}
    phrase_counts = [counts_by_phrase[phrase] for phrase in phrases]
    raw_scores = bm25(phrase_counts, lengths=lengths, corpus=corpus)
    ranked_notes = sorted(ordered_notes, key=lambda note: raw_scores[note.doc], reverse=True)
    rrf_scores = fuse([[note.id for note in ranked_notes]])
    return [
        D1RecordHit(
            record_id=note.id,
            version=note.version,
            score=rrf_scores[note.id],
            workspace=note.workspace,
        )
        for note in ranked_notes
    ]


def _row_to_matched(row: dict[str, object]) -> _MatchedNote:
    return _MatchedNote(
        doc=as_int(row["doc"]),
        id=as_int(row["id"]),
        version=as_int(row["version"]),
        length=as_int(row["length"]),
        workspace=as_str(row["workspace"]),
        collection=as_str(row["collection"]),
        key=as_str(row["key"]),
    )
