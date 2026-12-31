"""The library plan: row ids and hashes never change, because a store and a namespace filled by an
earlier version must keep matching. Each expected value was worked out from the input, outside this code."""

from pathlib import Path

from lazar_library.documents import DocId, row_id
from lazar_library.git_index import file_id
from lazar_library.library import Library
from lazar_library.namespace import STORE_SCHEMA
from lazar_library.saving import put_record
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput
from lazar_library.store_records_models import StoreRequest

GIT_ID = "git:22566eb4a8a1de5a981726271a6a9a84e41a3828a9be1efe"
"""`git:` and the first 48 characters of the SHA-256 of `teapot:decisions/tea.md`."""
DIGEST = "c4d0abd883e93349a49e900bfad145d5a730b58bf50eac97cf8d4f88cf6bbc12"
FIELDS = {
    "content",
    "source",
    "kind",
    "author",
    "own",
    "published_at",
    "parent",
    "chunk",
    "collection",
    "tags",
    "home",
    "repo",
    "path",
    "title",
    "heading",
    "git_sha",
    "blob",
    "section_sha",
    "embedding_model",
}


def test_rows_keep_their_ids() -> None:
    assert row_id(DocId("record:17")) == "record:17"
    assert row_id(DocId("record:17"), 2) == "record:17#2"
    assert file_id("teapot", "decisions/tea.md") == GIT_ID


def test_a_receipt_keeps_the_digest_of_its_arguments(tmp_path: Path) -> None:
    """A changed digest would refuse every retry of a write an earlier version saved."""
    value = RecordInput(collection="note", key="idea:a", title="A", text="B", data={"kind": "idea"})
    with open_session(tmp_path) as store:
        _ = put_record(
            store.session, value, collections=Library().collections, request_key="one"
        ).unwrap()
        receipt = store.session.get(StoreRequest, ("local", "one"))
        assert receipt is not None
        assert receipt.argument_digest == DIGEST


def test_the_namespace_keeps_its_fields() -> None:
    assert set(STORE_SCHEMA) == FIELDS
