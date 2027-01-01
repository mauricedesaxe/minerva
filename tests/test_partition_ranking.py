from dataclasses import replace
from decimal import Decimal
from itertools import product
from pathlib import Path

from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitPaths
from lazar_library.git_index import index_git
from lazar_library.index import index_records
from lazar_library.metadata import GitKind
from lazar_library.saving import put_record
from lazar_library.search import GitHit, RecordHit, search
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini
from tests.git_repository import Repository
from tests.host import CATALOG, LIBRARY
from tests.library_namespace import MemoryService


def test_a_match_does_not_jump_to_first_place_in_its_own_namespace(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repos")
    _ = repo.commit(
        {
            "decisions/specific.md": "# Aurora camera alignment\n\nAlign the aurora camera lens.",
            "guides/general.md": "# Camera\n\nBuy a new camera bag before travelling.",
        }
    )
    specific = GitPaths(GitKind.DECISION, "decisions")
    general = GitPaths(GitKind.DECISION, "guides")
    [project] = repo.home.projects
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    near = [1.0, 0.0, 0.0, 0.0]
    baseline: dict[tuple[str, bool], list[int | str]] = {}
    for separate_notes, separate_git in product((False, True), repeat=2):
        folder = tmp_path / f"{separate_notes}-{separate_git}"
        folder.mkdir()
        projects = (
            (replace(project, paths=(specific,)), replace(project, name="other", paths=(general,)))
            if separate_git
            else (replace(project, paths=(specific, general)),)
        )
        catalog = replace(CATALOG, git=replace(repo.home, projects=projects))
        service = MemoryService()
        target = SearchIndex(service.index, client, dims=4)
        with open_session(folder) as store:
            for i in range(42):
                note = RecordInput(
                    collection="note",
                    key=f"idea:{i}",
                    title="Aurora camera alignment",
                    text=(
                        "Aurora camera alignment."
                        if i == 0
                        else f"Align the aurora camera for observation {i}."
                    ),
                    data={"kind": "idea"},
                )
                _ = put_record(
                    store.session,
                    note,
                    collections=LIBRARY.collections,
                    request_key=str(i),
                    workspace="team" if separate_notes and i == 0 else "shared",
                ).unwrap()
            _ = index_records(
                store.session, target, searchable=catalog.searchable, max_usd=Decimal(1)
            ).unwrap()
            _ = index_git(target, catalog.git, max_usd=Decimal(1)).unwrap()
            for child in service.held.values():
                for row in child.rows.values():
                    row["vector"] = (
                        [0.0, 1.0, 0.0, 0.0] if row.get("path") == "guides/general.md" else near
                    )
            for text, vector in (
                ("aurora camera alignment", None),
                ("", near),
                ("aurora camera alignment", near),
            ):
                answer = search(
                    store.session,
                    service.index,
                    catalog=catalog,
                    text=text,
                    top_k=10,
                    vector=vector,
                ).unwrap()
                ranked = [
                    hit.record_id if isinstance(hit, RecordHit) else hit.pointer.path
                    for hit in answer.hits
                ]
                assert ranked == baseline.setdefault((text, vector is not None), ranked)
                assert 1 in ranked
                assert [hit.pointer.path for hit in answer.hits if isinstance(hit, GitHit)] == [
                    "decisions/specific.md"
                ], (separate_notes, separate_git, text, vector)


def test_keyword_search_keeps_the_providers_order_of_notes(tmp_path: Path) -> None:
    for with_other_workspace in (False, True):
        folder = tmp_path / str(with_other_workspace)
        folder.mkdir()
        service = MemoryService()
        client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
        target = SearchIndex(service.index, client, dims=4)
        notes = [
            ("shared", "Compare the mini PC for noise, memory, temperature and power draw."),
            ("shared", "Mini PC."),
        ]
        if with_other_workspace:
            notes.append(("team", "Mini PC buyers compared prices at three stores yesterday."))
        with open_session(folder) as store:
            for i, (workspace, text) in enumerate(notes):
                _ = put_record(
                    store.session,
                    RecordInput(
                        collection="note",
                        key=f"idea:{i}",
                        title="",
                        text=text,
                        data={"kind": "idea"},
                    ),
                    collections=LIBRARY.collections,
                    request_key=str(i),
                    workspace=workspace,
                ).unwrap()
            _ = index_records(
                store.session, target, searchable=CATALOG.searchable, max_usd=Decimal(1)
            ).unwrap()
            answer = search(
                store.session, service.index, catalog=CATALOG, text="mini PC", top_k=10
            ).unwrap()
            ids = [hit.record_id for hit in answer.hits if isinstance(hit, RecordHit)]
            assert len(ids) == len(notes)
            assert [number for number in ids if number in (1, 2)] == [1, 2]


def test_workspace_search_keeps_a_global_git_match_without_boosting_it(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repos")
    _ = repo.commit({"decisions/camera.md": "# Camera\n\nBuy a camera bag."})
    service = MemoryService()
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(service.index, client, dims=4)
    catalog = replace(CATALOG, git=repo.home)
    _ = index_git(target, catalog.git, max_usd=Decimal(1)).unwrap()
    with open_session(tmp_path) as store:
        _ = put_record(
            store.session,
            RecordInput(
                collection="note",
                key="idea:aurora",
                title="Aurora camera alignment",
                text="Align the aurora camera lens.",
                data={"kind": "idea"},
            ),
            collections=LIBRARY.collections,
            request_key="aurora",
            workspace="team",
        ).unwrap()
        _ = index_records(
            store.session, target, searchable=catalog.searchable, max_usd=Decimal(1)
        ).unwrap()
        [project] = repo.home.projects
        for workspaces, first in (((), RecordHit), (("team",), GitHit)):
            scoped_project = replace(project, workspaces=workspaces)
            scoped = replace(catalog, git=replace(catalog.git, projects=(scoped_project,)))
            answer = search(
                store.session,
                service.index,
                catalog=scoped,
                text="aurora camera alignment",
                top_k=10,
                filters=SearchFilters(workspaces=("team",)),
            ).unwrap()
            assert len(answer.hits) == 2
            assert isinstance(answer.hits[0], first)
