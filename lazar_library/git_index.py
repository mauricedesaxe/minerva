"""Keep a search index of the Git files projects declare, as pointers to them.

The index is derived: every row can be rebuilt from Git, and none of it reaches the store. Each
project has a namespace of its own, and each section of a file is one row in it, which carries the
text to search and where that text lives. The index itself is the only record of what was indexed,
so a rerun compares it with Git and mends any difference, a deleted or renamed file included. It is
also the only place the embeddings of Git files are kept, so a changed file takes each section it
still has, word for word, from its own rows and pays Gemini only for new or edited sections.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from decimal import Decimal
from functools import cached_property, partial
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success
from turbopuffer import NotFoundError, TurbopufferError
from turbopuffer.types.custom import Filter
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.row import Row

from lazar_library.chunks import stale_chunks_filter
from lazar_library.documents import DocId, Source
from lazar_library.embedding import batches, embed_group
from lazar_library.gemini import EMBEDDING_USD_PER_MILLION_TOKENS, ProviderFailure
from lazar_library.git_files import (
    Checkout,
    GitHome,
    GitText,
    LastChange,
    last_change,
    open_checkout,
    read_text,
)
from lazar_library.namespace import STORE_SCHEMA, ContentNamespace, Namespaces
from lazar_library.vectors import SearchIndex

GIT_COLLECTION = "git"
"""The `collection` of every Git row. No stored collection may take the name."""
GIT_ID = "git:"
LISTING_PAGE = 1_000


class GitPointer(BaseModel):
    """Where a section lives. `git_sha` is a commit that holds the file as it was matched."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True)

    repo: str
    path: str
    heading: str
    title: str
    git_sha: str


class GitRow(GitPointer):
    """What a Git row says besides its text and vector."""

    blob: str
    section_sha: str


class _HeldSection(BaseModel):
    """A row's vector and what it was embedded from. Rows written before `embedding_model` was
    kept lack it, so their vectors are never reused: the model that made them is unknown."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True)

    section_sha: str
    embedding_model: str
    vector: list[float] = Field(min_length=1)


type Held = dict[str, list[float]]
"""Vectors a file's rows hold under the run's model, by the SHA-256 of the section text."""


def file_id(project: str, path: str) -> DocId:
    """A path can outgrow the index's id limit, so it is hashed, with room left for `#<section>`."""
    digest = hashlib.sha256(f"{project}:{path}".encode()).hexdigest()
    return DocId(f"{GIT_ID}{digest[:48]}")


def git_row(row: Row) -> GitRow | None:
    try:
        return GitRow.model_validate(row.model_extra or {})
    except ValidationError:
        return None


@dataclass
class ProjectOutcome:
    commit: str | None = None
    indexed: int = 0
    removed: int = 0
    reused: int = 0
    """Sections of changed files that kept the embedding the index held for their text."""
    waiting: int = 0
    """Changed files the spend cap left for the next run."""
    unavailable: str | None = None


@dataclass
class GitOutcome:
    projects: dict[str, ProjectOutcome] = field(default_factory=dict[str, ProjectOutcome])
    tokens: int = 0

    @property
    def cost(self) -> Decimal:
        return _cost(self.tokens)


def _cost(tokens: int) -> Decimal:
    return Decimal(tokens) * Decimal(str(EMBEDDING_USD_PER_MILLION_TOKENS)) / Decimal(1_000_000)


type Indexed = dict[str, dict[str, str]]
"""The blob each indexed file was read from, by project and path."""
_UNFINISHED = ""
"""Stands for the blob of a file whose sending broke off. No file has it, so the file is due."""
_FIRST: Filter = ("chunk", "Eq", 0)
_LATER: Filter = ("chunk", "Gte", 1)


def indexed_files(
    namespace: ContentNamespace, *, part: Filter = _FIRST
) -> Result[Indexed, ProviderFailure]:
    """Read from each file's first row, which is written last, so a file counts as indexed only
    once every row of it was sent."""
    listed = _rows_where(namespace, part, exclude=["vector", "content"])
    if isinstance(listed, Failure):
        return listed
    found: Indexed = {}
    for item in listed.unwrap():
        if (row := git_row(item)) is not None:
            found.setdefault(row.repo, {})[row.path] = row.blob
    return Success(found)


def _held_vectors(
    namespace: ContentNamespace, target: SearchIndex, *, parent: DocId
) -> Result[Held, ProviderFailure]:
    """Every row of the file counts, a first row or not, because a row's vector always belongs to
    its own `section_sha`, even when an earlier send broke off before the file was finished."""
    listed = _rows_where(namespace, ("parent", "Eq", parent), exclude=["content"])
    if isinstance(listed, Failure):
        return listed
    held: Held = {}
    for item in listed.unwrap():
        try:
            row = _HeldSection.model_validate({**(item.model_extra or {}), "vector": item.vector})
        except ValidationError:
            continue
        if row.embedding_model == target.embedding_model and len(row.vector) == target.dims:
            held[row.section_sha] = row.vector
    return Success(held)


def _rows_where(
    namespace: ContentNamespace, part: Filter, *, exclude: list[str]
) -> Result[list[Row], ProviderFailure]:
    found: list[Row] = []
    after: str | None = None
    while True:
        page = _page(namespace, part, after=after, exclude=exclude)
        if isinstance(page, Failure):
            return page
        rows = page.unwrap()
        found.extend(rows)
        if len(rows) < LISTING_PAGE:
            return Success(found)
        after = str(rows[-1].id)


def _held_files(namespace: ContentNamespace) -> Result[Indexed, ProviderFailure]:
    """Every file with any row in the index. One that has later rows and no first row broke off
    while it was sent, and only this listing finds it once Git no longer has the file."""
    first = indexed_files(namespace)
    if isinstance(first, Failure):
        return first
    later = indexed_files(namespace, part=_LATER)
    if isinstance(later, Failure):
        return later
    held = first.unwrap()
    for project, paths in later.unwrap().items():
        held[project] = dict.fromkeys(paths, _UNFINISHED) | held.get(project, {})
    return Success(held)


def _page(
    namespace: ContentNamespace, part: Filter, *, after: str | None, exclude: list[str]
) -> Result[Sequence[Row], ProviderFailure]:
    """`exclude_attributes` because TurboPuffer refuses `include_attributes` on names the
    namespace has not seen, as before the first Git row."""
    wanted: list[Filter] = [("collection", "Eq", GIT_COLLECTION), part]
    if after is not None:
        wanted.append(("id", "Gt", after))
    query: Query = {
        "rank_by": ("id", "asc"),
        "top_k": LISTING_PAGE,
        "filters": ("And", wanted),
        "exclude_attributes": exclude,
    }
    try:
        response = namespace.multi_query(queries=[query])
    except NotFoundError:
        return Success([])
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer query failed: {error}", retryable=True))
    if len(response.results) != 1:
        return Failure(
            ProviderFailure("TurboPuffer returned an unexpected result count.", retryable=False)
        )
    return Success(response.results[0].rows or [])


@dataclass(frozen=True)
class ProjectStatus:
    commit: str | None
    declared: int
    """Files the project declares at that commit."""
    waiting: int
    """Files whose current version the index does not hold, and indexed files that are gone."""
    unavailable: str | None = None


def git_status(
    namespaces: Namespaces, home: GitHome
) -> Result[dict[str, ProjectStatus], ProviderFailure]:
    found: dict[str, ProjectStatus] = {}
    for project in home.projects:
        listed = _held_files(namespaces.child("git", project.name))
        if isinstance(listed, Failure):
            return listed
        opened = open_checkout(home, project)
        if isinstance(opened, Failure):
            found[project.name] = ProjectStatus(None, 0, 0, opened.failure().reason)
            continue
        checkout = opened.unwrap()
        now = {(path, file.blob) for path, file in checkout.files.items()}
        held = set(listed.unwrap().get(project.name, {}).items())
        paths = {path for path, _ in now ^ held}
        found[project.name] = ProjectStatus(checkout.commit, len(now), len(paths))
    return Success(found)


def index_git(
    target: SearchIndex, home: GitHome, *, max_usd: Decimal
) -> Result[GitOutcome, ProviderFailure]:
    """Bring each project's namespace in step with its declared files, as far as `max_usd`
    reaches. A project whose checkout cannot be read keeps its rows and is named, never emptied."""
    outcome = GitOutcome()
    for project in home.projects:
        namespace = target.namespaces.child("git", project.name)
        listed = _held_files(namespace)
        if isinstance(listed, Failure):
            return listed
        opened = open_checkout(home, project)
        if isinstance(opened, Failure):
            outcome.projects[project.name] = ProjectOutcome(unavailable=opened.failure().reason)
            continue
        synced = _sync(
            namespace,
            target,
            checkout=opened.unwrap(),
            indexed=listed.unwrap().get(project.name, {}),
            outcome=outcome,
            max_usd=max_usd,
        )
        if isinstance(synced, Failure):
            return synced
    return Success(outcome)


def _sync(
    namespace: ContentNamespace,
    target: SearchIndex,
    *,
    checkout: Checkout,
    indexed: dict[str, str],
    outcome: GitOutcome,
    max_usd: Decimal,
) -> Result[None, ProviderFailure]:
    done = ProjectOutcome(commit=checkout.commit)
    outcome.projects[checkout.project.name] = done
    gone = sorted(indexed.keys() - checkout.files.keys())
    dropped = _delete(namespace, checkout.project.name, paths=gone)
    if isinstance(dropped, Failure):
        return dropped
    done.removed = len(gone)
    for path, file in sorted(checkout.files.items()):
        if indexed.get(path) == file.blob:
            continue
        read = read_text(checkout, file)
        if isinstance(read, Failure):
            done.unavailable = read.failure().reason
            return Success(None)
        planned = _plan(namespace, target, text=read.unwrap(), indexed=path in indexed)
        if isinstance(planned, Failure):
            return planned
        plan = planned.unwrap()
        if _cost(outcome.tokens + plan.tokens) > max_usd:
            done.waiting += 1
            continue
        changed = last_change(checkout, path)
        if isinstance(changed, Failure):
            done.unavailable = changed.failure().reason
            return Success(None)
        sent = _send(namespace, target, plan=plan, change=changed.unwrap())
        if isinstance(sent, Failure):
            return sent
        outcome.tokens += plan.tokens
        done.indexed += 1
        done.reused += plan.reused
    return Success(None)


@dataclass(frozen=True)
class _SendPlan:
    """One file's sections, and which of them Gemini has to embed: those whose text no row of the
    file holds under this model. A text the file repeats is embedded once."""

    text: GitText
    held: Held

    @cached_property
    def keys(self) -> list[str]:
        """Each section's `section_sha`, the SHA-256 of its text, which `held` is keyed by."""
        return [hashlib.sha256(section.text.encode()).hexdigest() for section in self.text.sections]

    @cached_property
    def fresh(self) -> list[str]:
        unheld = (
            section.text
            for section, key in zip(self.text.sections, self.keys, strict=True)
            if key not in self.held
        )
        return list(dict.fromkeys(unheld))

    @property
    def tokens(self) -> int:
        """Bytes stand in for tokens, as a byte is never less than one token."""
        return sum(len(text.encode()) for text in self.fresh)

    @property
    def reused(self) -> int:
        return sum(key in self.held for key in self.keys)

    def vectors(self, embedded: list[list[float]]) -> list[list[float]]:
        made = dict(zip(self.fresh, embedded, strict=True))
        return [
            self.held.get(key) or made[section.text]
            for section, key in zip(self.text.sections, self.keys, strict=True)
        ]


def _plan(
    namespace: ContentNamespace, target: SearchIndex, *, text: GitText, indexed: bool
) -> Result[_SendPlan, ProviderFailure]:
    """A file the index never held has no rows to take vectors from, so it costs no query."""
    if not indexed:
        return Success(_SendPlan(text, {}))
    parent = file_id(text.file.project, text.file.path)
    return _held_vectors(namespace, target, parent=parent).map(partial(_SendPlan, text))


def _delete(
    namespace: ContentNamespace, project: str, *, paths: Sequence[str]
) -> Result[None, ProviderFailure]:
    for batch in batches(paths):
        parents = [file_id(project, path) for path in batch]
        removed = _remove(namespace, ("parent", "In", parents))
        if isinstance(removed, Failure):
            return removed
    return Success(None)


def _send(
    namespace: ContentNamespace, target: SearchIndex, *, plan: _SendPlan, change: LastChange
) -> Result[None, ProviderFailure]:
    """The first section vouches for the file. An older version's goes before any other section
    changes, and the new one comes last, so a run that breaks off leaves the file unfinished even
    when Git then goes back to the older version."""
    embedded = embed_group(target, plan.fresh)
    if isinstance(embedded, ProviderFailure):
        return Failure(embedded)
    text = plan.text
    rows = _rows(plan, plan.vectors(embedded), model=target.embedding_model, change=change)
    parent = file_id(text.file.project, text.file.path)
    unvouched = _remove(namespace, ("id", "Eq", f"{parent}#0"))
    if isinstance(unvouched, Failure):
        return unvouched
    sent = upsert_rows(namespace, rows[1:])
    if isinstance(sent, Failure):
        return sent
    trimmed = _remove(namespace, stale_chunks_filter({parent: len(rows)}))
    return upsert_rows(namespace, rows[:1]) if isinstance(trimmed, Success) else trimmed


def _rows(
    plan: _SendPlan, vectors: list[list[float]], *, model: str, change: LastChange
) -> list[dict[str, object]]:
    text, file = plan.text, plan.text.file
    day = text.status_day or change.day
    shared: dict[str, object] = {
        "collection": GIT_COLLECTION,
        "source": str(Source.GIT),
        "kind": str(file.kind),
        "tags": text.tags,
        "author": "",
        "own": False,
        "published_at": datetime.combine(day, time.min, tzinfo=UTC).isoformat(),
        "parent": file_id(file.project, file.path),
        "home": GIT_COLLECTION,
        "repo": file.project,
        "path": file.path,
        "title": text.title,
        "git_sha": change.git_sha,
        "blob": file.blob,
        "embedding_model": model,
    }
    return [
        {
            "id": f"{shared['parent']}#{number}",
            "vector": vector,
            "content": section.text,
            "chunk": number,
            "heading": section.heading,
            "section_sha": key,
            **shared,
        }
        for number, (section, key, vector) in enumerate(
            zip(text.sections, plan.keys, vectors, strict=True)
        )
    ]


def upsert_rows(
    namespace: ContentNamespace, rows: Sequence[dict[str, object]]
) -> Result[None, ProviderFailure]:
    for batch in batches(rows):
        send = partial(
            namespace.write,
            distance_metric="cosine_distance",
            schema=STORE_SCHEMA,
            extra_body={"upsert_rows": list(batch)},
        )
        sent = written(send)
        if isinstance(sent, Failure):
            return sent
    return Success(None)


def _remove(namespace: ContentNamespace, rows: Filter) -> Result[None, ProviderFailure]:
    def write() -> None:
        try:
            _ = namespace.write(delete_by_filter=rows)
        except NotFoundError:
            return  # No namespace yet, so no row to remove.

    return written(write)


def written(write: Callable[[], object]) -> Result[None, ProviderFailure]:
    try:
        _ = write()
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer write failed: {error}", retryable=True))
    return Success(None)
