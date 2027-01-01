"""The store plan requires request-key retries and retained versions."""

from pathlib import Path

import pytest
from pydantic import BaseModel
from returns.result import Failure, Success
from sqlalchemy import select

from lazar_library.store import open_session
from lazar_library.store_errors import StoreUnavailable, parse_stored
from lazar_library.store_records import (
    RecordInput,
    RecordRef,
    delete,
    get,
    hydrate,
    list_records,
    put,
    reference,
)
from lazar_library.store_records_models import RecordVersion
from lazar_library.workspaces import SHARED


def test_retry_version_history_and_tombstone(tmp_path: Path) -> None:
    original = RecordInput(
        collection="reminder",
        key="python-release",
        title="Python release",
        text="Watch the next Python release.",
        data={"status": "pending"},
        tags=("status:pending",),
    )
    with open_session(tmp_path) as store:
        session = store.session
        first = put(session, original, request_key="reminder-create")
        assert isinstance(first, Success)
        assert first.unwrap()["version"] == 1
        assert first.unwrap()["indexed_version"] == 0
        assert (
            first.unwrap()["content_sha"]
            == "bbdd90c72b83195cb0936b2814ed49fe19d7e293119a16858e5519e6b0fc9b24"
        )
        assert put(session, original, request_key="reminder-create") == first
        changed = original.model_copy(update={"title": "Python release news"})
        assert isinstance(put(session, changed, request_key="reminder-create"), Failure)
        second = put(session, changed, request_key="reminder-update", expected_version=1)
        assert isinstance(second, Success)
        assert second.unwrap()["version"] == 2
        assert isinstance(
            put(session, original, request_key="stale-update", expected_version=1), Failure
        )
        previous = session.scalar(select(RecordVersion).where(RecordVersion.version == 1))
        assert previous is not None
        assert '"title":"Python release"' in previous.snapshot
        assert get(session, "reminder", key="python-release") == second.unwrap()
        rows, cursor = list_records(session, "reminder")
        assert len(rows) == 1
        assert cursor is None
        removed = delete(session, "reminder", key="python-release", request_key="reminder-delete")
        assert isinstance(removed, Success)
        assert removed.unwrap()["deleted_at"] is not None
        assert (
            delete(session, "reminder", key="python-release", request_key="reminder-delete")
            == removed
        )
        assert get(session, "reminder", key="python-release") is None
        retry = put(session, original, request_key="reminder-create")
        assert isinstance(retry, Success)
        assert retry.unwrap()["deleted_at"] is not None
        assert isinstance(put(session, original, request_key="new-create"), Failure)


def test_list_filters_tags_before_pagination(tmp_path: Path) -> None:
    with open_session(tmp_path) as store:
        for number, tag in ((1, "kind:feed"), (2, "kind:video"), (3, "kind:feed")):
            record = RecordInput(
                collection="reminder",
                key=str(number),
                title="Follow-up",
                text="",
                data={},
                tags=(tag,),
            )
            assert isinstance(put(store.session, record, request_key=f"create-{number}"), Success)
        first, cursor = list_records(store.session, "reminder", tags=("kind:feed",), limit=1)
        second, end = list_records(
            store.session, "reminder", tags=("kind:feed",), after=cursor, limit=1
        )
        assert [row["key"] for row in first + second] == ["1", "3"]
        assert cursor == "1" and end is None


def test_history_pages_and_prior_version_survive_deletion(tmp_path: Path) -> None:
    from lazar_library.store_records import versions

    original = RecordInput(
        collection="note",
        key="idea:example",
        title="Idea",
        text="First draft",
        data={"kind": "idea"},
    )
    with open_session(tmp_path) as store:
        assert isinstance(put(store.session, original, request_key="create"), Success)
        changed = original.model_copy(update={"text": "Second draft"})
        assert isinstance(put(store.session, changed, request_key="edit"), Success)
        assert isinstance(
            delete(store.session, "note", key="idea:example", request_key="delete"), Success
        )
        first, cursor = versions(
            store.session, "note", key="idea:example", limit=2, workspace=SHARED
        )
        second, end = versions(
            store.session, "note", key="idea:example", before=cursor, limit=2, workspace=SHARED
        )
        assert first + second == [3, 2, 1]
        assert end is None
        old = get(store.session, "note", key="idea:example", version=1, workspace=SHARED)
        assert old is not None and old["text"] == "First draft"
        assert get(store.session, "note", key="idea:example") is None


def test_a_saved_answer_names_its_records_and_reads_them_back(tmp_path: Path) -> None:
    """The library plan: a saved search names a record's version instead of keeping a copy."""
    note = RecordInput(collection="note", key="idea:tea", title="Tea", text="Mint", data={})
    with open_session(tmp_path) as store:
        saved = put(store.session, note, request_key="create").unwrap()
        kept = {"hits": [{"record": reference(RecordRef(id=1, version=1)), "score": 0.5}]}
        assert "Mint" not in str(kept)
        later = note.model_copy(update={"text": "Sage"})
        assert isinstance(put(store.session, later, request_key="edit"), Success)
        assert hydrate(store.session, kept) == {"hits": [{"record": saved, "score": 0.5}]}


def test_a_hand_edited_row_is_named_with_the_way_to_fix_it() -> None:
    """The store's rule: data that no longer matches stops with one line that says what to do."""

    class Visit(BaseModel):
        guests: int

    with pytest.raises(StoreUnavailable) as refused:
        _ = parse_stored(
            lambda: Visit.model_validate_json('{"guests": "a few"}'),
            what="visit 4",
            fix="Correct it, then retry.",
        )

    assert str(refused.value) == (
        "visit 4 in the store does not match its schema (guests: Input should be a valid integer, "
        "unable to parse string as an integer). Correct it, then retry."
    )
