"""The saved word index of the Git files projects declare, in a second file beside the store.

A search asks Git for each project's commit and list of files every time. That is two short calls,
however many files there are, so no commit is ever missed. Only a file's text is kept: the list
names each file's content by its id, and the index answers for a file only while it holds that
same content. A file it does not hold is read from Git and added. So the index can always be
deleted, and programs that look at other commits can share it.
"""

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from typing import NamedTuple

from pydantic import TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session

from lazar_library.filters import Scope, accepts
from lazar_library.git_files import (
    Checkout,
    CheckoutUnavailable,
    GitFacts,
    GitFile,
    GitHome,
    GitProject,
    GitText,
    cut_history,
    last_change,
    open_checkout,
    read_text,
    replacements,
)
from lazar_library.git_index import GIT_COLLECTION
from lazar_library.git_search import GitFileKey, asked_projects
from lazar_library.metadata import Status
from lazar_library.ranking import Corpus
from lazar_library.word_index import (
    WORDS,
    Layout,
    Unusable,
    add_texts,
    last_doc,
    occurrences,
    use_file,
    words_in_memory,
)

LAYOUT = 1
"""Raise it when a table below, the tokenizer, or the way a file is cut into sections or its title
and status are read changes."""

_FILES = Layout(
    ".git-words",
    LAYOUT,
    (
        "CREATE TABLE files (id INTEGER PRIMARY KEY, project TEXT NOT NULL, ref TEXT NOT NULL, "
        + "path TEXT NOT NULL, content TEXT NOT NULL, title TEXT NOT NULL, status TEXT, "
        + "status_day TEXT, sections INTEGER NOT NULL, words INTEGER NOT NULL, "
        + "history TEXT, changed_on TEXT, UNIQUE (project, ref, path))",
        "CREATE TABLE sections (doc INTEGER PRIMARY KEY, file INTEGER NOT NULL, "
        + "heading TEXT NOT NULL, length INTEGER NOT NULL)",
        "CREATE INDEX sections_of_file ON sections (file)",
        *WORDS,
    ),
)

SPARE_DOCS = 1000
"""How many texts of changed or deleted files may be left behind, beyond one for each section, before
the index starts over."""


class _Row(NamedTuple):
    """A file as the index holds it."""

    path: str
    id: int
    content: str
    """What Git's list calls the content, and what `git replace` swapped in at the time."""
    title: str
    status: Status | None
    status_day: date | None
    sections: int
    words: int
    history: str | None
    """What `changed_on` was read from. None until a search filters by date."""
    changed_on: date | None


class _Section(NamedTuple):
    doc: int
    file: int
    heading: str
    length: int


_ROWS = TypeAdapter(list[_Row])
_SECTIONS = TypeAdapter(list[_Section])
_COUNT = TypeAdapter(tuple[int])

_INSERT_FILE = """
INSERT INTO files (project, ref, path, content, title, status, status_day, sections, words)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_SECTIONS_AMONG = """
SELECT doc, file, heading, length FROM sections
WHERE doc IN (SELECT value FROM json_each(?)) ORDER BY doc
"""

type _Held = Mapping[str, _Row]
"""One project's files in the index, by path. A row may be of another content than the file's."""


@dataclass(frozen=True)
class _Project:
    """One project in one search, with what the search has read from Git so far."""

    checkout: Checkout
    replaced: str
    history: str | None
    """Stands for all that decides a file's last change. None when no filter asks for a day."""
    texts: dict[str, GitText] = field(default_factory=dict[str, GitText])
    days: dict[str, date] = field(default_factory=dict[str, date])

    def content(self, file: GitFile) -> str:
        return f"{file.blob} {self.replaced}".rstrip()

    def known(self, file: GitFile, held: _Held) -> _Row | GitText | None:
        """The file as the index holds it, or else as this search read it."""
        row = held.get(file.path)
        if row is not None and row.content == self.content(file):
            return row
        return self.texts.get(file.path)

    def is_read(self, file: GitFile, held: _Held) -> bool:
        known = self.known(file, held)
        if known is None:
            return False
        return (
            self.history is None
            or known.status_day is not None
            or file.path in self.days
            or (isinstance(known, _Row) and known.history == self.history)
        )


class GitSection(NamedTuple):
    """A section that passes the filters and holds one of the words."""

    doc: int
    key: GitFileKey
    title: str
    heading: str
    length: int


class GitMatches(NamedTuple):
    projects: dict[str, str | CheckoutUnavailable]
    """The commit each project was searched at, or why it was not."""
    matched: list[GitSection]
    """In the order Git lists the files, which decides between equal scores."""
    counts: list[dict[int, int]]
    """For each phrase, how often each matched doc holds it."""
    corpus: Corpus
    """Every section of every file that passes the filters, matched or not."""


def match_git(
    session: Session, home: GitHome, *, wanted: Scope, phrases: Sequence[tuple[str, ...]]
) -> GitMatches:
    """What a new read of every declared file would match. A project that Git cannot read is named
    and left out as a whole."""
    dated = wanted.filters.since is not None or wanted.filters.until is not None
    asked = asked_projects(home, wanted)
    opened = {project.name: _open(home, project, dated=dated) for project in asked}
    projects = {
        name: project.unwrap() for name, project in opened.items() if isinstance(project, Success)
    }
    if projects:
        matches = _ask(session, projects, wanted=wanted, phrases=phrases)
    else:
        matches = GitMatches({}, [], [{} for _ in phrases], Corpus(0, 0))
    unopened = {
        name: project.failure() for name, project in opened.items() if isinstance(project, Failure)
    }
    found = matches.projects | unopened
    return matches._replace(projects={name: found[name] for name in opened})


def _open(
    home: GitHome, project: GitProject, *, dated: bool
) -> Result[_Project, CheckoutUnavailable]:
    opened = open_checkout(home, project)
    if isinstance(opened, Failure):
        return opened
    checkout = opened.unwrap()
    replaced = replacements(checkout).map(_digest)
    if isinstance(replaced, Failure) or not dated:
        return replaced.map(lambda swapped: _Project(checkout, swapped, None))
    swapped = replaced.unwrap()
    return cut_history(checkout).map(
        lambda cut: _Project(checkout, swapped, f"{checkout.commit} {swapped} {_digest(cut)}")
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest() if text else ""


def _ask(
    session: Session,
    projects: dict[str, _Project],
    *,
    wanted: Scope,
    phrases: Sequence[tuple[str, ...]],
) -> GitMatches:
    def ask(index: sqlite3.Connection) -> GitMatches:
        return _ask_index(index, projects, wanted=wanted, phrases=phrases)

    with suppress(Unusable, OSError):
        return use_file(session, _FILES, use=ask)
    with words_in_memory(_FILES) as index:
        return ask(index)


def _ask_index(
    index: sqlite3.Connection,
    projects: dict[str, _Project],
    *,
    wanted: Scope,
    phrases: Sequence[tuple[str, ...]],
) -> GitMatches:
    """Answer in the one transaction that sees every file of every project in the index.

    Git is read outside a transaction, because a first search reads every file, and others would
    wait for the lock meanwhile. Another program may then change the index, so what it lacks is
    asked again under the lock. That ends, because no file is read twice."""
    failed: dict[str, CheckoutUnavailable] = {}
    begin = "BEGIN"
    while True:
        _ = index.execute(begin)
        if begin != "BEGIN" and _is_crowded(index):
            _empty(index)
        readable = {name: project for name, project in projects.items() if name not in failed}
        held = {name: _held(index, project) for name, project in readable.items()}
        unread = {
            name: files
            for name, project in readable.items()
            if (files := _unread(project, held[name]))
        }
        if not unread:
            for name, project in readable.items():
                _save(index, project, held=held[name])
            matches = _matching(index, readable, wanted=wanted, phrases=phrases)
            _ = index.execute("COMMIT")
            return matches._replace(projects={**matches.projects, **failed})
        _ = index.execute("ROLLBACK")
        for name, files in unread.items():
            read = _read(readable[name], files, held=held[name])
            if isinstance(read, Failure):
                failed[name] = read.failure()
        begin = "BEGIN IMMEDIATE"


def _is_crowded(index: sqlite3.Connection) -> bool:
    [kept] = _COUNT.validate_python(index.execute("SELECT count(*) FROM sections").fetchone())
    return last_doc(index) > 2 * kept + SPARE_DOCS


def _empty(index: sqlite3.Connection) -> None:
    _ = index.execute("DELETE FROM files")
    _ = index.execute("DELETE FROM sections")
    _ = index.execute("INSERT INTO words (words) VALUES ('delete-all')")


def _held(index: sqlite3.Connection, project: _Project) -> _Held:
    declared = project.checkout.project
    rows = index.execute(
        "SELECT path, id, content, title, status, status_day, sections, words, history, changed_on "
        + "FROM files WHERE project = ? AND ref = ?",
        (declared.name, declared.ref),
    )
    return {row.path: row for row in _ROWS.validate_python(rows.fetchall())}


def _unread(project: _Project, held: _Held) -> list[GitFile]:
    return [file for file in project.checkout.files.values() if not project.is_read(file, held)]


def _read(
    project: _Project, files: Iterable[GitFile], *, held: _Held
) -> Result[None, CheckoutUnavailable]:
    for file in files:
        if project.known(file, held) is None:
            text = read_text(project.checkout, file)
            if isinstance(text, Failure):
                return text
            project.texts[file.path] = text.unwrap()
        if not project.is_read(file, held):
            change = last_change(project.checkout, file.path)
            if isinstance(change, Failure):
                return change
            project.days[file.path] = change.unwrap().day
    return Success(None)


def _save(index: sqlite3.Connection, project: _Project, *, held: _Held) -> None:
    """Add what this search read and the index still lacks."""
    files, declared = project.checkout.files, project.checkout.project
    new = [text for path, text in project.texts.items() if project.known(files[path], held) is text]
    if new:
        # A path that another program declares, and this one does not, stays.
        gone = [
            path
            for path in held.keys() - files.keys()
            if any(paths.holds(path) for paths in declared.paths)
        ]
        old = [text.file.path for text in new if text.file.path in held]
        ids = [(held[path].id,) for path in (*gone, *old)]
        _ = index.executemany("DELETE FROM files WHERE id = ?", ids)
        _ = index.executemany("DELETE FROM sections WHERE file = ?", ids)
        last = last_doc(index)
        for text in new:
            last = _add(index, project, text=text, after=last)
    _ = index.executemany(
        "UPDATE files SET history = ?, changed_on = ? WHERE project = ? AND ref = ? AND path = ?",
        (
            (project.history, day.isoformat(), declared.name, declared.ref, path)
            for path, day in project.days.items()
        ),
    )


def _add(index: sqlite3.Connection, project: _Project, *, text: GitText, after: int) -> int:
    """The last doc used."""
    declared = project.checkout.project
    lengths = add_texts(index, [section.text for section in text.sections], after=after)
    added = index.execute(
        _INSERT_FILE,
        (
            declared.name,
            declared.ref,
            text.file.path,
            project.content(text.file),
            text.title,
            text.status,
            None if text.status_day is None else text.status_day.isoformat(),
            len(lengths),
            sum(lengths.values()),
        ),
    )
    _ = index.executemany(
        "INSERT INTO sections VALUES (?, ?, ?, ?)",
        (
            (doc, added.lastrowid, section.heading, length)
            for section, (doc, length) in zip(text.sections, lengths.items(), strict=True)
        ),
    )
    return after + len(lengths)


def _matching(
    index: sqlite3.Connection,
    projects: Mapping[str, _Project],
    *,
    wanted: Scope,
    phrases: Sequence[tuple[str, ...]],
) -> GitMatches:
    """The index holds every listed file by now."""
    passing = [
        passed
        for project in projects.values()
        for passed in _passing(project, _held(index, project), wanted=wanted)
    ]
    places = {row.id: place for place, (_, row) in enumerate(passing)}
    found = {phrase: occurrences(index, phrase) for phrase in dict.fromkeys(phrases)}
    docs = json.dumps(list(set[int]().union(*found.values())))
    rows = index.execute(
        _SECTIONS_AMONG,
        (docs,),
    )
    sections = [row for row in _SECTIONS.validate_python(rows.fetchall()) if row.file in places]
    sections.sort(key=lambda section: places[section.file])
    matched: list[GitSection] = []
    for section in sections:
        file, row = passing[places[section.file]]
        key = GitFileKey(file.project, file.path)
        matched.append(GitSection(section.doc, key, row.title, section.heading, section.length))
    kept = {section.doc for section in matched}
    return GitMatches(
        {name: project.checkout.commit for name, project in projects.items()},
        matched,
        [{doc: count for doc, count in found[phrase].items() if doc in kept} for phrase in phrases],
        Corpus(sum(row.sections for _, row in passing), sum(row.words for _, row in passing)),
    )


def _passing(project: _Project, held: _Held, *, wanted: Scope) -> list[tuple[GitFile, _Row]]:
    """In the order Git lists the files."""
    return [
        (file, row)
        for path, file in project.checkout.files.items()
        for row in (held[path],)
        if accepts(
            wanted,
            workspace=None,
            collection=GIT_COLLECTION,
            tags=GitFacts(file, row.title, row.status, row.status_day).tags,
            day=row.status_day or row.changed_on or date.min,
        )
    ]
