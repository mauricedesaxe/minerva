"""The shared library's plan: a server reads declared Git files from its own clones, and an answer
names the commit that was searched and when it was last fetched."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from returns.result import Success

from lazar_library.git_files import GitHome, GitPaths, GitProject, open_checkout
from lazar_library.library import Library
from lazar_library.metadata import GitKind
from lazar_library.serving.clones import Clones
from lazar_library.serving.options import Limits
from lazar_library.serving.server_file import beside
from lazar_library.store import DB_FILE
from tests.git_repository import Repository
from tests.served import TEA, serving, token_for

NOON = datetime(2026, 12, 31, 12, tzinfo=UTC)


class Upstream:
    """Where people push, and a server's own copy of it."""

    def __init__(self, folder: Path) -> None:
        self.folder: Path = folder
        self.origin: Repository = Repository(folder / "origin")
        self.first: str = self.write("Rinse the pot with hot water.")
        self.clock: datetime = NOON

    def write(self, text: str) -> str:
        return self.origin.commit({"decisions/water.md": f"# Water\n\n{text}\n"})

    def clone(self, *how: str, ref: str) -> Clones:
        _ = self.origin.git("clone", "-q", *how, str(self.origin.folder), str(self.folder / "copy"))
        project = GitProject("teapot", "copy", ref, (GitPaths(GitKind.DECISION, "decisions"),))
        return Clones(
            GitHome(self.folder, (project,)), beside(self.folder, DB_FILE), lambda: self.clock
        )


@pytest.fixture
def upstream(tmp_path: Path) -> Upstream:
    return Upstream(tmp_path)


def _commit(clones: Clones) -> str:
    opened = open_checkout(clones.home, clones.home.projects[0])
    assert isinstance(opened, Success), opened
    commit: str = opened.unwrap().commit
    return commit


@pytest.mark.parametrize(
    ("how", "ref"),
    [
        ((), "refs/remotes/origin/main"),
        (("--bare",), "refs/heads/main"),
        (("--mirror",), "refs/heads/main"),
    ],
)
def test_a_fetch_moves_the_ref_that_is_read_and_a_failed_one_is_not_called_fresh(
    upstream: Upstream, *, how: tuple[str, ...], ref: str
) -> None:
    clones = upstream.clone(*how, ref=ref)
    assert clones.fetched()["teapot"] == (None, None)
    second = upstream.write("Never boil the water twice.")
    assert _commit(clones) == upstream.first

    assert clones.fetch() == {}
    assert _commit(clones) == second
    assert clones.fetched()["teapot"] == (NOON.isoformat(), None)

    _ = upstream.origin.folder.rename(upstream.folder / "gone")
    upstream.clock = NOON + timedelta(minutes=5)
    assert "does not appear to be a git repository" in clones.fetch()["teapot"]
    assert _commit(clones) == second
    assert clones.fetched()["teapot"] == (NOON.isoformat(), upstream.clock.isoformat())

    _ = (upstream.folder / "gone").rename(upstream.origin.folder)
    assert clones.fetch() == {}
    assert clones.fetched()["teapot"] == (upstream.clock.isoformat(), None)


def test_a_fetch_never_moves_a_branch_that_somebody_works_on(upstream: Upstream) -> None:
    clones = upstream.clone(ref="refs/heads/main")
    _ = upstream.write("Never boil the water twice.")
    assert clones.fetch() == {}
    assert _commit(clones) == upstream.first
    assert clones.fetched()["teapot"] == (None, None)


def test_a_git_hit_names_the_commit_searched_and_when_it_was_fetched(upstream: Upstream) -> None:
    clones = upstream.clone("--bare", ref="refs/heads/main")
    _ = clones.fetch()
    data_dir = upstream.folder
    with serving(
        data_dir, library=Library(git=clones.home), limits=Limits(fetch_minutes=0)
    ) as caller:
        token = token_for(data_dir, "ada")
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        found = caller.call(token, "search", arguments={"query": "rinse hot water"}).body
        status = caller.call(token, "index_status", arguments={}).body
    commit = _commit(clones)
    fetched = clones.fetched()["teapot"].at
    assert fetched is not None
    [hit] = found["hits"] if isinstance(found["hits"], list) else []
    assert isinstance(hit, dict)
    assert (hit["home"], hit["searched_commit"], hit["fetched_at"]) == ("git", commit, fetched)
    assert status["git"] == {
        "teapot": {
            "commit": commit,
            "unavailable": None,
            "fetched_at": fetched,
            "fetch_failed_at": None,
        }
    }
