"""The library plan: declared Git files are found by search as pointers, follow every
edit, rename and deletion, and are never copied into the store."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import TypeAdapter
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.gemini import DEFAULT_EMBEDDING_MODEL, GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.git_index import GitOutcome, git_status, index_git
from lazar_library.git_search import IndexState
from lazar_library.index import index_records
from lazar_library.metadata import GitKind, Status
from lazar_library.saving import put_record
from lazar_library.search import Answer, Catalog, GitHit, RecordHit, search
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput, delete
from lazar_library.store_records_models import Record, RecordVersion, StoreRequest
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.git_repository import Repository
from tests.host import CATALOG, LIBRARY
from tests.library_namespace import MemoryService

DECISION = """# Keep search honest

Status: accepted (2026-11-20)

## Why
An empty list looked like a finished search.

## Choice
Return a typed failure when the index is unreachable.
"""
STATED = date(2026, 11, 20)


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "projects")


def _index(
    namespace: MemoryService,
    home: GitHome,
    *,
    max_usd: str = "0.10",
    gemini: FakeGemini | None = None,
    model: str = DEFAULT_EMBEDDING_MODEL,
) -> GitOutcome:
    client = GeminiClient(api_key="test", post=gemini or FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(namespace.index, client, model=model, dims=4)
    return index_git(target, home, max_usd=Decimal(max_usd)).unwrap()


def _answer(
    session: Session,
    namespace: MemoryService,
    *,
    home: GitHome,
    text: str,
    filters: SearchFilters | None = None,
) -> Answer:
    catalog = Catalog(CATALOG.searchable, home, repeats=CATALOG.repeats)
    return search(
        session, namespace.index, catalog=catalog, text=text, top_k=10, filters=filters
    ).unwrap()


def _places(answer: Answer) -> list[tuple[str, str, IndexState]]:
    return [
        (hit.pointer.path, hit.pointer.heading, hit.state)
        for hit in answer.hits
        if isinstance(hit, GitHit)
    ]


def test_a_decision_is_found_as_a_pointer_to_its_section(
    tmp_path: Path, repository: Repository
) -> None:
    namespace, home = MemoryService(), repository.home
    sha = repository.commit({"decisions/search.md": DECISION, "README.md": "typed failure index"})
    assert _index(namespace, home).projects["teapot"].indexed == 1
    with open_session(tmp_path) as store:
        session = store.session
        answer = _answer(session, namespace, home=home, text="typed failure unreachable")
        [hit] = answer.hits
        assert isinstance(hit, GitHit)
        assert hit.pointer.git_sha == sha
        assert _places(answer) == [("decisions/search.md", "Choice", IndexState.CURRENT)]
        for table in (Record, RecordVersion, StoreRequest):
            assert session.query(table).count() == 0

        def found(filters: SearchFilters) -> int:
            wanted = _answer(session, namespace, home=home, text="typed failure", filters=filters)
            return len(wanted.hits)

        exact = SearchFilters(
            project="teapot", kind=GitKind.DECISION, status=Status.ACCEPTED, since=STATED
        )
        assert found(exact) == 1
        assert found(SearchFilters(kind=GitKind.STORY)) == 0
        assert found(SearchFilters(status=Status.SUPERSEDED)) == 0
        assert found(SearchFilters(until=STATED)) == 0


def test_a_projects_guide_comes_before_a_saved_post_that_matches_a_little_better(
    tmp_path: Path, repository: Repository
) -> None:
    """A live search for who fixes a red check on main put saved posts about CI in general above
    the project's own guide, which says who."""
    namespace, home = MemoryService(), repository.home
    guide = "# Fix forward\n\n## Red checks on main\nWhoever's push a red one names repairs it.\n"
    _ = repository.commit({"decisions/fix-forward.md": guide})
    _ = _index(namespace, home)
    post = RecordInput(
        collection="note",
        key="research:ci-is-dead",
        title="CI is dead",
        text="A red check on main fixes nothing by itself.",
        data={"kind": "research"},
    )
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    with open_session(tmp_path) as store:
        session = store.session
        _ = put_record(session, post, collections=LIBRARY.collections, request_key="post").unwrap()
        target = SearchIndex(namespace.index, client, dims=4)
        _ = index_records(
            session, target, searchable=CATALOG.searchable, max_usd=Decimal("0.10")
        ).unwrap()
        answer = _answer(session, namespace, home=home, text="who fixes a red check on main")
        first, second = answer.hits
        assert isinstance(first, GitHit)
        assert first.pointer.heading == "Red checks on main"
        assert isinstance(second, RecordHit)


def test_workspaces_that_match_nothing_leave_a_guide_behind_a_better_note(
    tmp_path: Path, repository: Repository
) -> None:
    """The guide lift weighs the ways the index ranked, by meaning and by words. Weighed by each
    namespace asked, ten emptied workspaces lifted a guide that matched by meaning alone over a
    note that matched both ways."""
    namespace, home = MemoryService(), repository.home
    _ = repository.commit({"decisions/deploys.md": "# Deploys\n\n## Friday\nNo deploys then.\n"})
    _ = _index(namespace, home)
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(namespace.index, client, dims=4)
    emptied = [f"team_{number}" for number in range(10)]
    with open_session(tmp_path) as store:
        session = store.session
        for workspace in (SHARED, *emptied):
            note = RecordInput(
                collection="note",
                key="research:retries",
                title="Retries",
                text=f"Retry the budget twice in {workspace}.",
                data={"kind": "research"},
            )
            _ = put_record(
                session,
                note,
                collections=LIBRARY.collections,
                request_key=workspace,
                workspace=workspace,
            ).unwrap()
        _ = index_records(session, target, searchable=CATALOG.searchable, max_usd=Decimal("1"))
        for workspace in emptied:
            _ = delete(
                session,
                "note",
                key="research:retries",
                request_key=f"gone-{workspace}",
                workspace=workspace,
            ).unwrap()
        _ = index_records(session, target, searchable=CATALOG.searchable, max_usd=Decimal("1"))
        [row] = [row for row in namespace.rows().values() if "in shared" in str(row["content"])]
        near = TypeAdapter(list[float]).validate_python(row["vector"])

        def kinds(filters: SearchFilters | None) -> list[type]:
            catalog = Catalog(CATALOG.searchable, home, repeats=CATALOG.repeats)
            answer = search(
                session,
                namespace.index,
                catalog=catalog,
                text="retry budget",
                top_k=10,
                vector=near,
                filters=filters,
            ).unwrap()
            return [type(hit) for hit in answer.hits]

        assert kinds(None) == kinds(SearchFilters(workspaces=(SHARED,))) == [RecordHit, GitHit]


def test_a_search_follows_git_before_the_index_catches_up(
    tmp_path: Path, repository: Repository
) -> None:
    namespace, home = MemoryService(), repository.home
    _ = repository.commit(
        {"decisions/search.md": DECISION, "decisions/gone.md": "# Gone\n\nTyped failure notes."}
    )
    _ = _index(namespace, home)
    with open_session(tmp_path) as store:

        def places(text: str) -> list[tuple[str, str, IndexState]]:
            return _places(_answer(store.session, namespace, home=home, text=text))

        _ = repository.commit(
            {
                "decisions/gone.md": None,
                "decisions/search.md": DECISION.replace("## Why", "## Reason") + "\nRetry twice.",
                "acts/one.dialogue": "~ harbour\nKeeper: The harbour is closed tonight.",
            }
        )
        assert places("typed failure unreachable") == [
            ("decisions/search.md", "Choice", IndexState.STALE)
        ]
        assert places("harbour closed") == [("acts/one.dialogue", "harbour", IndexState.PENDING)]
        waiting = (
            _answer(store.session, namespace, home=home, text="nothing alike").git["teapot"].waiting
        )
        assert waiting.unmatched == ("acts/one.dialogue", "decisions/search.md")
        outcome = _index(namespace, home).projects["teapot"]
        assert (outcome.indexed, outcome.removed) == (2, 1)
        assert places("harbour closed") == [("acts/one.dialogue", "harbour", IndexState.CURRENT)]


def test_a_missing_checkout_is_named_and_keeps_its_rows(
    tmp_path: Path, repository: Repository
) -> None:
    namespace, home = MemoryService(), repository.home
    _ = repository.commit({"decisions/search.md": DECISION})
    _ = _index(namespace, home)
    away = GitHome(tmp_path / "elsewhere", home.projects)
    assert _index(namespace, away).projects["teapot"].unavailable is not None
    with open_session(tmp_path) as store:
        answer = _answer(store.session, namespace, home=away, text="typed failure unreachable")
        assert [state for _, _, state in _places(answer)] == [IndexState.UNVERIFIED]
        assert "No checkout" in str(answer.git["teapot"].unavailable)


def test_a_file_past_the_cap_waits_and_is_counted(repository: Repository) -> None:
    namespace, home = MemoryService(), repository.home
    _ = repository.commit({"decisions/search.md": DECISION})
    assert _index(namespace, home, max_usd="0.000001").projects["teapot"].waiting == 1
    assert namespace.rows() == {}
    assert _index(namespace, home).projects["teapot"].waiting == 0
    assert git_status(namespace.index, home).unwrap()["teapot"].waiting == 0


def test_a_hash_or_status_line_inside_a_code_block_is_not_the_files_own(
    tmp_path: Path, repository: Repository
) -> None:
    """The library plan points a hit at its heading, so a quoted heading must not take its place."""
    text = """````markdown
```
# Quoted title
```
Status: superseded
## Quoted heading
````
# Port to C#

## Build
Run ``` inline ``` marks.
```toml
# a comment about caching
```
## Release
Publish the walrus package.
"""
    _ = repository.commit({"decisions/port.md": text})
    namespace, home = MemoryService(), repository.home
    _ = _index(namespace, home)
    with open_session(tmp_path) as store:
        for words, heading in (("walrus package", "Release"), ("comment about caching", "Build")):
            [hit] = _answer(store.session, namespace, home=home, text=words).hits
            assert isinstance(hit, GitHit)
            assert (hit.pointer.title, hit.pointer.heading) == ("Port to C#", heading)


GUIDE = """# Unreal guide

## Build
Run the editor build before you open the map.

## Lighting
Bake the lights on the night map.

## Release
Package the game for Windows.
"""
EDITED_SECTION = "Unreal guide: Lighting\n\nBake the lights on the harbour map."
"""The section the edit below leaves, as the index embeds it: title and heading, then the body."""


def test_an_edited_file_sends_gemini_only_its_edited_section(
    tmp_path: Path, repository: Repository
) -> None:
    """The ask to embed only what changed: a changed file pays only for its new or edited
    sections, so a long guide edited often stays cheap to keep indexed."""
    namespace, home = MemoryService(), repository.home
    _ = repository.commit({"decisions/guide.md": GUIDE})
    _ = _index(namespace, home)
    _ = repository.commit({"decisions/guide.md": GUIDE.replace("night map", "harbour map")})
    edited_cost = Decimal(len(EDITED_SECTION)) * Decimal("0.15") / 1_000_000
    gemini = FakeGemini()
    outcome = _index(namespace, home, gemini=gemini, max_usd=str(edited_cost))
    assert gemini.embedded == [EDITED_SECTION]
    assert outcome.cost == edited_cost
    assert (outcome.projects["teapot"].indexed, outcome.projects["teapot"].reused) == (1, 2)
    with open_session(tmp_path) as store:
        for words, heading in (("editor build", "Build"), ("harbour map", "Lighting")):
            answer = _answer(store.session, namespace, home=home, text=words)
            assert _places(answer)[0] == ("decisions/guide.md", heading, IndexState.CURRENT)


def test_a_vector_is_reused_only_from_the_model_that_made_it(repository: Repository) -> None:
    """The ask to embed only what changed, kept safe: Git embeddings live only in the index, so a
    section whose row names another model, or none as rows of earlier versions do, is embedded
    again."""
    namespace, home = MemoryService(), repository.home
    _ = repository.commit({"decisions/guide.md": GUIDE})
    _ = _index(namespace, home)
    _ = repository.commit({"decisions/guide.md": GUIDE + "\n## Notes\nCheck the fog.\n"})
    gemini = FakeGemini()
    _ = _index(namespace, home, gemini=gemini, model="gemini-embedding-002")
    assert len(gemini.embedded) == 4
    for row in namespace.rows().values():
        del row["embedding_model"]
    _ = repository.commit({"decisions/guide.md": GUIDE})
    gemini = FakeGemini()
    _ = _index(namespace, home, gemini=gemini, model="gemini-embedding-002")
    assert len(gemini.embedded) == 3
