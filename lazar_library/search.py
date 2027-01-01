"""Search stored records and declared Git files together, and say how far the answer can be trusted.

The index finds candidates; the store and Git decide what is returned. A record edited since it
was indexed comes back as it is now, marked `stale`. One the index has never held is matched by its
words. What matches neither way is counted and named, so nothing goes missing unsaid.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Collection as Group
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial

from returns.result import Failure, Result, Success
from sqlalchemy import Integer, Select, select
from sqlalchemy.orm import Session
from turbopuffer import NotFoundError, TurbopufferError
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import NamespaceMultiQueryResponse
from turbopuffer.types.row import Row

from lazar_library.chunks import sections
from lazar_library.dates import effective_at
from lazar_library.documents import DocId
from lazar_library.filters import Scope, SearchFilters, accepts, index_filter, scope
from lazar_library.git_files import GitHome
from lazar_library.git_index import GIT_COLLECTION, GIT_ID, GitPointer, GitRow, git_row
from lazar_library.git_search import (
    GitFileKey,
    GitView,
    IndexState,
    asked_projects,
    by_words,
    resolve,
    unmatched,
    view_git,
)
from lazar_library.index import pending_records
from lazar_library.metadata import NOTE_KINDS, PROJECT_TAG, GitKind, NoteKinds
from lazar_library.namespace import ContentNamespace, Kind, Namespaces
from lazar_library.ranking import fuse, lift, shared_words, without_filler
from lazar_library.store_records_models import Record, RecordTag
from lazar_library.store_types import listed
from lazar_library.workspaces import SHARED

_RECORD_ID = "record:"
MAX_HITS = 50
"""The most hits a caller may ask for; the command line and the server refuse more."""
_CANDIDATES_PER_HIT = 4
"""Rows asked for per hit wanted: chunks of one item collapse, and some no longer qualify."""
_ROWS_PER_LIST = MAX_HITS * _CANDIDATES_PER_HIT
"""Every search asks each list for the rows the largest one needs. Asking for fewer cut a list
short where one file's sections filled it, so the same question ranked differently for five hits
than for thirty, and the first five hits were not the first five of thirty."""
_PARALLEL_QUERIES = 8
"""Namespaces asked at once. A search asks one per workspace and per Git project it may read."""


class SearchMode(StrEnum):
    """Which search ran."""

    SEMANTIC = "semantic"
    """By meaning and by word, in the index."""
    KEYWORD = "keyword"
    """By word, in the index."""
    LOCAL = "local"
    """By word, on this computer, with `local_search`."""


class SearchProblem(StrEnum):
    INDEX_MISSING = "index_missing"
    INDEX_UNREACHABLE = "index_unreachable"
    INDEX_UNCONFIGURED = "index_unconfigured"
    BAD_RESPONSE = "bad_response"
    QUERY_NOT_EMBEDDED = "query_not_embedded"
    QUERY_OVER_CAP = "query_over_cap"
    UNKNOWN_PROJECT = "unknown_project"
    UNKNOWN_KIND = "unknown_kind"
    UNKNOWN_WORKSPACE = "unknown_workspace"
    NOT_SEARCHABLE = "not_searchable"


@dataclass(frozen=True)
class SearchFailure:
    """Why there is no answer. An empty list of hits always means a search that ran."""

    code: SearchProblem
    message: str

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def no_repeats(_: Sequence[Record]) -> Mapping[int, int]:
    return {}


@dataclass(frozen=True)
class Catalog:
    """What a host lets the library search."""

    searchable: Group[str]
    git: GitHome
    kinds: NoteKinds = NOTE_KINDS
    repeats: Callable[[Sequence[Record]], Mapping[int, int]] = no_repeats
    """Among these records, each one that only repeats another, and that other one's id."""
    projects: Group[str] = ()
    """The projects the host registered, known before any note names them."""


@dataclass(frozen=True)
class RecordHit:
    record_id: int
    version: int
    score: float
    section: str | None
    state: IndexState
    workspace: str


@dataclass(frozen=True)
class GitHit:
    pointer: GitPointer
    score: float
    state: IndexState


@dataclass(frozen=True)
class Waiting:
    """Items that pass the filters but wait for the index. `unmatched` ones may still be relevant:
    their words did not match, and no index could be asked about their meaning."""

    total: int
    unmatched: tuple[str, ...]


@dataclass(frozen=True)
class GitSearched:
    commit: str | None
    unavailable: str | None
    waiting: Waiting


@dataclass(frozen=True)
class Answer:
    mode: SearchMode
    hits: tuple[RecordHit | GitHit, ...]
    records: Waiting
    git: dict[str, GitSearched]


type HitKey = int | GitFileKey


@dataclass
class _Found:
    """The index's rows, by what they belong to, in each leg's order."""

    legs: list[list[HitKey]] = field(default_factory=list["list[HitKey]"])
    chunks: dict[int, int] = field(default_factory=dict[int, int])
    """The best chunk of each record the vector leg found."""
    git: dict[GitFileKey, list[GitRow]] = field(default_factory=dict["GitFileKey", list[GitRow]])


def search(
    session: Session,
    namespaces: Namespaces,
    *,
    catalog: Catalog,
    text: str,
    top_k: int,
    vector: list[float] | None = None,
    filters: SearchFilters | None = None,
) -> Result[Answer, SearchFailure]:
    """Keyword search alone, or fused with a vector search when `vector` is given.

    It asks the namespace of each workspace and Git project the filters let it read, all at once,
    and ranks their rows together. Filler words match nothing, except in a keyword search that holds
    no other word. With a vector, such a query is ranked by meaning alone. A Git file is a project's
    own settled text, so it is lifted above notes that match about as well.
    """
    wanted = scope(SearchFilters() if filters is None else filters, catalog.kinds)
    refused = refusal(session, catalog, filters=wanted.filters)
    if refused is not None:
        return Failure(refused)
    words = without_filler(text)
    if not words and vector is None:
        words = text
    children: list[tuple[Kind, str]] = [
        *(("workspace", name) for name in searched_workspaces(session, wanted)),
        *(("git", project.name) for project in asked_projects(catalog.git, wanted)),
    ]
    too_long = namespaces.too_long(children)
    if too_long is not None:
        return Failure(SearchFailure(SearchProblem.INDEX_UNCONFIGURED, too_long))
    readable = [namespaces.child(kind, name) for kind, name in children]
    asked = _ask(
        readable,
        words=words,
        width=max(top_k * _CANDIDATES_PER_HIT, _ROWS_PER_LIST),
        vector=vector,
        wanted=wanted,
    ).lash(partial(_built_elsewhere, namespaces))
    if isinstance(asked, Failure):
        return asked
    viewed = view_git(namespaces, catalog.git, wanted=wanted)
    if isinstance(viewed, Failure):
        return Failure(SearchFailure(SearchProblem.INDEX_UNREACHABLE, viewed.failure().reason))
    return Success(
        _answer(
            session,
            catalog,
            found=asked.unwrap(),
            view=viewed.unwrap(),
            words=words,
            wanted=wanted,
            top_k=top_k,
            mode=SearchMode.KEYWORD if vector is None else SearchMode.SEMANTIC,
        )
    )


def searched_workspaces(session: Session, wanted: Scope) -> list[str]:
    """The workspaces asked for, or every one a record is in."""
    asked = wanted.filters.workspaces
    if asked is not None:
        return sorted(set(asked))
    return list(session.scalars(select(Record.workspace).distinct().order_by(Record.workspace)))


def refusal(session: Session, catalog: Catalog, *, filters: SearchFilters) -> SearchFailure | None:
    unknown = _unknown_workspace(session, catalog, filters=filters)
    if unknown is not None:
        return SearchFailure(
            SearchProblem.UNKNOWN_WORKSPACE, f"No record or Git project is in {unknown!r}."
        )
    collection, project = filters.collection, filters.project
    if collection not in (None, GIT_COLLECTION, *catalog.searchable):
        return SearchFailure(
            SearchProblem.NOT_SEARCHABLE, f"{collection!r} is not a searchable collection."
        )
    if filters.kind is not None and filters.kind not in {*catalog.kinds.names, *GitKind}:
        return SearchFailure(SearchProblem.UNKNOWN_KIND, f"There is no kind {filters.kind!r}.")
    if project is None or project in {
        *catalog.projects,
        *(item.name for item in catalog.git.projects),
    }:
        return None
    tag = f"{PROJECT_TAG}{project}"
    if session.scalar(select(RecordTag.record_id).where(RecordTag.tag == tag).limit(1)) is None:
        return SearchFailure(
            SearchProblem.UNKNOWN_PROJECT, f"No note or Git project is named {project!r}."
        )
    return None


def _unknown_workspace(session: Session, catalog: Catalog, *, filters: SearchFilters) -> str | None:
    """A workspace no record and no Git project is in, which is most likely mistyped."""
    named = {project for item in catalog.git.projects for project in item.workspaces}
    for workspace in sorted(set(filters.workspaces or ())):
        if workspace == SHARED or workspace in named:
            continue
        held = select(Record.id).where(Record.workspace == workspace).limit(1)
        if session.scalar(held) is None:
            return workspace
    return None


type _Asked = NamespaceMultiQueryResponse | NotFoundError | TurbopufferError


def _ask(
    namespaces: Sequence[ContentNamespace],
    *,
    words: str,
    width: int,
    vector: list[float] | None,
    wanted: Scope,
) -> Result[_Found, SearchFailure]:
    """One batch of queries per namespace, sent together. A namespace nothing was indexed to yet
    holds no rows, but when none of them exists the index as a whole does not."""
    ranks: list[tuple[str, str, list[float]] | tuple[str, str, str]] = []
    if vector is not None:
        ranks.append(("vector", "ANN", vector))
    if words:
        ranks.append(("content", "BM25", words))
    queries = [_query(rank, width=width, wanted=wanted) for rank in ranks]
    answers = _ask_each(namespaces, queries=queries)
    found = _Found()
    for response in answers:
        if isinstance(response, NotFoundError):
            continue
        if isinstance(response, TurbopufferError):
            return Failure(
                SearchFailure(
                    SearchProblem.INDEX_UNREACHABLE, f"TurboPuffer query failed: {response}"
                )
            )
        if len(response.results) != len(queries):
            return Failure(
                SearchFailure(
                    SearchProblem.BAD_RESPONSE, "TurboPuffer returned an unexpected result count."
                )
            )
        for (attribute, *_), result in zip(ranks, response.results, strict=True):
            _collect(found, result.rows or [], by_vector=attribute == "vector")
    if all(isinstance(response, NotFoundError) for response in answers):
        return Failure(
            SearchFailure(
                SearchProblem.INDEX_MISSING,
                "The search index does not exist yet. Index the store first.",
            )
        )
    return Success(found)


def _built_elsewhere(
    namespaces: Namespaces, failure: SearchFailure
) -> Result[_Found, SearchFailure]:
    """None of the asked namespaces exists, as for a workspace nothing was indexed to yet. When
    another of the library's does, the index exists and holds nothing of theirs, so what waits for
    it is still named. Only the namespaces' names are read, never what another workspace holds."""
    if failure.code is not SearchProblem.INDEX_MISSING:
        return Failure(failure)
    try:
        built = bool(namespaces.children("workspace") or namespaces.children("git"))
    except TurbopufferError as error:
        reason = f"TurboPuffer listing failed: {error}"
        return Failure(SearchFailure(SearchProblem.INDEX_UNREACHABLE, reason))
    return Success(_Found()) if built else Failure(failure)


def _ask_each(namespaces: Sequence[ContentNamespace], *, queries: list[Query]) -> list[_Asked]:
    """Each namespace's answer or failure, in their order."""

    def ask(namespace: ContentNamespace) -> _Asked:
        try:
            return namespace.multi_query(queries=queries)
        except (NotFoundError, TurbopufferError) as error:
            return error

    with ThreadPoolExecutor(max_workers=_PARALLEL_QUERIES) as pool:
        return list(pool.map(ask, namespaces))


def _query(rank: object, *, width: int, wanted: Scope) -> Query:
    """`exclude_attributes`, because TurboPuffer refuses to include a name no row has carried yet,
    as before the first Git row."""
    query: Query = {
        "rank_by": rank,
        "top_k": width,
        "exclude_attributes": ["vector", "content"],
        "filters": index_filter(wanted),
    }
    return query


def _collect(found: _Found, rows: Sequence[Row], *, by_vector: bool) -> None:
    leg: list[HitKey] = []
    for row in rows:
        if str(row.id).startswith(GIT_ID):
            parsed = git_row(row)
            if parsed is not None:
                key = GitFileKey(parsed.repo, parsed.path)
                found.git.setdefault(key, []).append(parsed)
                leg.append(key)
            continue
        attributes = row.model_extra or {}
        parent = str(attributes.get("parent") or row.id)
        number = parent.removeprefix(_RECORD_ID)
        if parent.startswith(_RECORD_ID) and number.isdigit():
            chunk = attributes.get("chunk")
            if by_vector:
                _ = found.chunks.setdefault(int(number), chunk if isinstance(chunk, int) else 0)
            leg.append(int(number))
    found.legs.append(leg)


def _answer(
    session: Session,
    catalog: Catalog,
    *,
    found: _Found,
    view: GitView,
    words: str,
    wanted: Scope,
    top_k: int,
    mode: SearchMode,
) -> Answer:
    waiting = accepted(session, pending_records(catalog.searchable), wanted=wanted)
    by_text = {
        row.id: shared
        for row in waiting.values()
        if (shared := shared_words(words, f"{row.title}\n{row.text}"))
    }
    files = by_words(view, words)
    local: list[tuple[HitKey, int]] = [*by_text.items(), *files]
    legs = [*found.legs, [key for key, _ in sorted(local, key=lambda item: item[1], reverse=True)]]
    named = {key for leg in legs for key in leg if isinstance(key, int)}
    records = accepted(
        session,
        select(Record).where(
            Record.id.in_(listed(named, Integer())), Record.collection.in_(catalog.searchable)
        ),
        wanted=wanted,
    )
    # A row the store refuses, such as one of a note moved out of the asked workspaces, leaves
    # every leg before fusion, so it never lowers the rank of a row below it.
    fused = fuse(
        [[key for key in leg if not isinstance(key, int) or key in records] for leg in legs]
    )
    # The lift is weighed by the ways the index ranked, by meaning and by words, not by the
    # namespaces asked: each namespace adds legs, and a workspace that matched nothing would
    # otherwise raise every Git file over the notes it passed.
    ranked_by = int(mode is SearchMode.SEMANTIC) + int(bool(words))
    scores = lift(fused, lambda key: isinstance(key, GitFileKey), lists=ranked_by)
    hits: list[RecordHit | GitHit] = [
        *_record_hits(session, catalog, records=records, scores=scores, chunks=found.chunks),
        *_git_hits(view, found.git, scores=scores, words=words),
    ]
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return Answer(
        mode=mode,
        hits=tuple(hits[:top_k]),
        records=Waiting(
            len(waiting),
            tuple(
                f"{row.collection}/{row.key}" for row in waiting.values() if row.id not in scores
            ),
        ),
        git={
            name: GitSearched(
                None if project.checkout is None else project.checkout.commit,
                project.unavailable,
                Waiting(len(project.waiting), tuple(unmatched(project, _paths(scores, name)))),
            )
            for name, project in view.items()
        },
    )


def _paths(scores: Mapping[HitKey, float], repo: str) -> set[str]:
    return {key.path for key in scores if isinstance(key, GitFileKey) and key.repo == repo}


def accepted(session: Session, asked: Select[tuple[Record]], *, wanted: Scope) -> dict[int, Record]:
    """The live ones that pass the filters as they are now, whatever the index still says.

    Their tags are read by subquery, because SQLite limits how many ids one statement may name."""
    live = {row.id: row for row in session.scalars(asked) if row.deleted_at is None}
    tags: defaultdict[int, set[str]] = defaultdict(set)
    for record_id, tag in session.execute(
        select(RecordTag.record_id, RecordTag.tag).where(
            RecordTag.record_id.in_(asked.with_only_columns(Record.id))
        )
    ).tuples():
        tags[record_id].add(tag)
    return {
        row.id: row
        for row in live.values()
        if accepts(
            wanted,
            workspace=row.workspace,
            collection=row.collection,
            tags=tags[row.id],
            day=effective_at(row).date(),
            author=row.author or "",
            own=bool(row.own),
        )
    }


def without_repeats(
    catalog: Catalog, records: Mapping[int, Record], *, scores: Mapping[HitKey, float]
) -> Iterable[int]:
    """The best-scored id of each group of records that repeat one another."""
    repeats = catalog.repeats(list(records.values()))
    best: dict[int, int] = {}
    for number in sorted(records, key=lambda number: scores[number], reverse=True):
        _ = best.setdefault(repeats.get(number, number), number)
    return best.values()


def _record_hits(
    session: Session,
    catalog: Catalog,
    *,
    records: Mapping[int, Record],
    scores: Mapping[HitKey, float],
    chunks: Mapping[int, int],
) -> Iterator[RecordHit]:
    names = sections(
        session, [(DocId(f"{_RECORD_ID}{number}"), chunk) for number, chunk in chunks.items()]
    )
    for number in without_repeats(catalog, records, scores=scores):
        row = records[number]
        state = _state(row)
        section = names.get((DocId(f"{_RECORD_ID}{number}"), chunks.get(number, -1)))
        yield RecordHit(
            record_id=number,
            version=row.version,
            score=scores[number],
            section=section or None if state is IndexState.CURRENT else None,
            state=state,
            workspace=row.workspace,
        )


def _state(row: Record) -> IndexState:
    if row.indexed_version == row.version:
        return IndexState.CURRENT
    return IndexState.STALE if row.indexed_version > 0 else IndexState.PENDING


def _git_hits(
    view: GitView,
    rows: Mapping[GitFileKey, Sequence[GitRow]],
    *,
    scores: Mapping[HitKey, float],
    words: str,
) -> Iterator[GitHit]:
    for key, score in scores.items():
        if isinstance(key, GitFileKey):
            match = resolve(view, key, rows=rows.get(key, ()), query=words)
            if match is not None:
                yield GitHit(match.pointer, score, match.state)
