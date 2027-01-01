"""The shared library's plan: a store from version 0.3.0 keeps every record, version and receipt,
and from then on says who made each save."""

import json
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, insert, select
from sqlalchemy.pool import NullPool

from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.store import DB_FILE, open_session
from lazar_library.store_records import RecordInput, delete, get
from lazar_library.store_schema import BASELINE, Schema
from lazar_library.workspaces import SHARED

MOVED = ("records", "record_versions", "record_tags", "requests")
BEFORE = Schema(BASELINE.migrations, "library_0001")
TEA = RecordInput(
    collection="note",
    key="idea:mint-tea",
    title="Mint tea",
    text="Offer mint tea after dinner.",
    data={"kind": "idea"},
)
EDITED = TEA.model_copy(update={"text": "Offer mint tea all day."})


def _as_saved_by_0_3_0(data_dir: Path) -> None:
    """Two versions saved now, then moved back to the tables that 0.3.0 kept them in."""
    new, old = data_dir / "new", data_dir / "old"
    new.mkdir()
    old.mkdir()
    library = Library()
    with library.session(new) as session:
        for request_key, note in (("first", TEA), ("second", EDITED)):
            _ = put_record(
                session, note, collections=library.collections, request_key=request_key
            ).unwrap()
    with open_session(old, schema=BEFORE):
        pass
    held = {name: _table(new, name) for name in MOVED}
    with create_engine(f"sqlite:///{new / DB_FILE}", poolclass=NullPool).connect() as source:
        rows = {
            name: [dict(row) for row in source.execute(select(table)).mappings()]
            for name, table in held.items()
        }
    for version in rows["record_versions"]:
        snapshot = json.loads(version["snapshot"])
        del snapshot["saved_by"]
        version["snapshot"] = json.dumps(snapshot)
    with create_engine(f"sqlite:///{old / DB_FILE}", poolclass=NullPool).begin() as target:
        for name in MOVED:
            table = _table(old, name)
            for row in rows[name]:
                kept = {column.name: row[column.name] for column in table.columns}
                _ = target.execute(insert(table).values(kept))


def _table(data_dir: Path, name: str) -> Table:
    engine = create_engine(f"sqlite:///{data_dir / DB_FILE}", poolclass=NullPool)
    return Table(name, MetaData(), autoload_with=engine, resolve_fks=False)


def test_an_older_store_keeps_its_notes_and_receipts_and_starts_naming_who_saves(
    tmp_path: Path,
) -> None:
    _as_saved_by_0_3_0(tmp_path)
    library = Library()

    with library.session(tmp_path / "old") as session:
        now = get(session, "note", key="idea:mint-tea", workspace=SHARED)
        first = get(session, "note", key="idea:mint-tea", version=1, workspace=SHARED)
        assert now is not None
        assert first is not None
        assert (now["text"], now["version"], now["saved_by"]) == (EDITED.text, 2, None)
        assert (first["text"], first["saved_by"]) == (TEA.text, None)

        def save(note: RecordInput, request_key: str, *, caller: str) -> int:
            saved = put_record(
                session,
                note,
                collections=library.collections,
                request_key=request_key,
                caller=caller,
            ).unwrap()
            assert isinstance(saved["version"], int)
            return saved["version"]

        assert save(TEA, "first", caller="local") == 1
        assert save(TEA, "first", caller="ada") == 3
        now = get(session, "note", key="idea:mint-tea", workspace=SHARED)
        assert now is not None
        assert now["saved_by"] == "ada"


def test_a_deletion_is_recorded_under_its_caller_whose_request_key_is_their_own(
    tmp_path: Path,
) -> None:
    library = Library()
    with library.session(tmp_path) as session:
        for key in ("idea:mint-tea", "idea:sage-tea"):
            _ = put_record(
                session,
                TEA.model_copy(update={"key": key}),
                collections=library.collections,
                request_key=key,
            ).unwrap()
        mint = delete(
            session, "note", key="idea:mint-tea", request_key="gone", caller="ada"
        ).unwrap()
        sage = delete(
            session, "note", key="idea:sage-tea", request_key="gone", caller="ben"
        ).unwrap()
        again = delete(
            session, "note", key="idea:mint-tea", request_key="gone", caller="ada"
        ).unwrap()
    assert (mint["key"], mint["saved_by"]) == ("idea:mint-tea", "ada")
    assert (sage["key"], sage["saved_by"]) == ("idea:sage-tea", "ben")
    assert again == mint
