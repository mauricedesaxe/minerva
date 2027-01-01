"""The two paid runs, each held to a spend cap: embedding a search, and indexing what waits."""

import fcntl
from collections.abc import Collection as Group
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from returns.result import Failure, Result, Success
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lazar_library.gemini import (
    EMBEDDING_TOKEN_LIMIT,
    EMBEDDING_USD_PER_MILLION_TOKENS,
    ProviderFailure,
    count_tokens,
    embed_texts,
)
from lazar_library.git_files import GitHome
from lazar_library.git_index import ProjectOutcome, index_git
from lazar_library.index import IndexOutcome, OverCap, index_records
from lazar_library.index_reset import (
    finish_reset,
    forget_missing,
    named_resets,
    start_reset,
    unfinished_reset,
)
from lazar_library.library import Library
from lazar_library.search import SearchFailure, SearchProblem
from lazar_library.shared_namespace import (
    copy_shared_git_rows,
    drop_undeclared_projects,
    retire_shared_namespace,
)
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex


def _unfinished(workspaces: Group[str] | None) -> str:
    """Names a plain `index` of the same workspaces: the store remembers what the rebuild has yet
    to empty, and `--rebuild` without them would empty every workspace."""
    named = "".join(f" --workspace {name}" for name in sorted(workspaces or ()))
    return f"The rebuild is unfinished: run `index{named}` again to finish it."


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


def _moved_in(
    session: Session, target: SearchIndex, *, home: GitHome, workspaces: Group[str] | None
) -> str | None:
    """Before a run writes anything: why it stops, when a namespace it may reach would have a name
    longer than TurboPuffer takes, or the Git rows of the library's one namespace from before
    workspaces could not be copied to their projects' namespaces."""
    # Where the run sends records, and every namespace a record was last indexed in, which a run
    # of some workspaces still reaches: it looks for each, and takes a moved note's rows out of the
    # one it left. A run of all also empties each workspace an unfinished reset asked for, notes
    # or not; a run of some reaches only its own.
    now = (
        workspaces
        if workspaces is not None
        else [
            *session.scalars(select(Record.workspace).distinct()),
            *named_resets(session),
        ]
    )
    earlier = session.scalars(
        select(Record.indexed_workspace).where(Record.indexed_workspace.is_not(None)).distinct()
    )
    touched = {*now, *(name for name in earlier if name is not None)}
    refused = target.namespaces.too_long(
        [
            *(("workspace", name) for name in touched),
            *(("git", project.name) for project in home.projects),
        ]
    )
    if refused is not None:
        return refused
    copied = copy_shared_git_rows(target.namespaces, {item.name for item in home.projects})
    if isinstance(copied, Failure):
        return f"Moving the index into workspace namespaces failed: {copied.failure().reason}"
    return None


def index_all(
    session: Session,
    target: SearchIndex,
    *,
    library: Library,
    max_usd: Decimal,
    rebuild: bool = False,
    run: IndexRun | None = None,
    workspaces: Group[str] | None = None,
) -> IndexRun:
    """Index batch after batch of records, then the declared Git files with what the cap leaves.
    The caller holds `index_lock`. A `run` given here still says what was done if this raises.
    `workspaces` limits it to their records, and to the Git projects declared for one of them.

    The store remembers which records it sent, which says nothing about an index that is gone or
    one that ran ahead of a restored store. A missing namespace is refilled unasked; `rebuild` is
    for the other case, which nothing here can detect, and empties the namespaces of `workspaces`,
    or of every workspace. A reset that broke off is finished by the next run of its workspaces,
    asked for or not, and the store keeps which workspaces it was of, apart from the notes; until
    it is, nothing is sent. Git files need neither, as the index itself is their record.

    The one namespace a library used before workspaces gives its Git rows to the projects about to
    be indexed, and is deleted only once a run of every workspace has sent everything. A run of
    every workspace also deletes the namespaces of Git projects no longer declared."""
    run = run or IndexRun()
    searchable = library.catalog.searchable
    home = _declared(library.git, workspaces=workspaces)
    refused = _moved_in(session, target, home=home, workspaces=workspaces)
    if refused is not None:
        run.stopped = refused
        return run
    if rebuild:
        start_reset(session, workspaces=workspaces)
    unfinished = unfinished_reset(session, workspaces=workspaces)
    if rebuild or unfinished is not None:
        scope = workspaces if unfinished is None else unfinished.workspaces
        reset = finish_reset(session, target, searchable=searchable, workspaces=scope)
        if isinstance(reset, Failure):
            run.stopped = f"{reset.failure().reason} {_unfinished(workspaces)}"
            run.pending = pending_count(session, library, workspaces=workspaces)
            return run
    forget_missing(session, target)
    run.pending = pending_count(session, library, workspaces=workspaces)
    while run.pending and run.stopped is None:
        done = index_records(
            session,
            target,
            searchable=searchable,
            max_usd=max_usd - run.cost,
            workspaces=workspaces,
        )
        if isinstance(done, Failure):
            problem = done.failure()
            run.stopped = problem.message if isinstance(problem, OverCap) else problem.reason
            break
        run.add(done.unwrap())
        waiting = pending_count(session, library, workspaces=workspaces)
        if waiting == run.pending:
            run.stopped = "The remaining records cannot be indexed."
        run.pending = waiting
    if run.stopped is None:
        _index_git(target, home, run=run, max_usd=max_usd)
    run.pending = pending_count(session, library, workspaces=workspaces)
    if workspaces is None and run.stopped is None:
        _tidy(target, home, run=run)
    return run


def _declared(home: GitHome, *, workspaces: Group[str] | None) -> GitHome:
    """The Git projects a run of `workspaces` indexes: those declared for one of them."""
    if workspaces is None:
        return home
    declared = (item for item in home.projects if set(item.workspaces) & set(workspaces))
    return GitHome(home.root, tuple(declared))


def _index_git(target: SearchIndex, home: GitHome, *, run: IndexRun, max_usd: Decimal) -> None:
    files = index_git(target, home, max_usd=max_usd - run.cost)
    if isinstance(files, Failure):
        run.stopped = f"Records are indexed, Git files are not: {files.failure().reason}"
        return
    run.git = files.unwrap().projects
    run.cost += files.unwrap().cost


def _tidy(target: SearchIndex, home: GitHome, *, run: IndexRun) -> None:
    """After a whole run: undeclared projects' namespaces go, and so does the namespace from before
    workspaces once every record and Git file is in its own."""
    dropped = drop_undeclared_projects(target.namespaces, {item.name for item in home.projects})
    if isinstance(dropped, Failure):
        run.stopped = f"Removing undeclared Git projects failed: {dropped.failure().reason}"
        return
    finished = not run.pending and all(
        not project.waiting and project.unavailable is None for project in run.git.values()
    )
    if finished:
        retired = retire_shared_namespace(target.namespaces)
        if isinstance(retired, Failure):
            run.stopped = (
                f"Deleting the namespace from before workspaces failed: {retired.failure().reason}"
            )


def pending_count(
    session: Session, library: Library, *, workspaces: Group[str] | None = None
) -> int:
    counted = (
        select(func.count())
        .select_from(Record)
        .where(
            Record.collection.in_(library.catalog.searchable),
            Record.indexed_version != Record.version,
        )
    )
    if workspaces is not None:
        counted = counted.where(Record.workspace.in_(sorted(workspaces)))
    return session.scalars(counted).one()
