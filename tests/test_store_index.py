"""The store plan keeps records pending until capped indexing succeeds."""

from decimal import Decimal
from pathlib import Path

from returns.result import Failure, Success
from sqlalchemy import select

from lazar_library.gemini import GeminiClient
from lazar_library.index import index_records
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput, delete, put
from lazar_library.store_records_models import IndexChunk, Record
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini, FakeService
from tests.host import SEARCHABLE


def test_index_obeys_cap_and_removes_deleted_record(tmp_path: Path) -> None:
    gemini, service = FakeGemini(), FakeService()
    namespace = service.shared
    target = SearchIndex(
        service.index, GeminiClient(api_key="test", post=gemini, sleep=lambda _: None), dims=4
    )
    value = RecordInput(
        collection="reminder",
        key="1",
        title="Release",
        text="Follow the next release.",
        data={"status": "pending"},
    )
    with open_session(tmp_path) as store:
        session = store.session
        assert isinstance(put(session, value, request_key="create"), Success)
        assert isinstance(
            index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal("0")), Failure
        )
        assert namespace.writes == 0
        assert gemini.embedded == []
        saved = session.scalar(select(Record).where(Record.key == "1"))
        assert saved is not None and saved.indexed_version == 0
        result = index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10"))
        assert isinstance(result, Success)
        assert result.unwrap().embedded == 1
        assert gemini.counted == []
        assert namespace.upserted[0]["content"] == "Release\n\nFollow the next release."
        assert len(namespace.schemas) == 1 and "collection" in namespace.schemas[0]
        assert saved.indexed_version == saved.version
        assert (
            session.scalar(select(IndexChunk).where(IndexChunk.record_id == saved.id)) is not None
        )
        assert isinstance(delete(session, "reminder", key="1", request_key="remove"), Success)
        assert isinstance(
            index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")), Success
        )
        assert namespace.deleted == [["record:1"]]
        assert session.scalar(select(IndexChunk).where(IndexChunk.record_id == saved.id)) is None


def test_identical_records_reuse_one_embedding(tmp_path: Path) -> None:
    gemini, service = FakeGemini(), FakeService()
    namespace = service.shared
    target = SearchIndex(
        service.index, GeminiClient(api_key="test", post=gemini, sleep=lambda _: None), dims=4
    )
    with open_session(tmp_path) as store:
        for key in ("1", "2"):
            record = RecordInput(
                collection="reminder",
                key=key,
                title="Release",
                text="Follow the next release.",
                data={"status": "pending"},
            )
            assert isinstance(put(store.session, record, request_key=f"create-{key}"), Success)
        result = index_records(
            store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")
        )
        assert isinstance(result, Success)
        assert result.unwrap().embedded == 1
        assert [row["id"] for row in namespace.upserted] == ["record:1", "record:2"]


def test_an_edited_record_stays_findable_while_it_waits_for_the_index(tmp_path: Path) -> None:
    """The library plan: an edited note never vanishes from search unsaid."""
    from lazar_library.git_search import IndexState
    from lazar_library.search import RecordHit, search
    from tests.host import CATALOG

    gemini, service = FakeGemini(), FakeService()
    namespace = service.shared
    target = SearchIndex(
        service.index, GeminiClient(api_key="test", post=gemini, sleep=lambda _: None), dims=4
    )
    record = RecordInput(
        collection="reminder",
        key="1",
        title="Release",
        text="Follow the next release.",
        data={"status": "pending"},
    )
    with open_session(tmp_path) as store:
        assert isinstance(put(store.session, record, request_key="create"), Success)
        assert isinstance(
            index_records(store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")),
            Success,
        )
        namespace.results = [["record:1"]]
        [found] = (
            search(store.session, service.index, catalog=CATALOG, text="release", top_k=10)
            .unwrap()
            .hits
        )
        assert isinstance(found, RecordHit)
        assert (found.version, found.state) == (1, IndexState.CURRENT)
        changed = record.model_copy(update={"title": "Updated release"})
        assert isinstance(put(store.session, changed, request_key="update"), Success)
        [edited] = (
            search(store.session, service.index, catalog=CATALOG, text="release", top_k=10)
            .unwrap()
            .hits
        )
        assert isinstance(edited, RecordHit)
        assert (edited.version, edited.state) == (2, IndexState.STALE)


def test_metadata_change_is_reindexed_without_a_new_embedding(tmp_path: Path) -> None:
    gemini, service = FakeGemini(), FakeService()
    namespace = service.shared
    target = SearchIndex(
        service.index, GeminiClient(api_key="test", post=gemini, sleep=lambda _: None), dims=4
    )
    record = RecordInput(
        collection="reminder",
        key="1",
        title="Release",
        text="Follow the next release.",
        data={"status": "pending"},
        author="example",
    )
    with open_session(tmp_path) as store:
        assert isinstance(put(store.session, record, request_key="create"), Success)
        assert isinstance(
            index_records(store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")),
            Success,
        )
        changed = record.model_copy(update={"author": "other"})
        assert isinstance(put(store.session, changed, request_key="update"), Success)
        result = index_records(
            store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")
        )
        assert isinstance(result, Success)
        assert result.unwrap().embedded == 0
        assert namespace.upserted[-1]["author"] == "other"
        row = store.session.scalar(select(Record).where(Record.key == "1"))
        assert row is not None and row.indexed_version == row.version


def test_tag_change_updates_filter_metadata_without_embedding(tmp_path: Path) -> None:
    gemini, service = FakeGemini(), FakeService()
    namespace = service.shared
    target = SearchIndex(
        service.index, GeminiClient(api_key="test", post=gemini, sleep=lambda _: None), dims=4
    )
    record = RecordInput(
        collection="reminder",
        key="1",
        title="Release",
        text="Follow the next release.",
        data={"status": "pending"},
        tags=("status:pending",),
    )
    with open_session(tmp_path) as store:
        assert isinstance(put(store.session, record, request_key="create"), Success)
        assert isinstance(
            index_records(store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")),
            Success,
        )
        assert namespace.upserted[-1]["tags"] == ["status:pending"]
        changed = record.model_copy(update={"tags": ("status:delivered",)})
        assert isinstance(put(store.session, changed, request_key="update"), Success)
        result = index_records(
            store.session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")
        )
        assert isinstance(result, Success)
        assert result.unwrap().embedded == 0
        assert namespace.upserted[-1]["tags"] == ["status:delivered"]
        assert namespace.upserted[-1]["collection"] == "reminder"
