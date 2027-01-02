"""Tests for Cloudflare D1 migrations, `MINERVA_DB` / `MINERVA_SERVER_DB` isolation, atomic
`batch` version conflict and idempotency (create, update, delete, and tags), `add_caller` race
safety, multi-ID `json_each(?)`, and zero-dependency imports."""

import asyncio
import hashlib
import json
import secrets
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import JsonValue
from returns.result import Failure, Success

from minerva import portable, store
from minerva.caller_domain import CallerKind
from minerva.collections import note_collection
from minerva.d1_server import (
    D1DailyBudget,
    add_caller,
    anyone_may_call,
    everyone,
    remove_caller,
    token_holder,
)
from minerva.d1_store import (
    delete,
    delete_record,
    get,
    get_records_by_ids,
    has_saved,
    list_records,
    put,
    put_record,
    versions,
)
from minerva.record_domain import InWorkspaces, RecordInput
from minerva.store_schema import BASELINE
from tests.d1_harness import LocalD1Database
from tests.test_portable import snapshot_canonical

COLLECTIONS = (note_collection(),)


def _note(
    key: str,
    *,
    title: str = "Tea",
    text: str = "Mint tea.",
    tags: tuple[str, ...] = (),
    **extra: JsonValue,
) -> RecordInput:
    kind = key.split(":", maxsplit=1)[0]
    data: dict[str, JsonValue] = {"kind": kind, **extra}
    return RecordInput(
        collection="note",
        key=key,
        title=title,
        text=text,
        data=data,
        tags=tags,
    )


def test_d1_modules_import_without_sqlalchemy_greenlet_fcntl_or_turbopuffer() -> None:
    """`minerva.d1_store`, `minerva.d1_server`, and `minerva.d1_words` must import cleanly in an
    environment like Cloudflare Python Workers where `sqlalchemy`, `greenlet`, `fcntl`, and
    `turbopuffer` are absent."""
    script = """
import sys
from importlib.abc import MetaPathFinder

BLOCKED = frozenset({"sqlalchemy", "greenlet", "fcntl", "turbopuffer", "alembic", "boto3"})

class BlockFinder(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in BLOCKED:
            raise ImportError(f"blocked in Workers: {fullname}")
        return None

sys.meta_path.insert(0, BlockFinder())
for mod in list(sys.modules):
    if mod.split(".", 1)[0] in BLOCKED:
        del sys.modules[mod]

import minerva.d1_protocol
import minerva.d1_server
import minerva.d1_store
import minerva.d1_words
print("OK")
"""
    proc = subprocess.run(  # noqa: S603  # Controlled self-invocation with fixed inline script.
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_store_migrations_pass_baseline_adopt_file_and_portable_round_trip(tmp_path: Path) -> None:
    """Applying `deploy/cloudflare/migrations/store/` under `workerd` D1 policy produces an exact
    `BASELINE` (`library_0003`) fingerprint (ignoring `_word_*` and `d1_migrations`) and
    round-trips through `portable.export_sql` / `import_sql`."""
    db_path = tmp_path / "minerva_d1.sqlite3"
    db = LocalD1Database(db_path)
    try:
        applied = db.apply_migrations("store")
        assert applied == ["0001_library_0003.sql", "0002_word_fts.sql"]
        # Simulate wrangler's bookkeeping table present in real D1 deployments.
        _ = db.connection.execute(
            "CREATE TABLE d1_migrations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            + "name TEXT UNIQUE, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL)"
        )

        saved = asyncio.run(
            put_record(
                db,
                _note("idea:mint", title="Mint", text="Fresh mint leaves."),
                collections=COLLECTIONS,
                request_key="req-1",
                caller="alice",
            )
        ).unwrap()
        assert saved["version"] == 1
        assert saved["saved_by"] == "alice"
    finally:
        db.close()

    store.adopt_file(db_path, BASELINE)

    dump = tmp_path / "export.sql"
    assert isinstance(portable.export_sql(db_path, dump), Success)
    restored = tmp_path / "restored.sqlite3"
    assert isinstance(portable.import_sql(dump, restored), Success)
    store.adopt_file(restored, BASELINE)
    expected = snapshot_canonical(db_path)
    expected.pop("d1_migrations", None)
    assert snapshot_canonical(restored) == expected


def test_minerva_db_holds_no_auth_or_spending_tables_and_server_db_manages_them(
    tmp_path: Path,
) -> None:
    """Store migrations and `d1_store` create or touch no `callers`, token, or `spending` table in
    `MINERVA_DB`; all caller token hashes and daily Gemini spend live exclusively in
    `MINERVA_SERVER_DB`."""
    store_db = LocalD1Database(tmp_path / "minerva_db.sqlite3")
    server_db = LocalD1Database(tmp_path / "minerva_server_db.sqlite3")
    try:
        assert store_db.apply_migrations("store") == ["0001_library_0003.sql", "0002_word_fts.sql"]
        assert server_db.apply_migrations("server") == ["0001_server_tables.sql"]

        async def scenario() -> None:
            assert not await anyone_may_call(server_db)
            token_a = (
                await add_caller(
                    server_db,
                    "alice",
                    kind=CallerKind.PERSON,
                    saved_before=False,
                    new_token=False,
                )
            ).unwrap()
            assert token_a.startswith("lzl_")
            assert await anyone_may_call(server_db)
            assert await token_holder(server_db, token_a) == "alice"

            _ = (
                await put_record(
                    store_db,
                    _note("idea:auth-isolation"),
                    collections=COLLECTIONS,
                    request_key="r1",
                    caller="alice",
                )
            ).unwrap()
            assert await has_saved(store_db, "alice")

            removed = (await remove_caller(server_db, "alice")).unwrap()
            assert removed.removed_at is not None
            assert await token_holder(server_db, token_a) is None
            assert not await anyone_may_call(server_db)

            readd = await add_caller(
                server_db,
                "alice",
                kind=CallerKind.PERSON,
                saved_before=True,
                new_token=True,
            )
            assert isinstance(readd, Failure)

            clock = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
            budget = D1DailyBudget(server_db, limit=Decimal("1.00"), now=lambda: clock)
            first = await budget.reserve(Decimal("0.60"), up_to=Decimal("1.00"))
            assert first is not None
            assert await budget.spent() == Decimal("0.60")
            assert await budget.reserve(Decimal("0.50"), up_to=Decimal("1.00")) is None
            await budget.give_back(first)
            assert await budget.spent() == Decimal("0")
            assert await budget.reserve(Decimal("0.75"), up_to=Decimal("1.00")) is not None
            assert await budget.spent() == Decimal("0.75")

            token_b = (
                await add_caller(
                    server_db,
                    "bob",
                    kind=CallerKind.AGENT,
                    saved_before=False,
                    new_token=False,
                )
            ).unwrap()
            assert [c.name for c in await everyone(server_db)] == ["alice", "bob"]
            assert await token_holder(server_db, token_b) == "bob"

        asyncio.run(scenario())

        store_tables = {
            str(row[0])
            for row in store_db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "callers" not in store_tables
        assert "spending" not in store_tables
        assert not any("token" in name and name != "token_counts" for name in store_tables)

        server_tables = {
            str(row[0])
            for row in server_db.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert server_tables == {"callers", "spending"}
    finally:
        store_db.close()
        server_db.close()


def test_add_caller_without_new_token_rejects_concurrent_duplicate_without_overwriting(
    tmp_path: Path,
) -> None:
    """When a competing caller is inserted immediately before `add_caller(..., new_token=False)`
    executes its guarded insert batch, `ON CONFLICT DO NOTHING` refuses to overwrite the winning
    caller's token."""
    server_db = LocalD1Database(tmp_path / "caller_race.sqlite3")
    try:
        _ = server_db.apply_migrations("server")
        winner = f"lzl_{secrets.token_urlsafe(16)}"
        winner_hash = hashlib.sha256(winner.encode()).hexdigest()

        def competing_insert(target: LocalD1Database) -> None:
            _ = target.connection.execute(
                """
                INSERT INTO callers (name, kind, token_sha256, added_at)
                VALUES ('alice', 'person', ?, '2027-01-02T12:00:00+00:00')
                """,
                (winner_hash,),
            )

        async def scenario() -> None:
            server_db.before_batch_at = (server_db.batches_run + 1, competing_insert)
            second = await add_caller(
                server_db,
                "alice",
                kind=CallerKind.PERSON,
                saved_before=False,
                new_token=False,
            )
            assert isinstance(second, Failure)
            assert "already has a token" in second.failure()
            assert await token_holder(server_db, winner) == "alice"

        asyncio.run(scenario())
    finally:
        server_db.close()


def test_atomic_batch_guards_create_update_tags_and_delete_races(tmp_path: Path) -> None:
    """Concurrent races on create (both guarded and unguarded retry), update (with differing tags),
    and delete leave zero orphan `requests`, `record_versions`, `record_tags`, or `_word_notes`."""
    db = LocalD1Database(tmp_path / "races.sqlite3")
    try:
        _ = db.apply_migrations("store")

        async def scenario() -> None:
            # 1. Create race with expected_version=0: another writer inserts first before batch.
            def winner_creates(target: LocalD1Database) -> None:
                _ = target.connection.execute(
                    'INSERT INTO records (workspace, collection, "key", title, text, data, '
                    + "own, content_sha, version, indexed_version, created_at, updated_at, saved_by) "
                    + "VALUES ('shared', 'note', 'idea:create-race', 'Winner', 'First', "
                    + "'{\"kind\":\"idea\"}', 0, 'sha', 1, 0, "
                    + "'2027-01-02T00:00:00+00:00', '2027-01-02T00:00:00+00:00', 'alice')"
                )
                _ = target.connection.execute(
                    """
                    INSERT INTO record_tags (record_id, tag)
                    SELECT id, 'keep:winner' FROM records WHERE "key" = 'idea:create-race'
                    """
                )

            db.before_batch_at = (db.batches_run + 2, winner_creates)
            create_loser = await put(
                db,
                _note("idea:create-race", title="Loser", text="Second", tags=("drop:loser",)),
                request_key="r-create-loser",
                expected_version=0,
                caller="bob",
            )
            assert isinstance(create_loser, Failure)
            assert create_loser.failure().code == "version_conflict"
            assert (
                db.connection.execute(
                    "SELECT * FROM requests WHERE caller = 'bob' AND request_key = 'r-create-loser'"
                ).fetchone()
                is None
            )
            tags = [
                r[0]
                for r in db.connection.execute(
                    """
                    SELECT tag FROM record_tags
                    WHERE record_id = (SELECT id FROM records WHERE "key" = 'idea:create-race')
                    ORDER BY tag
                    """
                ).fetchall()
            ]
            assert tags == ["keep:winner"]

            # 2. Create race with expected_version=None retries and lands as v2.
            def winner_creates_retry(target: LocalD1Database) -> None:
                _ = target.connection.execute(
                    'INSERT INTO records (workspace, collection, "key", title, text, data, '
                    + "own, content_sha, version, indexed_version, created_at, updated_at, saved_by) "
                    + "VALUES ('shared', 'note', 'idea:retry-race', 'Winner', 'First', "
                    + "'{\"kind\":\"idea\"}', 0, 'sha', 1, 0, "
                    + "'2027-01-02T00:00:00+00:00', '2027-01-02T00:00:00+00:00', 'alice')"
                )

            db.before_batch_at = (db.batches_run + 2, winner_creates_retry)
            retried = (
                await put(
                    db,
                    _note("idea:retry-race", title="Retried", text="Wins v2"),
                    request_key="r-retry",
                    expected_version=None,
                    caller="bob",
                )
            ).unwrap()
            assert retried["version"] == 2
            assert retried["title"] == "Retried"

            # 3. Update race with differing tags: stale write cannot add or remove record_tags.
            v1 = (
                await put_record(
                    db,
                    _note("idea:upd-race", title="v1", text="Initial", tags=("keep:tag",)),
                    collections=COLLECTIONS,
                    request_key="r-upd-1",
                    caller="alice",
                )
            ).unwrap()
            rec_id = v1["id"]

            def winner_updates(target: LocalD1Database) -> None:
                _ = target.connection.execute(
                    "UPDATE records SET version = 2, text = 'Winner v2' WHERE id = ?", (rec_id,)
                )
                _ = target.connection.execute(
                    "INSERT INTO record_versions (record_id, version, snapshot) VALUES (?, 1, ?)",
                    (rec_id, json.dumps(v1)),
                )

            db.before_batch_at = (db.batches_run + 2, winner_updates)
            upd_loser = await put(
                db,
                _note(
                    "idea:upd-race",
                    title="v2-loser",
                    text="Stale write",
                    tags=("loser:added",),
                ),
                request_key="r-upd-loser",
                expected_version=1,
                caller="bob",
            )
            assert isinstance(upd_loser, Failure)
            assert upd_loser.failure().code == "version_conflict"
            assert (
                db.connection.execute(
                    "SELECT * FROM requests WHERE caller = 'bob' AND request_key = 'r-upd-loser'"
                ).fetchone()
                is None
            )
            upd_tags = [
                r[0]
                for r in db.connection.execute(
                    "SELECT tag FROM record_tags WHERE record_id = ? ORDER BY tag", (rec_id,)
                ).fetchall()
            ]
            assert upd_tags == ["keep:tag", "kind:idea"]

            # 4. Delete race: concurrent version bump prevents delete and preserves _word_notes.
            def winner_bumps_before_delete(target: LocalD1Database) -> None:
                _ = target.connection.execute(
                    "UPDATE records SET version = 3, text = 'Winner v3' WHERE id = ?", (rec_id,)
                )

            db.before_batch_at = (db.batches_run + 2, winner_bumps_before_delete)
            del_loser = await delete(
                db,
                "note",
                key="idea:upd-race",
                request_key="r-del-loser",
                expected_version=2,
                caller="bob",
            )
            assert isinstance(del_loser, Failure)
            assert del_loser.failure().code == "version_conflict"
            assert (
                db.connection.execute(
                    "SELECT * FROM requests WHERE caller = 'bob' AND request_key = 'r-del-loser'"
                ).fetchone()
                is None
            )
            assert (
                db.connection.execute(
                    "SELECT id FROM _word_notes WHERE id = ?", (rec_id,)
                ).fetchone()
                is not None
            )

        asyncio.run(scenario())
    finally:
        db.close()


def test_multi_id_json_each_stays_under_100_bind_param_cap(tmp_path: Path) -> None:
    """Fetching >100 records by ID and listing/paginating stays well under D1's 100-param cap."""
    db = LocalD1Database(tmp_path / "many.sqlite3")
    try:
        _ = db.apply_migrations("store")

        async def scenario() -> None:
            ids: list[int] = []
            for idx in range(150):
                saved = (
                    await put_record(
                        db,
                        _note(
                            f"idea:item-{idx:03d}",
                            title=f"Item {idx}",
                            text=f"Body {idx}",
                            effective_on="2027-01-02",
                        ),
                        collections=COLLECTIONS,
                        request_key=f"k-{idx}",
                        workspace="shared" if idx % 2 == 0 else "team",
                    )
                ).unwrap()
                assert isinstance(saved["id"], int)
                ids.append(saved["id"])

            fetched = await get_records_by_ids(db, ids)
            assert len(fetched) == 150
            assert db.max_params_seen <= 20

            page1, cursor = await list_records(
                db, "note", limit=60, since=date(2027, 1, 1), until=date(2027, 1, 3)
            )
            assert len(page1) == 60
            assert cursor is not None
            page2, cursor2 = await list_records(
                db, "note", after=cursor, limit=100, since=date(2027, 1, 1), until=date(2027, 1, 3)
            )
            assert len(page2) == 90
            assert cursor2 is None

            _ = (
                await put_record(
                    db,
                    _note("idea:dup", title="Dup A"),
                    collections=COLLECTIONS,
                    request_key="dup-a",
                    workspace="shared",
                )
            ).unwrap()
            _ = (
                await put_record(
                    db,
                    _note("idea:dup", title="Dup B"),
                    collections=COLLECTIONS,
                    request_key="dup-b",
                    workspace="team",
                )
            ).unwrap()
            ambig = await get(db, "note", key="idea:dup")
            assert isinstance(ambig, InWorkspaces)
            assert ambig.workspaces == ("shared", "team")

            vers = await versions(db, "note", key="idea:dup", workspace="shared")
            assert vers == ([1], None)

            deleted = (
                await delete_record(
                    db,
                    "note",
                    key="idea:dup",
                    collections=COLLECTIONS,
                    request_key="del-dup",
                    expected_version=1,
                    workspace="shared",
                )
            ).unwrap()
            assert deleted["version"] == 2
            assert deleted["deleted_at"] is not None
            replayed = (
                await delete(
                    db,
                    "note",
                    key="idea:dup",
                    request_key="del-dup",
                    expected_version=1,
                    workspace="shared",
                )
            ).unwrap()
            assert replayed == deleted

        asyncio.run(scenario())
    finally:
        db.close()
