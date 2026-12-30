"""Check what the index says about Git files against the files as they are now.

A hit is only ever a pointer. One whose file left its project is dropped, and a file the index has
not caught up with is matched by its words, so an edit never hides a file and never shows an old
section as current.
"""

import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import NamedTuple

from returns.result import Failure, Result, Success

from lazar_library.filters import Scope, SearchFilters, accepts
from lazar_library.gemini import ProviderFailure
from lazar_library.git_files import (
    Checkout,
    CheckoutUnavailable,
    GitHome,
    GitProject,
    GitText,
    Section,
    last_change,
    open_checkout,
    read_text,
)
from lazar_library.git_index import GIT_COLLECTION, GitPointer, GitRow, Indexed, indexed_files
from lazar_library.metadata import GitKind
from lazar_library.namespace import ContentNamespace
from lazar_library.ranking import shared_words


class IndexState(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    """The index holds an older version than the one returned."""
    PENDING = "pending"
    """Not indexed yet; found by its words."""
    UNVERIFIED = "unverified"
    """The project's checkout could not be read, so the pointer may be out of date."""


class GitFileKey(NamedTuple):
    repo: str
    path: str


class GitMatch(NamedTuple):
    pointer: GitPointer
    state: IndexState


@dataclass(frozen=True)
class ProjectView:
    """One project's files against the index. `waiting` are those the index has not caught up with."""

    checkout: Checkout | None
    unavailable: str | None = None
    indexed: dict[str, str] = field(default_factory=dict[str, str])
    waiting: dict[str, GitText] = field(default_factory=dict[str, GitText])


type GitView = dict[str, ProjectView]


def may_match_git(filters: SearchFilters) -> bool:
    """A Git file has no author and is never marked as the user's own."""
    return (
        filters.collection in (None, GIT_COLLECTION)
        and filters.author is None
        and filters.own is not True
        and (filters.kind is None or filters.kind in GitKind)
    )


def view_git(
    namespace: ContentNamespace, home: GitHome, *, wanted: Scope
) -> Result[GitView, ProviderFailure]:
    projects = _asked(home, wanted)
    if not projects:
        return Success({})
    return indexed_files(namespace).map(
        lambda indexed: {
            project.name: _view(home, project, indexed=indexed, wanted=wanted)
            for project in projects
        }
    )


def view_git_unindexed(home: GitHome, *, wanted: Scope) -> GitView:
    """For a search that asks no index: every file that passes the filters is in `waiting`."""
    return {
        project.name: _view(home, project, indexed={}, wanted=wanted)
        for project in _asked(home, wanted)
    }


def _asked(home: GitHome, wanted: Scope) -> list[GitProject]:
    if not may_match_git(wanted.filters):
        return []
    return [item for item in home.projects if wanted.filters.project in (None, item.name)]


def _view(home: GitHome, project: GitProject, *, indexed: Indexed, wanted: Scope) -> ProjectView:
    known = indexed.get(project.name, {})
    opened = open_checkout(home, project)
    if isinstance(opened, Failure):
        return ProjectView(None, opened.failure().reason)
    checkout = opened.unwrap()
    waiting = _waiting(checkout, indexed=known, wanted=wanted)
    if isinstance(waiting, Failure):
        return ProjectView(None, waiting.failure().reason)
    return ProjectView(checkout, indexed=known, waiting=waiting.unwrap())


def _waiting(
    checkout: Checkout, *, indexed: dict[str, str], wanted: Scope
) -> Result[dict[str, GitText], CheckoutUnavailable]:
    """Only files that pass the filters. Their date costs a walk through history, so it is read
    only when a filter needs it."""
    found: dict[str, GitText] = {}
    for path, file in checkout.files.items():
        if indexed.get(path) == file.blob:
            continue
        read = read_text(checkout, file)
        if isinstance(read, Failure):
            return read
        text = read.unwrap()
        day = text.status_day or date.min
        if text.status_day is None and (wanted.filters.since or wanted.filters.until):
            changed = last_change(checkout, path)
            if isinstance(changed, Failure):
                return changed
            day = changed.unwrap().day
        if accepts(wanted, collection=GIT_COLLECTION, tags=text.tags, day=day):
            found[path] = text
    return Success(found)


def by_words(view: GitView, query: str) -> list[tuple[GitFileKey, int]]:
    """The waiting files whose best section shares enough words with the query."""
    return [
        (GitFileKey(repo, path), shared)
        for repo, project in view.items()
        for path, text in project.waiting.items()
        if (shared := max(shared_words(query, section.text) for section in text.sections))
    ]


def unmatched(project: ProjectView, matched: set[str]) -> list[str]:
    return sorted(project.waiting.keys() - matched)


def resolve(
    view: GitView, key: GitFileKey, *, rows: Sequence[GitRow], query: str
) -> GitMatch | None:
    """What to return for a file the index or its words found: the best-ranked section that still
    exists, or None when the file is gone or no longer passes the filters."""
    project = view.get(key.repo)
    if project is None:
        return None
    if project.checkout is None:
        return GitMatch(rows[0], IndexState.UNVERIFIED) if rows else None
    file = project.checkout.files.get(key.path)
    if file is None:
        return None
    if project.indexed.get(key.path) == file.blob:
        return next(
            (GitMatch(row, IndexState.CURRENT) for row in rows if row.blob == file.blob), None
        )
    text = project.waiting.get(key.path)
    if text is None:
        return None
    pointer = GitPointer(
        repo=key.repo,
        path=key.path,
        heading=next(_headings(text, rows=rows, query=query), ""),
        title=text.title,
        git_sha=project.checkout.commit,
    )
    return GitMatch(
        pointer, IndexState.STALE if key.path in project.indexed else IndexState.PENDING
    )


def _headings(text: GitText, *, rows: Sequence[GitRow], query: str) -> Iterator[str]:
    """The current heading of a matched section left unedited, then of the best one by words."""
    unedited = {
        hashlib.sha256(section.text.encode()).hexdigest(): section.heading
        for section in text.sections
    }
    yield from (unedited[row.section_sha] for row in rows if row.section_sha in unedited)

    def shared(section: Section) -> int:
        return shared_words(query, section.text)

    best = max(text.sections, key=shared)
    if shared(best):
        yield best.heading
