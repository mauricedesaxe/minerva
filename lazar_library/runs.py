"""The two paid runs, each held to a spend cap: embedding a search, and indexing what waits."""

import fcntl
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from returns.result import Failure, Result, Success
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from turbopuffer import NotFoundError, TurbopufferError

from lazar_library.gemini import (
    EMBEDDING_TOKEN_LIMIT,
    EMBEDDING_USD_PER_MILLION_TOKENS,
    ProviderFailure,
    count_tokens,
    embed_texts,
)
from lazar_library.git_index import ProjectOutcome, index_git
from lazar_library.index import (
    IndexOutcome,
    OverCap,
    finish_reset,
    index_records,
    is_resetting,
    start_reset,
)
from lazar_library.library import Library
from lazar_library.namespace import ContentNamespace
from lazar_library.search import SearchFailure, SearchProblem
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex

_UNFINISHED_RESET = "The rebuild is unfinished: run `index --rebuild` again."


@dataclass(frozen=True)
class QueryVector:
    values: list[float]
    cost: Decimal


def embed_query(
    target: SearchIndex, text: str, *, max_usd: Decimal
) -> Result[QueryVector, SearchFailure]:
    """Counting is free, so a query over the cap is refused before anything is billed."""
    count = count_tokens(target.client, target.model, text=text)
    if isinstance(count, ProviderFailure):
        return Failure(SearchFailure(SearchProblem.QUERY_NOT_EMBEDDED, count.reason))
    cost = Decimal(count) * Decimal(str(EMBEDDING_USD_PER_MILLION_TOKENS)) / Decimal(1_000_000)
    if count > EMBEDDING_TOKEN_LIMIT or cost > max_usd:
        over = "The query exceeds the embedding limit or the spend cap."
        return Failure(SearchFailure(SearchProblem.QUERY_OVER_CAP, over))
    vectors = embed_texts(
        target.client, target.model, dims=target.dims, texts=[text], task_type="RETRIEVAL_QUERY"
    )
    if isinstance(vectors, ProviderFailure):
        return Failure(SearchFailure(SearchProblem.QUERY_NOT_EMBEDDED, vectors.reason))
    return Success(QueryVector(vectors[0], cost))


@dataclass
class IndexRun:
    embedded: int = 0
    upserted: int = 0
    deleted: int = 0
    cost: Decimal = Decimal(0)
    pending: int = 0
    """Records the index still does not hold as they are now."""
    stopped: str | None = None
    """Why records are left: the cap, or a provider's failure after part of the work was done."""
    git: dict[str, ProjectOutcome] = field(default_factory=dict[str, ProjectOutcome])

    def add(self, outcome: IndexOutcome) -> None:
        self.embedded += outcome.embedded
        self.upserted += outcome.upserted
        self.deleted += outcome.deleted
        self.cost += outcome.cost


@contextmanager
def index_lock(data_dir: Path, db_file: str) -> Generator[bool]:
    """Whether this process may index. Two runs at once would pay twice for the same text."""
    path = data_dir / f"{db_file}.index.lock"
    with held_alone(path) as held:
        yield held


@contextmanager
def held_alone(path: Path) -> Generator[bool]:
    """Whether no other process, and nothing else in this one, holds the lock on `path`."""
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def index_all(
    session: Session,
    target: SearchIndex,
    *,
    library: Library,
    max_usd: Decimal,
    rebuild: bool = False,
    run: IndexRun | None = None,
) -> IndexRun:
    """Index batch after batch of records, then the declared Git files with what the cap leaves.
    The caller holds `index_lock`. A `run` given here still says what was done if this raises.

    The store remembers which records it sent, which says nothing about an index that is gone or
    one that ran ahead of a restored store. A missing index is refilled unasked; `rebuild` is for
    the other case, which nothing here can detect. A reset that broke off is finished by the next
    run, asked for or not, unless the store holds no record to carry the mark. Git files need neither, as the index itself is
    their record."""
    run = run or IndexRun()
    searchable = library.catalog.searchable
    asked = rebuild or _is_missing(target.namespace)
    if asked:
        start_reset(session, searchable=searchable)
    if asked or is_resetting(session, searchable=searchable):
        reset = finish_reset(session, target, searchable=searchable)
        if isinstance(reset, Failure):
            run.stopped = f"{reset.failure().reason} {_UNFINISHED_RESET}"
    run.pending = pending_count(session, library)
    while run.pending and run.stopped is None:
        done = index_records(
            session,
            target,
            searchable=searchable,
            max_usd=max_usd - run.cost,
        )
        if isinstance(done, Failure):
            problem = done.failure()
            run.stopped = problem.message if isinstance(problem, OverCap) else problem.reason
            break
        run.add(done.unwrap())
        left = pending_count(session, library)
        if left == run.pending:
            run.stopped = "The remaining records cannot be indexed."
        run.pending = left
    if run.stopped is None:
        _index_git(target, library, run=run, max_usd=max_usd)
    run.pending = pending_count(session, library)
    return run


def _is_missing(namespace: ContentNamespace) -> bool:
    """Any other failure is left to the run's own writes, which report it."""
    try:
        _ = namespace.multi_query(
            queries=[{"rank_by": ("id", "asc"), "top_k": 1, "filters": ("id", "Gt", "")}]
        )
    except NotFoundError:
        return True
    except TurbopufferError:
        return False
    return False


def _index_git(target: SearchIndex, library: Library, *, run: IndexRun, max_usd: Decimal) -> None:
    files = index_git(target, library.git, max_usd=max_usd - run.cost)
    if isinstance(files, Failure):
        run.stopped = f"Records are indexed, Git files are not: {files.failure().reason}"
        return
    run.git = files.unwrap().projects
    run.cost += files.unwrap().cost


def pending_count(session: Session, library: Library) -> int:
    return session.scalars(
        select(func.count())
        .select_from(Record)
        .where(
            Record.collection.in_(library.catalog.searchable),
            Record.indexed_version != Record.version,
        )
    ).one()
