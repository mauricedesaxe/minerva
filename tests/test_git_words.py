"""The plan for the saved word index of Git files: a search answers as a new read of every declared
file would, with the same order, after any order of commits and searches, whoever else uses the
index and whatever happened to its file. It reads only the files whose content is new."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from itertools import product
from pathlib import Path

import pytest
from returns.result import Result
from sqlalchemy.orm import Session

from lazar_library import git_words, word_index
from lazar_library.filters import SearchFilters, accepts, scope
from lazar_library.git_files import (
    Checkout,
    CheckoutUnavailable,
    GitFile,
    GitHome,
    GitPaths,
    GitText,
    last_change,
    open_checkout,
    read_text,
)
from lazar_library.local_search import search_local
from lazar_library.metadata import NOTE_KINDS, GitKind
from lazar_library.search import Catalog, GitHit
from lazar_library.store import DB_FILE, open_session
from tests.git_repository import PROJECT, Repository
from tests.host import SEARCHABLE

INDEX_FILE = f"{DB_FILE}.git-words"

type _Place = tuple[str, str, str]
"""A file's path, its title and the heading of its best section."""


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "projects")


def _found(
    session: Session, home: GitHome, *, text: str, filters: SearchFilters | None = None
) -> list[_Place]:
    catalog = Catalog(SEARCHABLE, home)
    answer = search_local(session, catalog=catalog, text=text, top_k=50, filters=filters).unwrap()
    assert [project.unavailable for project in answer.git.values()] == [None] * len(answer.git)
    return [
        (hit.pointer.path, hit.pointer.title, hit.pointer.heading)
        for hit in answer.hits
        if isinstance(hit, GitHit)
    ]


def _paths(places: list[_Place]) -> list[str]:
    return [path for path, _, _ in places]


def _reread(home: GitHome, text: str, *, filters: SearchFilters) -> list[_Place]:
    """What SQLite's own ranking finds in the sections of every declared file, read from Git now."""
    wanted = scope(filters, NOTE_KINDS)
    sections: list[tuple[_Place, str]] = []
    for project in home.projects:
        checkout = open_checkout(home, project).unwrap()
        for path, file in checkout.files.items():
            read = read_text(checkout, file).unwrap()
            day = read.status_day or last_change(checkout, path).unwrap().day
            if accepts(wanted, workspace=None, collection="git", tags=read.tags, day=day):
                sections.extend(
                    ((path, read.title, part.heading), part.text) for part in read.sections
                )
    with closing(sqlite3.connect(":memory:")) as words:
        _ = words.execute(
            "CREATE VIRTUAL TABLE t USING fts5(text, tokenize='porter unicode61 remove_diacritics 2')"
        )
        _ = words.executemany(
            "INSERT INTO t (rowid, text) VALUES (?, ?)",
            enumerate(content for _, content in sections),
        )
        match = " OR ".join(f'"{word}"' for word in text.split())
        rows = words.execute("SELECT rowid FROM t WHERE t MATCH ? ORDER BY rank, rowid", (match,))
        ranked = [sections[int(number)][0] for (number,) in rows.fetchall()]
    best: dict[str, _Place] = {}
    for place in ranked:
        _ = best.setdefault(place[0], place)
    return list(best.values())


TEA = "# Tea\n\n## Why\nBags taste flat.\n\n## Choice\nOffer mint tea.\n"
COFFEE = "# Coffee\n\nStatus: accepted (2026-11-20)\n\nOffer coffee, never mint.\n"
GARDEN = "Mint grows by the wall, and more mint by the gate.\n"
COMMITS: dict[str, tuple[str, dict[str, str | None]]] = {
    "first": ("2026-11-01", {"decisions/a.md": TEA, "decisions/b.md": COFFEE}),
    "edited": ("2026-11-02", {"decisions/a.md": TEA.replace("mint tea", "coffee")}),
    "moved": ("2026-11-03", {"decisions/a.md": None, "decisions/z.md": GARDEN}),
    "superseded": (
        "2026-11-04",
        {"decisions/z.md": GARDEN, "decisions/b.md": COFFEE.replace("accepted", "superseded")},
    ),
    "first again": (
        "2026-11-05",
        {"decisions/a.md": TEA, "decisions/b.md": COFFEE, "decisions/z.md": None},
    ),
}
"""Each on top of the one before. The last holds the files of the first, changed on another day."""
FILTERS = {
    "search": SearchFilters(),
    "dated search": SearchFilters(since=date(2026, 11, 2), until=date(2026, 11, 21)),
}


def _orders(longest: int) -> list[tuple[str, ...]]:
    """Every order of up to `longest` steps, each a move of the branch or a search. A commit, a
    reset and a pull are all such moves."""
    steps = (*COMMITS, *FILTERS)
    return [order for length in range(1, longest + 1) for order in product(steps, repeat=length)]


def _check_orders(folder: Path, *, orders: list[tuple[str, ...]]) -> None:
    repository = Repository(folder / "projects")
    commits: dict[str, str] = {}
    for name, (day, files) in COMMITS.items():
        repository.day = day
        commits[name] = repository.commit(files)

    def move(name: str) -> None:
        _ = repository.git("update-ref", PROJECT.ref, commits[name])

    def answers(find: Callable[[str, SearchFilters], list[_Place]]) -> list[list[_Place]]:
        return [find(text, filters) for text in ("mint", "coffee") for filters in FILTERS.values()]

    expected: dict[str, list[list[_Place]]] = {}
    for name in commits:
        move(name)
        expected[name] = answers(
            lambda text, filters: _reread(repository.home, text, filters=filters)
        )
    assert len({str(found) for found in expected.values()}) == len(COMMITS)

    with open_session(folder) as store:

        def find(text: str, filters: SearchFilters) -> list[_Place]:
            return _found(store.session, repository.home, text=text, filters=filters)

        for order in orders:
            for file in folder.glob(f"{INDEX_FILE}*"):
                file.unlink()
            move("first")
            for step in order:
                if step in FILTERS:
                    _ = find("mint", FILTERS[step])
                else:
                    move(step)
            [*_, at] = ("first", *(step for step in order if step in COMMITS))
            assert answers(find) == expected[at], order


@pytest.mark.parametrize(("spare", "longest"), [(git_words.SPARE_DOCS, 3), (0, 2)])
def test_after_any_order_of_commits_and_searches_an_answer_is_that_of_a_full_reread(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spare: int, longest: int
) -> None:
    """With no spare texts allowed, the index also starts over again and again."""
    monkeypatch.setattr(git_words, "SPARE_DOCS", spare)
    _check_orders(tmp_path, orders=_orders(longest))


def test_a_search_reads_only_files_with_new_content(
    session: Session, repository: Repository
) -> None:
    """The promise that makes it fast. Git no longer has the first file's content, which shows that
    the file was not read again."""
    _ = repository.commit({"decisions/a.md": TEA})
    assert _paths(_found(session, repository.home, text="mint")) == ["decisions/a.md"]
    _ = repository.commit({"decisions/z.md": GARDEN})
    blob = repository.git("rev-parse", "HEAD:decisions/a.md")
    (repository.folder / ".git/objects" / blob[:2] / blob[2:]).unlink()
    found = _paths(_found(session, repository.home, text="mint"))
    assert sorted(found) == ["decisions/a.md", "decisions/z.md"]


def test_a_replaced_object_is_followed_at_the_same_commit(
    session: Session, repository: Repository
) -> None:
    """`git replace` gives a file another content under the same id."""
    _ = repository.commit({"decisions/a.md": TEA, "decisions/z.md": GARDEN})
    assert len(_found(session, repository.home, text="mint")) == 2
    names = [repository.git("rev-parse", f"HEAD:decisions/{name}.md") for name in ("z", "a")]
    _ = repository.git("replace", *names)
    assert _paths(_found(session, repository.home, text="tea")) == [
        "decisions/a.md",
        "decisions/z.md",
    ]
    _ = repository.git("replace", "-d", names[0])
    assert _paths(_found(session, repository.home, text="tea")) == ["decisions/a.md"]


def test_a_date_follows_a_clone_that_is_cut_short_at_the_same_commit(
    session: Session, repository: Repository
) -> None:
    """The oldest commit a shallow clone has counts as the last change of every file in it."""
    _ = repository.commit({"decisions/a.md": TEA})
    repository.day = "2026-12-01"
    commit = repository.commit({"decisions/z.md": GARDEN})
    december = SearchFilters(since=date(2026, 12, 1))

    def paths() -> set[str]:
        return set(_paths(_found(session, repository.home, text="mint", filters=december)))

    assert paths() == {"decisions/z.md"}
    shallow = repository.folder / ".git/shallow"
    _ = shallow.write_text(f"{commit}\n")
    assert paths() == {"decisions/a.md", "decisions/z.md"}
    shallow.unlink()
    assert paths() == {"decisions/z.md"}


def test_an_answer_holds_when_another_search_changes_the_index_meanwhile(
    *, tmp_path: Path, repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other one sees a later commit and starts the index over, while this one reads Git."""
    first = repository.commit({"decisions/a.md": TEA, "decisions/b.md": COFFEE})
    later = {"decisions/a.md": TEA.replace("mint", "herb"), "decisions/b.md": None}
    second = repository.commit({**later, "decisions/z.md": GARDEN})
    monkeypatch.setattr(git_words, "SPARE_DOCS", 0)
    with open_session(tmp_path) as store, open_session(tmp_path) as other:
        for commit in (second, first):
            _ = repository.git("update-ref", PROJECT.ref, commit)
            _ = _found(store.session, repository.home, text="mint")
        _ = repository.git("reset", "-q", "--hard", first)
        third = repository.commit({"decisions/c.md": "Mint ice.\n"})
        interrupted: list[str] = []

        def read_late(checkout: Checkout, file: GitFile) -> Result[GitText, CheckoutUnavailable]:
            if not interrupted:
                interrupted.append(file.path)
                _ = repository.git("update-ref", PROJECT.ref, second)
                assert _paths(_found(other.session, repository.home, text="mint")) == [
                    "decisions/z.md"
                ]
                _ = repository.git("update-ref", PROJECT.ref, third)
            return read_text(checkout, file)

        monkeypatch.setattr(git_words, "read_text", read_late)
        found = _found(store.session, repository.home, text="mint")
        assert interrupted == ["decisions/c.md"]
        assert set(_paths(found)) == {"decisions/a.md", "decisions/b.md", "decisions/c.md"}
        assert found == _reread(repository.home, "mint", filters=SearchFilters())


def _sections_held(folder: Path) -> tuple[int, int]:
    """The files in the index, and every text it was ever given since it last started over."""
    with closing(sqlite3.connect(folder / INDEX_FILE)) as index:
        [[files]] = index.execute("SELECT count(*) FROM files").fetchall()
        [[texts]] = index.execute("SELECT count(*) FROM words_docsize").fetchall()
        return files, texts


def test_programs_that_declare_other_files_of_one_project_share_one_index(
    *, tmp_path: Path, session: Session, repository: Repository
) -> None:
    acts = (GitPaths(GitKind.STORY, "acts", ".dialogue"),)
    decisions = (GitPaths(GitKind.DECISION, "decisions"),)
    [act_home, decision_home] = [
        GitHome(repository.home.root, (replace(PROJECT, paths=paths),))
        for paths in (acts, decisions)
    ]
    _ = repository.commit({"decisions/a.md": TEA, "acts/one.dialogue": "~ pier\nKeeper: Mint?"})
    for _ in range(2):
        assert _paths(_found(session, act_home, text="mint")) == ["acts/one.dialogue"]
        assert _paths(_found(session, decision_home, text="mint")) == ["decisions/a.md"]
        assert _sections_held(tmp_path)[0] == 2


def test_texts_of_changed_and_deleted_files_never_pile_up(
    *, tmp_path: Path, session: Session, repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_words, "SPARE_DOCS", 3)
    for at in range(20):
        _ = repository.commit(
            {f"decisions/{at}.md": f"Mint tea {at}.", f"decisions/{at - 1}.md": None}
        )
        assert _paths(_found(session, repository.home, text="mint")) == [f"decisions/{at}.md"]
        files, texts = _sections_held(tmp_path)
        assert files == 1
        assert texts <= 2 * 1 + 3 + 1


@pytest.mark.parametrize(
    "harm",
    [
        lambda path: path.unlink(),
        lambda path: path.write_bytes(b"not a database, " * 1000),
        lambda path: path.write_bytes(path.read_bytes()[: 4096 * 2]),
    ],
    ids=["missing", "foreign", "cut-short"],
)
def test_an_index_that_is_missing_or_damaged_is_made_again(
    *, tmp_path: Path, repository: Repository, harm: Callable[[Path], object]
) -> None:
    _ = repository.commit({"decisions/a.md": TEA, "decisions/b.md": COFFEE})
    for _ in range(2):
        with open_session(tmp_path) as store:
            found = _found(store.session, repository.home, text="mint")
            assert found == _reread(repository.home, "mint", filters=SearchFilters())
        assert _sections_held(tmp_path) == (2, 3)
        _ = harm(tmp_path / INDEX_FILE)


def test_a_search_answers_when_the_index_file_cannot_be_used(
    *, tmp_path: Path, session: Session, repository: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(word_index, "LOCK_WAIT_SECONDS", 0.05)
    _ = repository.commit({"decisions/a.md": TEA})
    assert _paths(_found(session, repository.home, text="mint")) == ["decisions/a.md"]
    _ = repository.commit({"decisions/z.md": GARDEN})
    both = ["decisions/a.md", "decisions/z.md"]
    with closing(sqlite3.connect(tmp_path / INDEX_FILE, autocommit=True)) as other:
        _ = other.execute("BEGIN IMMEDIATE")
        assert sorted(_paths(_found(session, repository.home, text="mint"))) == both
    for file in tmp_path.glob(f"{INDEX_FILE}*"):
        file.unlink()
    (tmp_path / INDEX_FILE).mkdir()
    assert sorted(_paths(_found(session, repository.home, text="mint"))) == both


def test_nobody_can_read_the_index_who_cannot_read_the_store(
    *, tmp_path: Path, session: Session, repository: Repository
) -> None:
    _ = repository.commit({"decisions/a.md": TEA})
    for mode in (0o600, 0o644, 0o600):
        (tmp_path / DB_FILE).chmod(mode)
        _ = _found(session, repository.home, text="mint")
        assert (tmp_path / INDEX_FILE).stat().st_mode & 0o777 == mode
