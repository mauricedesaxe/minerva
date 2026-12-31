"""The workspaces plan, on index runs across workspaces: a run of some workspaces leaves the
others' namespaces alone, the namespace from before workspaces goes only after a whole run, a reset
that broke off keeps its mark, and undeclared Git projects' namespaces go."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from returns.result import Failure, Success
from sqlalchemy import update

from lazar_library import shared_namespace
from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.git_index import upsert_rows
from lazar_library.index_reset import Reset, start_reset, unfinished_reset
from lazar_library.namespace import Namespaces
from lazar_library.runs import index_all
from lazar_library.search import SearchProblem, search
from lazar_library.store import open_session, write
from lazar_library.store_moves import move
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.git_repository import PROJECT, Repository
from tests.host import LIBRARY
from tests.index_runs import STRAY, held_rows, run_index
from tests.library_namespace import MemoryService
from tests.workspace_notes import DECISION, ROSES, TEA, save


def test_a_rebuild_of_one_workspace_leaves_the_others_searchable(tmp_path: Path) -> None:
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        _ = run_index(session, service, gemini=gemini, home=home)
        held = held_rows(service)
        service.held["tea-notes.workspace.garden"].rows["record:99"] = STRAY

        run = run_index(
            session, service, gemini=gemini, home=home, rebuild=True, workspaces={"garden"}
        )

        assert (run.stopped, run.pending, run.embedded) == (None, 0, 0)
        assert held_rows(service) == held
        assert gemini.calls == 1


def test_the_namespace_from_before_workspaces_goes_only_after_a_whole_run(tmp_path: Path) -> None:
    """Until then it is the copy a run that breaks off copies from again."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": DECISION})
    service, gemini = MemoryService(), FakeGemini()
    data_dir = tmp_path / "store"
    data_dir.mkdir()
    with open_session(data_dir) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        _ = run_index(session, service, gemini=gemini, home=repository.home)
        older = service.namespace("tea-notes")
        for name in (
            "tea-notes.workspace.shared",
            "tea-notes.workspace.garden",
            f"tea-notes.git.{PROJECT.name}",
        ):
            held = service.held.pop(name)
            older.rows |= held.rows
            older.known_attributes |= held.known_attributes
        before = dict(older.rows)
        with write(session):
            _ = session.execute(update(Record).values(indexed_version=0, indexed_workspace=None))
        calls = gemini.calls

        scoped = run_index(
            session, service, gemini=gemini, home=repository.home, workspaces={"garden"}
        )
        assert (scoped.stopped, scoped.pending) == (None, 0)
        assert (older.emptied, older.rows) == (0, before)

        service.namespace("tea-notes.workspace.shared").failing_writes.add(1)
        broken = run_index(session, service, gemini=gemini, home=repository.home)
        assert broken.stopped is not None
        assert (older.emptied, older.rows) == (0, before)

        whole = run_index(session, service, gemini=gemini, home=repository.home)
        assert (whole.stopped, whole.pending, older.emptied) == (None, 0, 1)
        assert gemini.calls == calls
        project = service.held[f"tea-notes.git.{PROJECT.name}"].rows
        assert project == {key: row for key, row in before.items() if key.startswith("git:")}


LONG = DECISION + "\n## Why\n\nGuests ask for it.\n\n## Later\n\nTry green tea.\n"
"""A decision in more sections than `DECISION`."""


def _upgraded(tmp_path: Path, text: str) -> tuple[Repository, GitHome, MemoryService, Path]:
    """A project indexed into its own namespace, whose rows are then put back where a library
    kept them before workspaces, as an index before the upgrade left them."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": text})
    home = GitHome(repository.home.root, (replace(PROJECT, workspaces=("garden",)),))
    service, data_dir = MemoryService(), tmp_path / "store"
    data_dir.mkdir()
    with open_session(data_dir) as store:
        save(store.session, ROSES, workspace="garden")
        _ = run_index(store.session, service, gemini=FakeGemini(), home=home)
    older, held = service.namespace("tea-notes"), service.held.pop(_PROJECT_NAMESPACE)
    older.rows |= held.rows
    older.known_attributes |= held.known_attributes
    return repository, home, service, data_dir


_PROJECT_NAMESPACE = f"tea-notes.git.{PROJECT.name}"


@pytest.mark.parametrize(
    "edit", [LONG.replace("Mint", "Green"), DECISION], ids=["edited", "shortened"]
)
def test_a_git_edit_indexed_since_the_upgrade_outlasts_the_next_copy(
    tmp_path: Path, edit: str
) -> None:
    """Until a whole run retires the namespace from before workspaces, each run copies from it
    again, but never into a file the project's own namespace already holds, so neither an edit
    nor the sections a shorter version dropped come back."""
    repository, home, service, data_dir = _upgraded(tmp_path, LONG)
    gemini = FakeGemini()
    _ = repository.commit({"decisions/search.md": edit})
    with open_session(data_dir) as store:
        session = store.session
        edited = run_index(session, service, gemini=gemini, home=home, workspaces={"garden"})
        assert (edited.stopped, edited.git[PROJECT.name].indexed) == (None, 1)
        after_edit = dict(service.held[_PROJECT_NAMESPACE].rows)
        calls = gemini.calls

        again = run_index(session, service, gemini=gemini, home=home, workspaces={"garden"})

        assert (again.stopped, again.git[PROJECT.name].indexed) == (None, 0)
        assert gemini.calls == calls
        assert service.held[_PROJECT_NAMESPACE].rows == after_edit


def test_a_file_split_across_two_listing_pages_is_copied_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of the old namespace can end partway through a file. The file is copied whole, so
    the index finds it current and embeds nothing."""
    monkeypatch.setattr(shared_namespace, "LISTING_PAGE", 3)
    _, home, service, data_dir = _upgraded(tmp_path, LONG)
    before = service.held["tea-notes"].rows
    assert len(before) > 3
    gemini = FakeGemini()
    with open_session(data_dir) as store:
        run = run_index(store.session, service, gemini=gemini, home=home, workspaces={"garden"})
    assert (run.stopped, run.git[PROJECT.name].indexed, gemini.calls) == (None, 0, 0)
    assert service.held[_PROJECT_NAMESPACE].rows == before


def test_a_copy_that_broke_off_before_a_files_first_row_is_finished_without_gemini(
    tmp_path: Path,
) -> None:
    """The copy sends a file's other rows, then its first row, and broke off between the two. The
    next run copies the first row, which still vouches for the file Git holds, and embeds nothing."""
    _, home, service, data_dir = _upgraded(tmp_path, LONG)
    before = service.held["tea-notes"].rows
    destination = service.namespace(_PROJECT_NAMESPACE)
    destination.failing_writes.add(2)
    gemini = FakeGemini()
    with open_session(data_dir) as store:
        session = store.session
        broken = run_index(session, service, gemini=gemini, home=home, workspaces={"garden"})
        assert broken.stopped is not None
        assert destination.rows
        assert not any(key.endswith("#0") for key in destination.rows)

        mended = run_index(session, service, gemini=gemini, home=home, workspaces={"garden"})

    assert (mended.stopped, mended.git[PROJECT.name].indexed, gemini.calls) == (None, 0, 0)
    assert destination.rows == before


def test_a_git_edit_that_broke_off_after_the_upgrade_is_finished_from_git(tmp_path: Path) -> None:
    """An edit sent but for the first row, which vouches for the file, then Git going back to the
    version from before the upgrade: the old first row is not copied in beside the edited rows, so
    the next run sends the file again as Git has it."""
    repository, home, service, data_dir = _upgraded(tmp_path, LONG)
    before = {
        key: (row["content"], row["blob"]) for key, row in service.held["tea-notes"].rows.items()
    }
    _ = repository.commit({"decisions/search.md": LONG.replace("ask for", "love")})
    destination = service.namespace(_PROJECT_NAMESPACE)
    # Two copy writes, then the edit's own: its first row out, the rest in, a trim, its first row.
    destination.failing_writes.add(6)
    with open_session(data_dir) as store:
        session = store.session
        broken = run_index(session, service, gemini=FakeGemini(), home=home, workspaces={"garden"})
        assert broken.stopped is not None
        assert not any(key.endswith("#0") for key in destination.rows)
        _ = repository.commit({"decisions/search.md": LONG})

        mended = run_index(session, service, gemini=FakeGemini(), home=home, workspaces={"garden"})

    assert (mended.stopped, mended.git[PROJECT.name].indexed) == (None, 1)
    rows = service.held[_PROJECT_NAMESPACE].rows
    assert {key: (row["content"], row["blob"]) for key, row in rows.items()} == before


def test_a_reset_that_broke_off_keeps_its_mark_until_a_run_finishes_it(tmp_path: Path) -> None:
    """A restored store whose workspace namespace is gone, beside another that ran ahead of it:
    when emptying the second fails, the next ordinary run still empties it."""
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, ROSES, workspace="garden")
        _ = run_index(session, service, gemini=gemini, home=home)
        ahead = service.namespace("tea-notes.workspace.shared")
        assert isinstance(upsert_rows(ahead, [STRAY]), Success)
        _ = service.held.pop("tea-notes.workspace.garden")
        ahead.failing_writes.add(ahead.writes + 1)

        broken = run_index(session, service, gemini=gemini, home=home, rebuild=True)
        assert broken.stopped is not None
        assert unfinished_reset(session) == Reset(None)

        finished = run_index(session, service, gemini=gemini, home=home)
        assert (finished.stopped, finished.pending) == (None, 0)
        assert held_rows(service) == {"tea-notes.workspace.garden": ["record:1"]}


def test_an_ordinary_run_finishes_a_broken_rebuild_of_one_workspace_only(tmp_path: Path) -> None:
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        _ = run_index(session, service, gemini=gemini, home=home)
        shared = service.namespace("tea-notes.workspace.shared")
        garden = service.namespace("tea-notes.workspace.garden")
        garden.failing_writes.add(garden.writes + 1)
        broken = run_index(
            session, service, gemini=gemini, home=home, rebuild=True, workspaces={"garden"}
        )
        assert broken.stopped is not None
        assert "run `index --workspace garden` again" in broken.stopped
        writes = shared.writes

        finished = run_index(session, service, gemini=gemini, home=home)

        assert (finished.stopped, finished.pending) == (None, 0)
        assert shared.writes == writes
        assert held_rows(service) == {
            "tea-notes.workspace.garden": ["record:2"],
            "tea-notes.workspace.shared": ["record:1"],
        }


def test_a_rebuild_of_where_a_note_moved_to_takes_it_out_of_where_it_was(tmp_path: Path) -> None:
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        _ = run_index(session, service, gemini=gemini, home=home)
        assert isinstance(
            move(session, "note", key=TEA.key, source=SHARED, target="garden", request_key="m"),
            Success,
        )

        run = run_index(
            session, service, gemini=gemini, home=home, rebuild=True, workspaces={"garden"}
        )

        assert (run.stopped, run.pending) == (None, 0)
        assert held_rows(service) == {"tea-notes.workspace.garden": ["record:1"]}


def test_a_whole_run_deletes_only_this_librarys_undeclared_git_projects(tmp_path: Path) -> None:
    """A namespace named like a Git project's that holds records is another library's workspace.
    A project's name is read back from its namespace's, a dot in it included."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": DECISION})
    dotted = GitHome(repository.home.root, (replace(PROJECT, name="release.docs"),))
    service, gemini = MemoryService(), FakeGemini()
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        _ = run_index(session, service, gemini=gemini, home=dotted)
        assert isinstance(upsert_rows(service.namespace("tea-notes.git.x"), [STRAY]), Success)
        name = "tea-notes.git.release_2edocs"
        nothing = GitHome(repository.home.root, ())

        _ = run_index(session, service, gemini=gemini, home=nothing, workspaces={SHARED})
        assert name in held_rows(service)

        whole = run_index(session, service, gemini=gemini, home=nothing)
        assert whole.stopped is None
        assert sorted(held_rows(service)) == ["tea-notes.git.x", "tea-notes.workspace.shared"]


def test_a_namespace_from_before_workspaces_another_library_could_own_is_left_alone(
    tmp_path: Path,
) -> None:
    """With distinct index names, `team.workspace.hr` may be the library of that
    name's index from before workspaces, or the `hr` workspace of the library `team`. Neither
    library copies from it or deletes it, and their new namespaces never meet."""
    service, gemini = MemoryService(), FakeGemini()
    assert isinstance(upsert_rows(service.namespace("team.workspace.hr"), [STRAY]), Success)
    namespaces = Namespaces(service, "team.workspace.hr")
    target = SearchIndex(namespaces, GeminiClient("test", post=gemini), dims=4)
    with open_session(tmp_path) as store:
        save(store.session, TEA, workspace=SHARED)
        run = index_all(store.session, target, library=LIBRARY, max_usd=Decimal(1))
    assert (run.stopped, run.pending) == (None, 0)
    assert held_rows(service) == {
        "team.workspace.hr": ["record:99"],
        "team.workspace.hr.workspace.shared": ["record:1"],
    }
    assert service.held["team.workspace.hr"].emptied == 0
    assert Namespaces(service, "team").children("workspace") == ["hr"]
    assert namespaces.children("workspace") == [SHARED]


def test_a_library_name_too_long_for_its_workspaces_stops_before_any_write(tmp_path: Path) -> None:
    """A 120-character namespace served a library before workspaces; with `.workspace.shared` after
    it, TurboPuffer would refuse the name. Index and search say so, and nothing is written."""
    service = MemoryService()
    long = "a" * 120
    older = service.namespace(long)
    assert isinstance(upsert_rows(older, [STRAY]), Success)
    writes = older.writes
    namespaces = Namespaces(service, long)
    with open_session(tmp_path) as store:
        save(store.session, TEA, workspace=SHARED)
        target = SearchIndex(namespaces, GeminiClient("test", post=FakeGemini()), dims=4)
        run = index_all(store.session, target, library=LIBRARY, max_usd=Decimal(1))
        found = search(store.session, namespaces, catalog=LIBRARY.catalog, text="mint", top_k=3)
    assert run.stopped is not None
    assert f"{long}.workspace.shared would be longer" in run.stopped
    assert isinstance(found, Failure)
    assert found.failure().code == SearchProblem.INDEX_UNCONFIGURED
    assert (list(service.held), older.writes) == ([long], writes)


def test_a_scoped_run_stops_before_any_write_for_a_long_name_it_would_reach(tmp_path: Path) -> None:
    """A note moved to shared from a workspace whose name was short enough under a shorter library
    name: a run of shared alone would take its rows out of the old workspace's namespace, so the
    run stops before it writes anything."""
    service = MemoryService()
    left = "garden_beds_by_the_wall"
    namespaces = Namespaces(service, "a" * 100)
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        with write(session):
            _ = session.execute(update(Record).values(indexed_version=1, indexed_workspace=left))
        target = SearchIndex(namespaces, GeminiClient("test", post=FakeGemini()), dims=4)
        run = index_all(session, target, library=LIBRARY, max_usd=Decimal(1), workspaces={SHARED})
    assert run.stopped is not None
    assert f"{'a' * 100}.workspace.{left} would be longer" in run.stopped
    assert service.held == {}


def test_a_scoped_run_passes_by_a_long_workspace_it_never_reaches(tmp_path: Path) -> None:
    """A note never indexed, in a workspace too long for the library's name: a run of shared alone
    neither sends it nor looks for its namespace, so it indexes shared."""
    service = MemoryService()
    namespaces = Namespaces(service, "a" * 100)
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden_beds_by_the_wall")
        target = SearchIndex(namespaces, GeminiClient("test", post=FakeGemini()), dims=4)
        run = index_all(session, target, library=LIBRARY, max_usd=Decimal(1), workspaces={SHARED})
    assert run.stopped is None
    assert held_rows(service) == {f"{'a' * 100}.workspace.shared": ["record:1"]}


def test_an_unfinished_rebuild_of_a_long_workspace_stops_only_a_run_that_reaches_it(
    tmp_path: Path,
) -> None:
    """A rebuild asked under a shorter library name, of a workspace with no notes, broke off. A
    run of every workspace would empty it, so it stops before writing anything; a run of shared
    does not reach it and indexes shared."""
    service = MemoryService()
    left = "garden_beds_by_the_wall"
    namespaces = Namespaces(service, "a" * 100)
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        start_reset(session, workspaces={left})
        target = SearchIndex(namespaces, GeminiClient("test", post=FakeGemini()), dims=4)
        whole = index_all(session, target, library=LIBRARY, max_usd=Decimal(1))
        assert whole.stopped is not None
        assert f"{'a' * 100}.workspace.{left} would be longer" in whole.stopped
        assert service.held == {}
        scoped = index_all(
            session, target, library=LIBRARY, max_usd=Decimal(1), workspaces={SHARED}
        )
    assert scoped.stopped is None
    assert held_rows(service) == {f"{'a' * 100}.workspace.shared": ["record:1"]}
