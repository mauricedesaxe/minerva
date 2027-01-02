"""Lossless portable SQL export/import between SQLite and Cloudflare D1, and `_word_*` schema
exclusion."""

import gzip
import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from minerva import portable, store
from minerva.portable import EXPECTED_REVISION, MAX_STATEMENT_BYTES, import_sql, sql_literal
from minerva.store_errors import StoreUnavailable
from minerva.store_records import get
from minerva.store_schema import BASELINE, SchemaObject, owned_schema
from tests.conftest import TEA, Say

# Allowed PRAGMAs in cloudflare/workerd src/workerd/util/sqlite-policy.h.
_D1_ALLOWED_PRAGMAS = frozenset(
    {
        "foreign_keys",
        "defer_foreign_keys",
        "table_info",
        "table_list",
        "table_xinfo",
        "index_list",
        "index_info",
        "foreign_key_list",
        "quick_check",
        "integrity_check",
        "optimize",
    }
)


def d1_policy_authorizer(
    action: int,
    arg1: str | None,
    _arg2: str | None,
    _db_name: str | None,
    _trigger_name: str | None,
) -> int:
    """Mirror of Cloudflare workerd `src/workerd/util/sqlite-policy.h` for D1 SQL statements."""
    if action in (
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
    ):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (
        arg1 is None or arg1.lower() not in _D1_ALLOWED_PRAGMAS
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def split_sql_statements(sql_text: str) -> list[str]:
    """Split SQL text into complete statements without breaking inside multi-line string
    literals."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql_text.splitlines(keepends=True):
        buffer.append(line)
        candidate = "".join(buffer)
        if candidate.strip() and sqlite3.complete_statement(candidate):
            statements.append(candidate.strip())
            buffer.clear()
    leftover = "".join(buffer).strip()
    if leftover:
        raise AssertionError(f"incomplete trailing SQL statement: {leftover!r}")
    return statements


def execute_under_d1_policy(sql_text: str, target: Path) -> list[str]:
    """Execute every statement one by one under the workerd D1 authorizer and verify no PRAGMA,
    no transaction control, and every statement is within D1's 100,000-byte limit."""
    statements = split_sql_statements(sql_text)
    assert statements, "exported SQL must not be empty"
    with closing(sqlite3.connect(target, isolation_level=None)) as connection:
        _ = connection.execute("PRAGMA synchronous = OFF")
        _ = connection.execute("PRAGMA foreign_keys = ON")
        connection.set_authorizer(d1_policy_authorizer)
        for statement in statements:
            stmt_bytes = len(statement.encode("utf-8"))
            assert stmt_bytes <= MAX_STATEMENT_BYTES, (
                f"statement exceeds D1 {MAX_STATEMENT_BYTES}-byte limit: {stmt_bytes} bytes"
            )
            upper = statement.lstrip().upper()
            assert not upper.startswith(("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "PRAGMA")), (
                f"forbidden statement in D1 export: {statement[:80]!r}"
            )
            _ = connection.execute(statement)
        connection.set_authorizer(None)
    return statements


type TableSnapshot = tuple[tuple[str, ...], list[tuple[object, ...]]]


def snapshot_canonical(db_path: Path) -> dict[str, TableSnapshot]:
    """Independent oracle: read every non-derived table, its column names, and its sorted rows
    directly from `sqlite_master` and `PRAGMA table_info` without reading table definitions from
    `minerva.portable`."""
    snap: dict[str, TableSnapshot] = {}
    with closing(sqlite3.connect(db_path)) as connection:
        table_query = (
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE '_litestream_%' "
            "AND name NOT LIKE '_word_%' "
            "ORDER BY name"
        )
        table_rows = connection.execute(table_query).fetchall()
        for (raw_name,) in table_rows:
            name = str(raw_name)
            cols = tuple(
                str(row[1]) for row in connection.execute(f'PRAGMA table_info("{name}")').fetchall()
            )
            rows = [
                tuple(row)
                for row in connection.execute(" ".join(("SELECT * FROM", f'"{name}"'))).fetchall()
            ]
            rows.sort(key=lambda r: tuple((v is not None, type(v).__name__, str(v)) for v in r))
            snap[name] = (cols, rows)
    return snap


def new_baseline_db(path: Path) -> None:
    from minerva.portable import _baseline_template_bytes

    _ = path.write_bytes(_baseline_template_bytes())


def vector_768(rng: random.Random) -> str:
    return json.dumps([round(rng.uniform(-1.0, 1.0), 6) for _ in range(768)])


def test_owned_schema_ignores_word_derived_tables_alongside_litestream(tmp_path: Path) -> None:
    """D1's derived `_word_*` FTS5 tables, shadow tables, indexes, and triggers are ignored by
    `owned_schema` alongside `_litestream_*`, while unknown tables are still refused."""
    db_path = tmp_path / "library.sqlite3"
    new_baseline_db(db_path)

    with closing(sqlite3.connect(db_path)) as conn, conn:
        _ = conn.execute("CREATE TABLE _litestream_seq (id INTEGER, seq INTEGER)")
        _ = conn.execute("CREATE TABLE _word_notes (doc INTEGER PRIMARY KEY, id INTEGER NOT NULL)")
        _ = conn.execute("CREATE INDEX _word_notes_id ON _word_notes (id)")
        _ = conn.execute("CREATE VIRTUAL TABLE _word_fts USING fts5(title, text, content='')")
        _ = conn.execute("CREATE TRIGGER _word_sync AFTER DELETE ON records BEGIN SELECT 1; END")

    store.adopt_file(db_path, BASELINE)

    sample = [
        SchemaObject("table", "_word_notes", "_word_notes", "CREATE TABLE _word_notes (doc INT)"),
        SchemaObject("table", "_word_fts_data", "_word_fts_data", "CREATE TABLE _word_fts_data ()"),
        SchemaObject("trigger", "_word_sync", "records", "CREATE TRIGGER _word_sync ..."),
        SchemaObject("table", "_litestream_seq", "_litestream_seq", "CREATE TABLE _litestream_seq"),
        SchemaObject("table", "records", "records", "CREATE TABLE records (id INT)"),
    ]
    assert [obj.name for obj in owned_schema(sample)] == ["records"]

    with closing(sqlite3.connect(db_path)) as conn, conn:
        _ = conn.execute("CREATE TABLE unexpected_table (id INTEGER)")
    with pytest.raises(StoreUnavailable, match="table unexpected_table"):
        store.adopt_file(db_path, BASELINE)


@pytest.mark.parametrize("compress", [False, True], ids=["plain", "gzip"])
def test_cli_export_and_import_round_trip_preserves_everything(
    say: Say, tmp_path: Path, *, compress: bool
) -> None:
    """`minerva export` and `minerva import` move a real CLI store losslessly in both plain and
    gzipped formats, including >100 KB notes and >55 KB CRLF notes, preserving IDs, versions,
    tombstones, receipts, tags, workspaces and cached 768-dim vectors."""
    _ = say("put", "--request-key", "k1", stdin=TEA).json_body
    edited = TEA | {"text": "Steep mint tea for four minutes."}
    _ = say("put", "--request-key", "k2", stdin=edited).json_body

    other_ws = TEA | {"key": "idea:oolong", "title": "Oolong", "text": "Roasted leaves."}
    _ = say("put", "--request-key", "k3", "--workspace", "garden", stdin=other_ws).json_body

    tombstone = TEA | {"key": "idea:old", "title": "Old", "text": "Will be deleted."}
    _ = say("put", "--request-key", "k4", stdin=tombstone).json_body
    _ = say("delete", "note", "idea:old", "--request-key", "k5").json_body

    long_text = "Long paragraph about Minerva portability. " * 3000  # ~126 KB > 100 KB D1 cap.
    long_note = TEA | {"key": "idea:long", "title": "Long note", "text": long_text}
    _ = say("put", "--request-key", "k6", stdin=long_note).json_body

    crlf_text = "Line with CRLF ending.\r\n" * 2600  # ~62 KB raw, >124 KB hex-encoded.
    crlf_note = TEA | {"key": "idea:crlf", "title": "CRLF note", "text": crlf_text}
    _ = say("put", "--request-key", "k7", stdin=crlf_note).json_body

    source_db = tmp_path / "library.sqlite3"
    rng = random.Random(42)  # noqa: S311  # Fixed-seed test vector.
    vec = vector_768(rng)
    with closing(sqlite3.connect(source_db)) as conn, conn:
        _ = conn.execute(
            "INSERT INTO search_vectors "
            + "(doc_id, embedding_model, embedding, embedded_sha256, indexed_sha256) "
            + "VALUES (?, ?, ?, ?, ?)",
            ("record:1", "gemini-embedding-001", vec, "sha-emb", "sha-idx"),
        )
        _ = conn.execute(
            "INSERT INTO search_chunks (doc_id, chunk, section, embedding) VALUES (?, ?, ?, ?)",
            ("git:tea:README.md", 0, "Intro", vec),
        )
        _ = conn.execute(
            "INSERT INTO token_counts (content_sha256, model, tokens) VALUES (?, ?, ?)",
            ("sha-emb", "gemini-embedding-001", 128),
        )
        _ = conn.execute("INSERT INTO index_resets (workspace) VALUES (NULL)")
        _ = conn.execute("INSERT INTO index_resets (workspace) VALUES ('garden')")

    ext = ".sql.gz" if compress else ".sql"
    dump_path = tmp_path / f"export{ext}"
    export_args = ["export", "--to-d1-sql", str(dump_path)]
    if compress:
        export_args.append("--gzip")
    exported = say(*export_args).json_body
    assert exported["revision"] == EXPECTED_REVISION
    assert exported["gzip"] is compress
    assert int(str(exported["rows"])) > 0

    raw_bytes = dump_path.read_bytes()
    sql_text = gzip.decompress(raw_bytes).decode("utf-8") if compress else raw_bytes.decode("utf-8")

    d1_db = tmp_path / "d1_direct.sqlite3"
    statements = execute_under_d1_policy(sql_text, d1_db)
    assert any(stmt.startswith('UPDATE "records" SET') for stmt in statements)
    store.adopt_file(d1_db, BASELINE)
    assert snapshot_canonical(d1_db) == snapshot_canonical(source_db)

    restored_dir = tmp_path / "restored"
    restored_dir.mkdir()
    restored_db = restored_dir / "library.sqlite3"
    imported = say("import", "--from-sql", str(dump_path), "--target", str(restored_db)).json_body
    assert imported["revision"] == EXPECTED_REVISION
    assert imported["replaced"] == []
    store.adopt_file(restored_db, BASELINE)
    assert snapshot_canonical(restored_db) == snapshot_canonical(source_db)

    with store.open_session(restored_dir) as reopened:
        got_long = get(reopened.session, "note", key="idea:long")
        got_crlf = get(reopened.session, "note", key="idea:crlf")
        assert isinstance(got_long, dict) and got_long["text"] == long_text
        assert isinstance(got_crlf, dict) and got_crlf["text"] == crlf_text


def test_import_tolerates_wrapped_sql_and_ignores_extra_tables(say: Say, tmp_path: Path) -> None:
    """`minerva import` tolerates SQL dumps wrapped in `PRAGMA defer_foreign_keys` and
    `BEGIN TRANSACTION`/`COMMIT` alongside extra non-canonical tables (such as `_cf_KV`,
    `d1_migrations`, or `_word_notes`) without leaking them into the imported SQLite file."""
    _ = say("put", "--request-key", "tea-1", stdin=TEA).json_body
    source_db = tmp_path / "library.sqlite3"
    plain_dump = tmp_path / "plain.sql"
    _ = say("export", "--to-d1-sql", str(plain_dump)).json_body

    wrapped_dump = tmp_path / "wrapped_export.sql"
    wrapped = "\n".join(
        [
            "PRAGMA defer_foreign_keys=TRUE;",
            "BEGIN TRANSACTION;",
            "CREATE TABLE _cf_KV (key TEXT PRIMARY KEY, value BLOB);",
            "CREATE TABLE d1_migrations (id INTEGER PRIMARY KEY, name TEXT);",
            "CREATE TABLE _word_notes (doc INTEGER PRIMARY KEY, id INTEGER NOT NULL);",
            plain_dump.read_text(encoding="utf-8").rstrip("\n"),
            "INSERT INTO _word_notes (doc, id) VALUES (1, 1);",
            "COMMIT;",
            "",
        ]
    )
    _ = wrapped_dump.write_text(wrapped, encoding="utf-8")

    target_db = tmp_path / "imported.sqlite3"
    result = say("import", "--from-sql", str(wrapped_dump), "--target", str(target_db)).json_body
    assert result["revision"] == EXPECTED_REVISION
    store.adopt_file(target_db, BASELINE)
    assert snapshot_canonical(target_db) == snapshot_canonical(source_db)

    with closing(sqlite3.connect(target_db)) as conn:
        table_names = {
            str(name)
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert not (table_names & {"_cf_KV", "d1_migrations", "_word_notes"})


def test_import_refuses_attach_vacuum_and_live_store_replace(
    say: Say, tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Untrusted SQL cannot ATTACH or VACUUM INTO another file, `--replace` refuses an existing
    live store while empty data folders still import, and a target created mid-import is not
    silently overwritten."""
    _ = say("put", "--request-key", "k1", stdin=TEA).json_body
    dump = tmp_path / "out.sql"
    _ = say("export", "--to-d1-sql", str(dump)).json_body

    # Malicious ATTACH and VACUUM INTO are denied without touching the victim path.
    victim = tmp_path / "victim.sqlite3"
    attach_sql = tmp_path / "attach.sql"
    _ = attach_sql.write_text(
        f"ATTACH DATABASE '{victim}' AS pwn;\nCREATE TABLE pwn.x (a INT);\n", encoding="utf-8"
    )
    assert (
        say("import", "--from-sql", str(attach_sql), "--target", str(tmp_path / "t1.sqlite3")).code
        == 1
    )
    assert not victim.exists()

    vacuum_sql = tmp_path / "vacuum.sql"
    _ = vacuum_sql.write_text(f"VACUUM INTO '{victim}';\n", encoding="utf-8")
    assert (
        say("import", "--from-sql", str(vacuum_sql), "--target", str(tmp_path / "t2.sqlite3")).code
        == 1
    )
    assert not victim.exists()

    # Refuses --replace on the live store (both default target and explicit --target).
    live_db = tmp_path / "library.sqlite3"
    live_before = snapshot_canonical(live_db)
    refused_default = say("import", "--from-sql", str(dump), "--replace")
    assert refused_default.code == 1
    assert "live store" in refused_default.error
    refused_explicit = say("import", "--from-sql", str(dump), "--target", str(live_db), "--replace")
    assert refused_explicit.code == 1
    assert "live store" in refused_explicit.error
    assert snapshot_canonical(live_db) == live_before

    # Importing into an empty data dir still works in one command.
    fresh_dir = tmp_path / "fresh_home"
    fresh_dir.mkdir()
    monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(fresh_dir))
    assert say("import", "--from-sql", str(dump)).code == 0
    assert snapshot_canonical(fresh_dir / "library.sqlite3") == live_before

    # Target created mid-import (between initial check and placement) is refused without overwrite.
    raced = tmp_path / "raced.sqlite3"
    # Test simulates a concurrent process creating the target right before placement.
    original_build = portable._build_target_file  # pyright: ignore[reportPrivateUsage]  # Simulates concurrent target creation before placement.

    def build_with_race(staging: Path, parent: Path) -> object:
        res = original_build(staging, parent)
        _ = raced.write_bytes(b"created-meanwhile")
        return res

    monkeypatch.setattr(portable, "_build_target_file", build_with_race)
    raced_result = import_sql(dump, raced, replace=False)
    assert raced_result.failure() is not None
    assert "exists" in raced_result.failure()
    assert raced.read_bytes() == b"created-meanwhile"


def test_export_and_import_refuse_overwrite_and_bad_inputs(say: Say, tmp_path: Path) -> None:
    """Adverse paths refuse cleanly without damaging existing files, and `--replace` moves a
    non-live existing target aside."""
    missing = say("export", "--to-d1-sql", str(tmp_path / "out.sql"))
    assert missing.code == 1
    assert "no store at" in missing.error

    _ = say("put", "--request-key", "k1", stdin=TEA).json_body
    dump = tmp_path / "out.sql"
    assert say("export", "--to-d1-sql", str(dump)).code == 0

    refused = say("export", "--to-d1-sql", str(dump))
    assert refused.code == 1
    assert "--replace" in refused.error
    assert say("export", "--to-d1-sql", str(dump), "--replace").code == 0

    assert say("import", "--from-sql", str(tmp_path / "nope.sql")).code == 1

    empty_sql = tmp_path / "empty.sql"
    _ = empty_sql.write_text("   \n", encoding="utf-8")
    assert (
        say("import", "--from-sql", str(empty_sql), "--target", str(tmp_path / "a.sqlite3")).code
        == 1
    )

    bad_gz = tmp_path / "bad.sql.gz"
    _ = bad_gz.write_bytes(b"\x1f\x8bnot-actually-gzip")
    assert (
        say("import", "--from-sql", str(bad_gz), "--target", str(tmp_path / "b.sqlite3")).code == 1
    )

    wrong_rev = tmp_path / "wrong_rev.sql"
    _ = wrong_rev.write_text(
        "\n".join(
            [
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY);",
                "INSERT INTO alembic_version VALUES ('library_9999');",
                "",
            ]
        ),
        encoding="utf-8",
    )
    wrong = say("import", "--from-sql", str(wrong_rev), "--target", str(tmp_path / "c.sqlite3"))
    assert wrong.code == 1
    assert "library_9999" in wrong.error
    assert not (tmp_path / "c.sqlite3").exists()

    existing = tmp_path / "existing.sqlite3"
    _ = say("import", "--from-sql", str(dump), "--target", str(existing)).json_body
    refused_imp = say("import", "--from-sql", str(dump), "--target", str(existing))
    assert refused_imp.code == 1
    assert "--replace" in refused_imp.error

    replaced = say(
        "import", "--from-sql", str(dump), "--target", str(existing), "--replace"
    ).json_body
    replaced_list = TypeAdapter(list[str]).validate_python(replaced["replaced"])
    assert len(replaced_list) >= 1
    assert Path(replaced_list[0]).is_file()


def test_sql_literal_handles_edge_values() -> None:
    cases: tuple[tuple[object, str], ...] = (
        (None, "NULL"),
        (True, "1"),
        (False, "0"),
        (42, "42"),
        (3.5, "3.5"),
        (b"\xde\xad", "X'dead'"),
        ("O'Brien", "'O''Brien'"),
    )
    for raw, expected in cases:
        assert sql_literal(raw) == expected
    assert sql_literal("a\x00b").startswith("CAST(X'")
    assert sql_literal("a\rb").startswith("CAST(X'")
    with pytest.raises(ValueError, match="non-finite"):
        _ = sql_literal(float("nan"))
