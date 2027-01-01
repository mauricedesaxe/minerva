"""The delete tool's goal: a caller with a token, or the command, deletes a record by collection,
key and request key. The store keeps a tombstone version and the receipt, a retry answers the same,
and the index drops the record."""

import json
import time
from pathlib import Path

from tests.conftest import Command, Say
from tests.served import TEA, Json, Services, serving, token_for


def test_a_caller_with_a_token_deletes_a_record_and_a_retry_answers_the_same(
    tmp_path: Path,
) -> None:
    """The delete tool's goal: delete by collection, key and request key, keep a tombstone
    version and the receipt, and answer a retry as the first try."""
    with serving(tmp_path) as caller:
        ada, ben = token_for(tmp_path, "ada"), token_for(tmp_path, "ben")

        def call(token: str, tool: str, **given: object) -> Json:
            return dict(caller.call(token, tool, arguments=json.loads(json.dumps(given))).body)

        _ = call(ada, "save", **TEA, request_key="first")
        of: Json = {"collection": "note", "key": "idea:mint-tea"}
        gone: Json = of | {"request_key": "gone"}
        late = caller.call(ben, "delete", arguments=gone | {"expected_version": 2}).error
        assert late == "version_conflict: The record version has changed."
        tombstone = call(ben, "delete", **gone, expected_version=1)
        assert (tombstone["version"], tombstone["saved_by"], "text" in tombstone) == (
            2,
            "ben",
            False,
        )
        assert tombstone["deleted_at"] is not None
        assert call(ben, "delete", **gone, expected_version=1) == tombstone
        assert caller.call(ada, "delete", arguments=gone).error.startswith("missing:")

        assert caller.call(ada, "read", arguments=of).error.startswith("missing:")
        assert call(ada, "read", **of, version=1)["text"] == TEA["text"]
        assert call(ada, "read", **of, version=2)["deleted_at"] == tombstone["deleted_at"]
        assert call(ada, "versions", **of) == {"versions": [2, 1], "next": None}
        assert call(ada, "list", collection="note")["records"] == []
        assert call(ada, "search", query="mint tea")["hits"] == []
        again = caller.call(ada, "save", arguments=TEA | {"request_key": "back"}).error
        assert again == "deleted: The record is deleted."
        unknown = caller.call(ada, "delete", arguments=gone | {"collection": "recipe"}).error
        assert unknown == "unknown_collection: There is no collection 'recipe'."


def test_a_deleted_record_leaves_the_index_by_itself(tmp_path: Path) -> None:
    """The delete tool's goal: the index drops a record deleted over MCP."""
    services = Services()
    with serving(tmp_path, services=services) as caller:
        token = token_for(tmp_path, "ada")

        def settled() -> None:
            deadline = time.monotonic() + 30
            while caller.call(token, "index_status", arguments={}).body["records_waiting"] != 0:
                assert time.monotonic() < deadline
                time.sleep(0.01)

        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        settled()
        assert list(services.rows.rows) == ["record:1"]
        gone: Json = {"collection": "note", "key": "idea:mint-tea", "request_key": "gone"}
        assert not caller.call(token, "delete", arguments=gone).failed
        settled()
        found = caller.call(token, "search", arguments={"query": "mint tea"}).body
    assert services.rows.rows == {}
    assert (found["mode"], found["hits"]) == ("semantic", [])


def test_a_deleted_note_keeps_its_versions_and_leaves_searches_and_the_index(
    command: Command, say: Say
) -> None:
    _ = say("put", "--request-key", "first", stdin=TEA).json_body
    assert say("index").json_body["embedded"] == 1
    assert list(command.held["tea-notes.workspace.shared"].rows) == ["record:1"]
    late = say(
        "delete", "note", "idea:mint-tea", "--request-key", "gone", "--expected-version", "2"
    )
    assert late.error == "Error: version_conflict: The record version has changed.\n"

    gone = say(
        "delete", "note", "idea:mint-tea", "--request-key", "gone", "--expected-version", "1"
    )
    tombstone = gone.json_body
    assert (tombstone["version"], tombstone["text"], tombstone["saved_by"]) == (
        2,
        TEA["text"],
        "local",
    )
    assert tombstone["deleted_at"] is not None
    again = say(
        "delete", "note", "idea:mint-tea", "--request-key", "gone", "--expected-version", "1"
    )
    assert again.json_body == tombstone
    other = say("delete", "note", "idea:mint-tea", "--request-key", "gone")
    assert other.error == "Error: request_conflict: Request key has different arguments.\n"

    assert (
        say("get", "note", "idea:mint-tea").error == "Error: missing: The record does not exist.\n"
    )
    assert say("get", "note", "idea:mint-tea", "--version", "1").json_body["text"] == TEA["text"]
    assert say("list", "note").json_body["records"] == []
    assert say("search", "mint tea", "--mode", "local").json_body["hits"] == []
    assert say("put", "--request-key", "back", stdin=TEA).error == (
        "Error: deleted: The record is deleted.\n"
    )
    assert say("index").json_body["deleted"] == 1
    assert list(command.held["tea-notes.workspace.shared"].rows) == []
