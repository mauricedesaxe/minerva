"""The workspaces plan: each workspace and each declared Git project has a TurboPuffer namespace of
its own, a moved note follows its workspace there for free, and an index from before workspaces is
emptied into the new namespaces without embedding anything again."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from returns.result import Success
from sqlalchemy import update
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.runs import IndexRun, index_all
from lazar_library.search import Catalog, GitHit, RecordHit, search
from lazar_library.store import open_session, write
from lazar_library.store_moves import move
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.git_repository import PROJECT, Repository
from tests.host import LIBRARY
from tests.library_namespace import MemoryService
from tests.workspace_notes import DECISION, ROSES, TEA, save


def _index(
    session: Session, service: MemoryService, *, gemini: FakeGemini, home: GitHome
) -> IndexRun:
    target = SearchIndex(service.index, GeminiClient("test", post=gemini), dims=4)
    library = replace(LIBRARY, git=home)
    return index_all(session, target, library=library, max_usd=Decimal(1))


def _held(service: MemoryService) -> dict[str, list[str]]:
    return {name: sorted(held.rows) for name, held in service.held.items() if held.rows}


def test_a_moved_note_leaves_its_old_namespace_without_being_embedded_again(
    tmp_path: Path,
) -> None:
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        first = _index(session, service, gemini=gemini, home=home)
        assert (first.embedded, first.pending) == (2, 0)
        ids = {key: f"record:{number}" for number, key in enumerate((TEA.key, ROSES.key), 1)}
        assert _held(service) == {
            "tea-notes.workspace.shared": [ids[TEA.key]],
            "tea-notes.workspace.garden": [ids[ROSES.key]],
        }

        moved = move(
            session, "note", key=TEA.key, source=SHARED, target="garden", request_key="move"
        )
        assert isinstance(moved, Success)
        second = _index(session, service, gemini=gemini, home=home)
        assert (second.embedded, second.upserted, second.pending) == (0, 1, 0)
        assert gemini.calls == 1
        assert _held(service) == {"tea-notes.workspace.garden": sorted(ids.values())}

        def keys(*workspaces: str) -> list[int]:
            filters = SearchFilters(workspaces=workspaces)
            answer = search(
                session,
                service.index,
                catalog=LIBRARY.catalog,
                text="mint",
                top_k=10,
                filters=filters,
            ).unwrap()
            return [hit.record_id for hit in answer.hits if isinstance(hit, RecordHit)]

        assert keys(SHARED) == []
        assert keys("garden") == [1]


def test_an_index_from_before_workspaces_is_emptied_into_the_new_namespaces(
    tmp_path: Path,
) -> None:
    """The rows an older version kept in the library's one namespace are moved with their vectors:
    Git rows to their project's namespace, and records sent again from the store's own vectors."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": DECISION})
    service, gemini = MemoryService(), FakeGemini()
    data_dir = tmp_path / "store"
    data_dir.mkdir()
    with open_session(data_dir) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        first = _index(session, service, gemini=gemini, home=repository.home)
        assert (first.embedded, first.git[PROJECT.name].indexed) == (1, 1)
        calls = gemini.calls
        older = service.namespace("tea-notes")
        for name in ("tea-notes.workspace.shared", f"tea-notes.git.{PROJECT.name}"):
            held = service.held.pop(name)
            older.rows |= held.rows
            older.known_attributes |= held.known_attributes
        before = dict(older.rows)
        with write(session):
            _ = session.execute(update(Record).values(indexed_version=0, indexed_workspace=None))

        second = _index(session, service, gemini=gemini, home=repository.home)
        assert (second.embedded, second.stopped, second.pending) == (0, None, 0)
        assert second.git[PROJECT.name].indexed == 0
        assert gemini.calls == calls
        assert older.emptied == 1
        assert older.rows == {}
        moved = service.held[f"tea-notes.git.{PROJECT.name}"].rows
        assert moved == {key: row for key, row in before.items() if key.startswith("git:")}
        assert list(service.held["tea-notes.workspace.shared"].rows) == ["record:1"]
        answer = search(
            session,
            service.index,
            catalog=replace(LIBRARY, git=repository.home).catalog,
            text="mint tea",
            top_k=10,
        ).unwrap()
        assert sorted(type(hit).__name__ for hit in answer.hits) == ["GitHit", "RecordHit"]
        assert any(isinstance(hit, GitHit) for hit in answer.hits)


def test_a_git_project_with_a_dot_in_its_name_keeps_its_rows_from_before(tmp_path: Path) -> None:
    """A name a project could have before workspaces still works: its namespace spells the dot."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": DECISION})
    home = GitHome(repository.home.root, (replace(PROJECT, name="release.docs"),))
    service, gemini = MemoryService(), FakeGemini()
    data_dir = tmp_path / "store"
    data_dir.mkdir()
    with open_session(data_dir) as store:
        session = store.session
        first = _index(session, service, gemini=gemini, home=home)
        assert first.git["release.docs"].indexed == 1
        older = service.namespace("tea-notes")
        held = service.held.pop("tea-notes.git.release_2edocs")
        older.rows |= held.rows
        older.known_attributes |= held.known_attributes
        calls = gemini.calls

        second = _index(session, service, gemini=gemini, home=home)

        assert (second.stopped, second.git["release.docs"].indexed) == (None, 0)
        assert gemini.calls == calls
        assert service.held["tea-notes.git.release_2edocs"].rows == held.rows
        assert older.emptied == 1


def test_a_git_project_is_read_only_by_searches_of_its_workspaces(tmp_path: Path) -> None:
    """A project that names workspaces is searched only with one of them, or with none asked. A
    project that names none is read by every search."""
    repository = Repository(tmp_path / "projects")
    _ = repository.commit({"decisions/search.md": DECISION})
    service, gemini = MemoryService(), FakeGemini()
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        for declared, expected in (
            ((), {None: 1, SHARED: 1, "garden": 1}),
            (("garden",), {None: 1, SHARED: 0, "garden": 1}),
        ):
            home = GitHome(repository.home.root, (replace(PROJECT, workspaces=declared),))
            _ = _index(session, service, gemini=gemini, home=home)
            catalog = replace(LIBRARY, git=home).catalog

            def pointers(workspace: str | None, catalog: Catalog = catalog) -> int:
                filters = SearchFilters(workspaces=None if workspace is None else (workspace,))
                answer = search(
                    session,
                    service.index,
                    catalog=catalog,
                    text="mint",
                    top_k=10,
                    filters=filters,
                ).unwrap()
                return sum(isinstance(hit, GitHit) for hit in answer.hits)

            assert {workspace: pointers(workspace) for workspace in expected} == expected, declared


def test_a_row_left_behind_by_a_moved_note_never_lowers_an_allowed_hit(tmp_path: Path) -> None:
    """The index still holds the moved note's row in its old workspace until the next run. The
    store refuses it before fusion, so the hits score as if the row were gone."""
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    mint = TEA.model_copy(update={"text": "Mint, mint and more mint tea."})
    roses = ROSES.model_copy(update={"text": "Water the roses beside the mint."})
    with open_session(tmp_path) as store:
        session = store.session
        save(session, mint, workspace=SHARED)
        save(session, roses, workspace=SHARED)
        _ = _index(session, service, gemini=gemini, home=home)
        moved = move(
            session, "note", key=mint.key, source=SHARED, target="garden", request_key="move"
        )
        assert isinstance(moved, Success)

        def scores() -> dict[int, float]:
            answer = search(
                session,
                service.index,
                catalog=LIBRARY.catalog,
                text="mint",
                top_k=10,
                vector=[1.0, 0.0, 0.0, 0.0],
                filters=SearchFilters(workspaces=(SHARED,)),
            ).unwrap()
            return {hit.record_id: hit.score for hit in answer.hits if isinstance(hit, RecordHit)}

        with_stale = scores()
        shared = service.held["tea-notes.workspace.shared"]
        shared.rows = {
            key: row for key, row in shared.rows.items() if row.get("parent", key) != "record:1"
        }
        assert with_stale == scores()
        assert list(with_stale) == [2]


def test_a_workspace_nothing_was_indexed_to_still_names_what_waits(tmp_path: Path) -> None:
    """Another workspace's namespace shows the index exists, so a search of the new workspace
    matches its waiting notes by word instead of asking for an index."""
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        _ = _index(session, service, gemini=gemini, home=home)
        save(session, ROSES, workspace="garden")
        answer = search(
            session,
            service.index,
            catalog=LIBRARY.catalog,
            text="roses",
            top_k=10,
            filters=SearchFilters(workspaces=("garden",)),
        ).unwrap()
        assert [
            (hit.record_id, str(hit.state)) for hit in answer.hits if isinstance(hit, RecordHit)
        ] == [(2, "pending")]
        assert answer.records.total == 1
