"""Fixed-seed property test proving lossless round-trip identity for portable SQL export and
import across all 9 canonical tables, `alembic_version`, and Cloudflare D1 policy constraints."""

import gzip
import hashlib
import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

from returns.result import Failure, Success

from minerva import store
from minerva.portable import export_sql, import_sql
from minerva.store_schema import BASELINE
from tests.test_portable import (
    execute_under_d1_policy,
    new_baseline_db,
    snapshot_canonical,
    vector_768,
)

PROPERTY_SEED = "minerva-portable-roundtrip-v1"
PROPERTY_CASES = 30

_WORKSPACES = ("shared", "personal", "client-alpha", "research")
_CALLERS = ("local", "alice", "agent.sync")
_EDGE_TEXTS = (
    "plain note text",
    "O'Brien's tea; -- not a comment",
    "line one\nline two\nline three;",
    "carriage\r\nreturn\rhere",
    "nul\x00byte\x00inside",
    "unicode café 日本語 🍵",
    "quotes \"double\" and 'single'",
    "BEGIN TRANSACTION; COMMIT; PRAGMA user_version = 9;",
)


def _random_text(rng: random.Random, *, allow_empty: bool = True) -> str:
    if allow_empty and rng.random() < 0.2:
        return ""
    count = rng.randint(1, 3)
    return " | ".join(rng.choice(_EDGE_TEXTS) for _ in range(count))


def _insert_record_and_children(
    conn: sqlite3.Connection,
    rng: random.Random,
    *,
    rec_id: int,
    index: int,
    oversized: bool = False,
) -> None:
    workspace = rng.choice(_WORKSPACES)
    title = _random_text(rng, allow_empty=False)
    body = ("Oversized CRLF line\r\n" * 3000) if oversized else _random_text(rng)
    version = rng.randint(1, 3)
    indexed_version = rng.randint(0, version)
    _ = conn.execute(
        """INSERT INTO records (
            id, workspace, collection, "key", title, text, data, url, author,
            occurred_at, own, content_sha, version, indexed_version,
            indexed_workspace, created_at, updated_at, deleted_at, saved_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            rec_id,
            workspace,
            rng.choice(("note", "capture")),
            f"idea:item-{index}-{rec_id}",
            title,
            body,
            json.dumps({"kind": "idea", "note": _random_text(rng)}),
            None if rng.random() < 0.4 else f"https://example.com/{rec_id}",
            None if rng.random() < 0.4 else rng.choice(("Ada", "O'Neil", "日本語")),
            None if rng.random() < 0.4 else "2027-01-02T10:00:00Z",
            rng.choice((0, 1)),
            hashlib.sha256(f"{title}\n{body}".encode()).hexdigest(),
            version,
            indexed_version,
            None if indexed_version == 0 else workspace,
            "2027-01-01T00:00:00Z",
            "2027-01-02T00:00:00Z",
            "2027-01-02T12:00:00Z" if rng.random() < 0.3 else None,
            None if rng.random() < 0.4 else rng.choice(_CALLERS),
        ),
    )
    tag_pool = ("kind:idea", "project:minerva", "status:draft", "tag:café")
    for tag in rng.sample(tag_pool, k=rng.randint(0, len(tag_pool))):
        _ = conn.execute("INSERT INTO record_tags (record_id, tag) VALUES (?, ?)", (rec_id, tag))
    for ver in range(1, version + 1):
        snapshot = json.dumps({"version": ver, "title": title, "text": _random_text(rng)})
        _ = conn.execute(
            "INSERT INTO record_versions (record_id, version, snapshot) VALUES (?, ?, ?)",
            (rec_id, ver, snapshot),
        )
    for req_num in range(rng.randint(0, 2)):
        req_key = f"req-{rec_id}-{req_num}"
        _ = conn.execute(
            "INSERT INTO requests (caller, request_key, argument_digest, record_id, outcome) "
            + "VALUES (?, ?, ?, ?, ?)",
            (
                rng.choice(_CALLERS),
                req_key,
                hashlib.sha256(req_key.encode()).hexdigest(),
                rec_id,
                json.dumps({"id": rec_id, "version": version}),
            ),
        )
    for chunk_idx in range(rng.randint(0, 2)):
        _ = conn.execute(
            "INSERT INTO index_chunks (record_id, chunk, content_hash, token_count, vector_id) "
            + "VALUES (?, ?, ?, ?, ?)",
            (
                rec_id,
                chunk_idx,
                hashlib.sha256(f"{rec_id}:{chunk_idx}".encode()).hexdigest(),
                rng.randint(1, 500),
                f"record:{rec_id}:{chunk_idx}",
            ),
        )


def _insert_aux_tables(conn: sqlite3.Connection, rng: random.Random) -> None:
    for vec_idx in range(rng.randint(0, 3)):
        emb_sha = hashlib.sha256(f"emb:{vec_idx}".encode()).hexdigest()
        _ = conn.execute(
            "INSERT INTO search_vectors "
            + "(doc_id, embedding_model, embedding, embedded_sha256, indexed_sha256) "
            + "VALUES (?, ?, ?, ?, ?)",
            (
                f"record:{vec_idx + 1}",
                "gemini-embedding-001",
                vector_768(rng),
                emb_sha,
                None if rng.random() < 0.5 else emb_sha,
            ),
        )
    for chunk_doc in range(rng.randint(0, 2)):
        for chunk_num in range(rng.randint(1, 2)):
            _ = conn.execute(
                "INSERT INTO search_chunks (doc_id, chunk, section, embedding) VALUES (?, ?, ?, ?)",
                (f"git:repo:doc-{chunk_doc}.md", chunk_num, _random_text(rng), vector_768(rng)),
            )
    for tc_idx in range(rng.randint(0, 3)):
        _ = conn.execute(
            "INSERT INTO token_counts (content_sha256, model, tokens) VALUES (?, ?, ?)",
            (
                hashlib.sha256(f"tc:{tc_idx}".encode()).hexdigest(),
                "gemini-embedding-001",
                rng.randint(1, 2048),
            ),
        )
    for reset_ws in rng.sample((None, "shared", "personal"), k=rng.randint(0, 3)):
        _ = conn.execute("INSERT INTO index_resets (workspace) VALUES (?)", (reset_ws,))


def _populate_random_store(
    db_path: Path, rng: random.Random, *, include_oversized: bool = False
) -> None:
    new_baseline_db(db_path)
    next_id = rng.randint(1, 5)
    count = max(1, rng.randint(0, 10)) if include_oversized else rng.randint(0, 10)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        _ = conn.execute("PRAGMA foreign_keys = ON")
        for index in range(count):
            _insert_record_and_children(
                conn,
                rng,
                rec_id=next_id,
                index=index,
                oversized=include_oversized and index == 0,
            )
            next_id += rng.randint(1, 4)
        _insert_aux_tables(conn, rng)


def test_property_portable_sql_round_trip_identity(tmp_path: Path) -> None:
    """Fixed-seed property test: exporting any valid `library_0003` store to D1-safe SQL (plain or
    gzipped) and importing it back preserves every non-derived table, column and row via an
    independent `sqlite_master` oracle, passes `workerd` D1 policy and 100,000-byte statement
    checks, and passes `store.adopt_file(..., BASELINE)`."""
    rng = random.Random(PROPERTY_SEED)  # noqa: S311  # Fixed-seed deterministic property check.

    for case in range(PROPERTY_CASES):
        case_dir = tmp_path / f"case_{case}"
        case_dir.mkdir()
        src_db = case_dir / "source.sqlite3"
        _populate_random_store(src_db, rng, include_oversized=case < 2)
        expected = snapshot_canonical(src_db)

        compress = rng.choice((False, True))
        dump_path = case_dir / ("dump.sql.gz" if compress else "dump.sql")
        exported = export_sql(src_db, dump_path, compress=compress)
        assert isinstance(exported, Success), f"case {case}: {exported}"

        raw_bytes = dump_path.read_bytes()
        sql_text = (
            gzip.decompress(raw_bytes).decode("utf-8") if compress else raw_bytes.decode("utf-8")
        )

        d1_db = case_dir / "d1.sqlite3"
        _ = execute_under_d1_policy(sql_text, d1_db)
        store.adopt_file(d1_db, BASELINE)
        assert snapshot_canonical(d1_db) == expected, f"case {case}: D1 direct mismatch"

        imported_db = case_dir / "imported.sqlite3"
        imported = import_sql(dump_path, imported_db)
        assert isinstance(imported, Success), f"case {case}: {imported}"
        store.adopt_file(imported_db, BASELINE)
        assert snapshot_canonical(imported_db) == expected, f"case {case}: import_sql mismatch"

    bad_fk_sql = tmp_path / "bad_fk.sql"
    valid_src = tmp_path / "valid_src.sqlite3"
    new_baseline_db(valid_src)
    assert isinstance(export_sql(valid_src, bad_fk_sql), Success)
    with bad_fk_sql.open("a", encoding="utf-8") as handle:
        _ = handle.write("INSERT INTO record_tags (record_id, tag) VALUES (999, 'orphan');\n")
    assert isinstance(import_sql(bad_fk_sql, tmp_path / "bad_fk.sqlite3"), Failure)
