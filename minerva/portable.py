"""Lossless portable SQL export and import between a local SQLite store and Cloudflare D1.

Exports the 9 canonical baseline tables plus `alembic_version` at `library_0003` as D1-safe SQL:
no transaction control (`BEGIN`/`COMMIT`/`ROLLBACK`), no `PRAGMA` statements, foreign-key-safe
table order, and every SQL statement kept within Cloudflare D1's 100,000-byte statement limit
(splitting oversized text columns into `UPDATE ... SET col = col || <chunk>` statements). Optional
gzip compression is supported on export and auto-detected on import.
"""

import gzip
import math
import os
import sqlite3
import tempfile
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from returns.result import Failure, Result, Success

from minerva import backup_aside, store
from minerva.store_errors import StoreUnavailable
from minerva.store_schema import BASELINE
from minerva.store_upgrade import migration_connection, sqlite_driver, upgrade_by_revision

EXPECTED_REVISION = BASELINE.head
"""The baseline Alembic revision portable SQL exports and imports."""

MAX_STATEMENT_BYTES = 100_000
"""Cloudflare D1 rejects any SQL statement larger than 100,000 UTF-8 bytes."""

_GZIP_MAGIC = b"\x1f\x8b"
_STAGING_ALLOWED_PRAGMAS = frozenset({"defer_foreign_keys", "foreign_keys"})


@dataclass(frozen=True)
class TableSpec:
    """One canonical table: its name, exact column order, primary key, and deterministic order."""

    name: str
    columns: tuple[str, ...]
    order_by: str
    primary_key: tuple[str, ...]

    @property
    def quoted_columns(self) -> str:
        return ", ".join(_quote_ident(col) for col in self.columns)

    @property
    def select_sql(self) -> str:
        parts = (
            "SELECT",
            self.quoted_columns,
            "FROM",
            _quote_ident(self.name),
            "ORDER BY",
            self.order_by,
        )
        return " ".join(parts)

    @property
    def insert_prefix(self) -> str:
        parts = ("INSERT INTO", _quote_ident(self.name), f"({self.quoted_columns})", "VALUES")
        return " ".join(parts)

    @property
    def insert_params_sql(self) -> str:
        placeholders = ", ".join("?" for _ in self.columns)
        return " ".join((self.insert_prefix, f"({placeholders})"))


CANONICAL_TABLES: tuple[TableSpec, ...] = (
    TableSpec(
        "records",
        (
            "id",
            "workspace",
            "collection",
            "key",
            "title",
            "text",
            "data",
            "url",
            "author",
            "occurred_at",
            "own",
            "content_sha",
            "version",
            "indexed_version",
            "indexed_workspace",
            "created_at",
            "updated_at",
            "deleted_at",
            "saved_by",
        ),
        "id",
        ("id",),
    ),
    TableSpec("record_tags", ("record_id", "tag"), "record_id, tag", ("record_id", "tag")),
    TableSpec(
        "record_versions",
        ("record_id", "version", "snapshot"),
        "record_id, version",
        ("record_id", "version"),
    ),
    TableSpec(
        "requests",
        ("caller", "request_key", "argument_digest", "record_id", "outcome"),
        "caller, request_key",
        ("caller", "request_key"),
    ),
    TableSpec(
        "index_chunks",
        ("record_id", "chunk", "content_hash", "token_count", "vector_id"),
        "record_id, chunk",
        ("record_id", "chunk"),
    ),
    TableSpec(
        "search_vectors",
        ("doc_id", "embedding_model", "embedding", "embedded_sha256", "indexed_sha256"),
        "doc_id",
        ("doc_id",),
    ),
    TableSpec(
        "search_chunks",
        ("doc_id", "chunk", "section", "embedding"),
        "doc_id, chunk",
        ("doc_id", "chunk"),
    ),
    TableSpec(
        "token_counts",
        ("content_sha256", "model", "tokens"),
        "content_sha256, model",
        ("content_sha256", "model"),
    ),
    TableSpec("index_resets", ("workspace",), "workspace IS NOT NULL, workspace, rowid", ()),
)
"""The 9 canonical baseline tables in foreign-key-safe insertion order (`records` before its
dependents)."""

ALEMBIC_VERSION_TABLE = TableSpec(
    "alembic_version", ("version_num",), "version_num", ("version_num",)
)
"""Alembic's revision marker, exported alongside the 9 canonical tables."""

ALL_PORTABLE_TABLES: tuple[TableSpec, ...] = (*CANONICAL_TABLES, ALEMBIC_VERSION_TABLE)


@dataclass(frozen=True)
class ExportSummary:
    """What `export_sql` wrote."""

    path: str
    gzip: bool
    revision: str
    tables: dict[str, int]
    rows: int
    bytes: int


@dataclass(frozen=True)
class ImportSummary:
    """What `import_sql` built."""

    source: str
    target: str
    revision: str
    tables: dict[str, int]
    rows: int
    replaced: list[str]


def sql_literal(value: object) -> str:
    """Format one SQLite column value as a D1-safe SQL literal.

    Strings containing NUL (`\\x00`) or carriage return (`\\r`) use `CAST(X'...' AS TEXT)` so they
    survive C-string SQL parsers and line-ending normalization losslessly.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"cannot export non-finite float {value!r} as SQL literal")
        return repr(value)
    if isinstance(value, bytes):
        return f"X'{value.hex()}'"
    if isinstance(value, str):
        if "\x00" in value or "\r" in value:
            return f"CAST(X'{value.encode('utf-8').hex()}' AS TEXT)"
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    raise TypeError(f"unsupported SQLite value type: {type(value).__name__}")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def export_sql(
    source: Path,
    output: Path,
    *,
    compress: bool = False,
    replace: bool = False,
) -> Result[ExportSummary, str]:
    """Export a Minerva SQLite store to a D1-safe portable SQL file (plain or gzipped).

    Copies the store's committed state to a temporary snapshot first, so it never blocks writers
    and never modifies the live store file.
    """
    blocked = _check_export_paths(source, output, replace=replace)
    if blocked is not None:
        return Failure(blocked)

    with tempfile.TemporaryDirectory(prefix="minerva-export-") as folder:
        snapshot = Path(folder) / "snapshot.sqlite3"
        try:
            store.copy_committed(source, snapshot)
            store.adopt_file(snapshot, BASELINE)
            sql_text, counts = _dump_verified_sqlite(snapshot)
        except (StoreUnavailable, ValueError) as error:
            return Failure(str(error))

    payload = _encode_payload(sql_text, compress=compress)
    _write_atomic(output, payload)
    return Success(
        ExportSummary(
            path=str(output),
            gzip=compress,
            revision=EXPECTED_REVISION,
            tables=counts,
            rows=sum(counts.values()),
            bytes=len(payload),
        )
    )


def import_sql(
    source: Path,
    target: Path,
    *,
    replace: bool = False,
) -> Result[ImportSummary, str]:
    """Import a plain or gzipped portable SQL dump into a verified `library_0003` SQLite file.

    Accepts portable SQL produced by `minerva export` or the Cloudflare Worker's portable SQL
    export, and also tolerates SQL dumps wrapped in `BEGIN`/`COMMIT` or `PRAGMA defer_foreign_keys`
    with extra non-canonical tables. Staging runs under an authorizer that denies `ATTACH`,
    `DETACH`, and `VACUUM`.
    """
    if not source.is_file():
        return Failure(f"no SQL file at {source}.")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    blocked = _check_import_target(target, stamp=stamp, replace=replace)
    if blocked is not None:
        return Failure(blocked)

    loaded = _read_sql_file(source)
    if isinstance(loaded, Failure):
        return loaded

    with tempfile.TemporaryDirectory(prefix="minerva-import-") as folder:
        staging = Path(folder) / "staging.sqlite3"
        staged = _load_staging(staging, loaded.unwrap())
        if isinstance(staged, Failure):
            return staged

        built = _build_target_file(staging, target.parent)
        if isinstance(built, Failure):
            return built
        staged_target, counts = built.unwrap()

        rechecked = _check_import_target(target, stamp=stamp, replace=replace)
        if rechecked is not None:
            staged_target.unlink(missing_ok=True)
            return Failure(rechecked)

        try:
            replaced = _place_target(staged_target, target, stamp=stamp, replace=replace)
        except OSError as error:
            staged_target.unlink(missing_ok=True)
            return Failure(f"could not move imported store to {target}: {error}")

    return Success(
        ImportSummary(
            source=str(source),
            target=str(target),
            revision=EXPECTED_REVISION,
            tables=counts,
            rows=sum(counts.values()),
            replaced=replaced,
        )
    )


def _check_export_paths(source: Path, output: Path, *, replace: bool) -> str | None:
    if not source.is_file():
        return f"no store at {source}. Save a record first, or correct MINERVA_DATA_DIR"
    if output.is_dir():
        return f"{output} is a folder. Name the file to export to."
    if not output.parent.is_dir():
        return f"no folder at {output.parent}. Create it, or correct the path."
    if output.exists() and not replace:
        return f"{output} exists. Pass --replace to overwrite it."
    return None


def _check_import_target(target: Path, *, stamp: str, replace: bool) -> str | None:
    if target.is_dir():
        return f"{target} is a folder. Name the file to import to."
    if not target.parent.is_dir():
        return f"no folder at {target.parent}. Create it, or correct the path."
    errors: list[str] = []
    if backup_aside.blocked(errors.append, target, stamp=stamp, replace=replace):
        return " ".join(line.removeprefix("Error: ") for line in errors)
    return None


def _dump_verified_sqlite(snapshot: Path) -> tuple[str, dict[str, int]]:
    lines: list[str] = []
    counts: dict[str, int] = {}
    with closing(sqlite3.connect(snapshot)) as connection:
        ddl_by_name = _table_ddl(connection)
        for spec in ALL_PORTABLE_TABLES:
            lines.append(f"{ddl_by_name[spec.name]};")
        for spec in ALL_PORTABLE_TABLES:
            row_count = 0
            for row in connection.execute(spec.select_sql):
                lines.extend(_row_statements(spec, tuple(row)))
                row_count += 1
            if spec.name != ALEMBIC_VERSION_TABLE.name:
                counts[spec.name] = row_count
    return "\n".join(lines) + "\n", counts


def _table_ddl(connection: sqlite3.Connection) -> dict[str, str]:
    rows = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL"
    ).fetchall()
    return {str(name): str(sql) for name, sql in rows}


def _row_statements(spec: TableSpec, row: tuple[object, ...]) -> list[str]:
    literals = ", ".join(sql_literal(value) for value in row)
    direct = " ".join((spec.insert_prefix, f"({literals});"))
    if len(direct.encode("utf-8")) <= MAX_STATEMENT_BYTES:
        return [direct]
    return _split_oversized_row(spec, row)


def _split_oversized_row(spec: TableSpec, row: tuple[object, ...]) -> list[str]:
    if not spec.primary_key:
        raise ValueError(
            f"row in {spec.name} exceeds D1's {MAX_STATEMENT_BYTES}-byte statement limit"
        )
    pk_set = set(spec.primary_key)
    initial_values = list(row)
    deferred: list[tuple[str, str]] = []
    for idx, (col, val) in enumerate(zip(spec.columns, row, strict=True)):
        if col not in pk_set and isinstance(val, str) and val:
            initial_values[idx] = ""
            deferred.append((col, val))
    initial_literals = ", ".join(sql_literal(value) for value in initial_values)
    initial_stmt = " ".join((spec.insert_prefix, f"({initial_literals});"))
    if len(initial_stmt.encode("utf-8")) > MAX_STATEMENT_BYTES:
        raise ValueError(
            f"row in {spec.name} exceeds D1's {MAX_STATEMENT_BYTES}-byte statement limit "
            + "even after splitting text columns"
        )
    where_clause = _pk_where_clause(spec, row)
    statements = [initial_stmt]
    for col, text in deferred:
        statements.extend(_chunked_updates(spec.name, col, text=text, where_clause=where_clause))
    return statements


def _pk_where_clause(spec: TableSpec, row: tuple[object, ...]) -> str:
    by_col = dict(zip(spec.columns, row, strict=True))
    return " AND ".join(
        f"{_quote_ident(col)} = {sql_literal(by_col[col])}" for col in spec.primary_key
    )


def _chunked_updates(table: str, column: str, *, text: str, where_clause: str) -> Iterable[str]:
    col_ident = _quote_ident(column)
    prefix = " ".join(("UPDATE", _quote_ident(table), "SET", col_ident, "=", col_ident, "||")) + " "
    suffix = " " + " ".join(("WHERE", f"{where_clause};"))
    overhead = len(prefix.encode("utf-8")) + len(suffix.encode("utf-8"))
    if overhead + 32 >= MAX_STATEMENT_BYTES:
        raise ValueError(f"primary key in {table} leaves no room for D1 UPDATE chunks")
    pos = 0
    total = len(text)
    while pos < total:
        end = _fit_chunk_end(text, pos, prefix=prefix, suffix=suffix)
        yield f"{prefix}{sql_literal(text[pos:end])}{suffix}"
        pos = end


def _fit_chunk_end(text: str, pos: int, *, prefix: str, suffix: str) -> int:
    remaining = len(text) - pos
    max_raw = MAX_STATEMENT_BYTES - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
    hi = min(remaining, max_raw)
    if _chunk_fits(text[pos : pos + hi], prefix=prefix, suffix=suffix):
        return pos + hi
    lo = 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _chunk_fits(text[pos : pos + mid], prefix=prefix, suffix=suffix):
            lo = mid
        else:
            hi = mid - 1
    if not _chunk_fits(text[pos : pos + lo], prefix=prefix, suffix=suffix):
        raise ValueError(f"single character exceeds D1's {MAX_STATEMENT_BYTES}-byte limit")
    return pos + lo


def _chunk_fits(chunk: str, *, prefix: str, suffix: str) -> bool:
    return len(f"{prefix}{sql_literal(chunk)}{suffix}".encode()) <= MAX_STATEMENT_BYTES


def _encode_payload(sql_text: str, *, compress: bool) -> bytes:
    raw = sql_text.encode("utf-8")
    if not compress:
        return raw
    return gzip.compress(raw, compresslevel=6, mtime=0)


def _write_atomic(output: Path, payload: bytes) -> None:
    fd, raw_temp = tempfile.mkstemp(prefix=f".{output.name}.", dir=output.parent)
    temp_path = Path(raw_temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            _ = handle.write(payload)
        os.replace(temp_path, output)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _read_sql_file(source: Path) -> Result[str, str]:
    try:
        raw = source.read_bytes()
    except OSError as error:
        return Failure(f"could not read {source}: {error}")
    if raw.startswith(_GZIP_MAGIC):
        try:
            raw = gzip.decompress(raw)
        except (gzip.BadGzipFile, OSError, EOFError) as error:
            return Failure(f"invalid gzip SQL file {source}: {error}")
    try:
        return Success(raw.decode("utf-8"))
    except UnicodeDecodeError as error:
        return Failure(f"the SQL file {source} is not valid UTF-8: {error}")


def _staging_authorizer(
    action: int,
    arg1: str | None,
    _arg2: str | None,
    _db_name: str | None,
    _trigger_name: str | None,
) -> int:
    """Deny `ATTACH`, `DETACH` (including `VACUUM` / `VACUUM INTO`), and non-allowlisted
    `PRAGMA`s while executing untrusted SQL in staging."""
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (
        arg1 is None or arg1.lower() not in _STAGING_ALLOWED_PRAGMAS
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _load_staging(staging: Path, sql_text: str) -> Result[None, str]:
    if not sql_text.strip():
        return Failure("the SQL file is empty.")
    with closing(sqlite3.connect(staging)) as connection:
        connection.execute("PRAGMA synchronous = OFF").close()
        connection.execute("PRAGMA journal_mode = MEMORY").close()
        connection.set_authorizer(_staging_authorizer)
        try:
            _ = connection.executescript(sql_text)
        except sqlite3.Error as error:
            return Failure(f"SQL import failed: {error}")
        finally:
            connection.set_authorizer(None)
        return _validate_staging(connection)


def _validate_staging(connection: sqlite3.Connection) -> Result[None, str]:
    tables = {
        str(name)
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if ALEMBIC_VERSION_TABLE.name not in tables:
        return Failure(
            f"the SQL dump has no alembic_version table; expected revision {EXPECTED_REVISION}."
        )
    revisions = [
        str(rev)
        for (rev,) in connection.execute("SELECT version_num FROM alembic_version").fetchall()
    ]
    if revisions != [EXPECTED_REVISION]:
        found = ", ".join(revisions) if revisions else "none"
        return Failure(
            f"the SQL dump is at Alembic revision {found}; expected {EXPECTED_REVISION}."
        )
    for spec in CANONICAL_TABLES:
        if spec.name not in tables:
            return Failure(f"the SQL dump is missing required table {spec.name}.")
        cols = [
            str(row[1])
            for row in connection.execute(
                f"PRAGMA table_info({_quote_ident(spec.name)})"
            ).fetchall()
        ]
        if set(cols) != set(spec.columns):
            return Failure(
                f"table {spec.name} columns do not match {EXPECTED_REVISION}: found {cols}."
            )
    return Success(None)


@cache
def _baseline_template_bytes() -> bytes:
    """Raw SQLite bytes of an empty `BASELINE` (`library_0003`) database, built once per process."""
    with migration_connection("") as connection:
        upgrade_by_revision(connection, schema=BASELINE, current="base")
        return sqlite_driver(connection).serialize()


def _build_target_file(staging: Path, parent: Path) -> Result[tuple[Path, dict[str, int]], str]:
    fd, raw_temp = tempfile.mkstemp(prefix=".minerva-import-", suffix=".sqlite3", dir=parent)
    os.close(fd)
    temp_target = Path(raw_temp)
    try:
        _ = temp_target.write_bytes(_baseline_template_bytes())
        counts = _copy_canonical_rows(staging, temp_target)
        store.adopt_file(temp_target, BASELINE)
    except (sqlite3.Error, StoreUnavailable) as error:
        temp_target.unlink(missing_ok=True)
        return Failure(f"imported store failed verification: {error}")
    except BaseException:
        temp_target.unlink(missing_ok=True)
        raise
    return Success((temp_target, counts))


def _copy_canonical_rows(staging: Path, target: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    with (
        closing(sqlite3.connect(staging)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        _ = dst.execute("PRAGMA foreign_keys = ON")
        with dst:
            for spec in CANONICAL_TABLES:
                rows = src.execute(spec.select_sql).fetchall()
                if rows:
                    _ = dst.executemany(spec.insert_params_sql, rows)
                counts[spec.name] = len(rows)
        fk_broken = dst.execute("PRAGMA foreign_key_check").fetchone()
        if fk_broken is not None:
            raise StoreUnavailable(
                f"foreign key check failed in table {fk_broken[0]} referencing {fk_broken[2]}"
            )
        integrity = dst.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise StoreUnavailable(f"SQLite integrity check failed: {integrity}")
    return counts


def _place_target(staged_target: Path, target: Path, *, stamp: str, replace: bool) -> list[str]:
    replaced: list[str] = []
    if replace:
        notes: list[str] = []
        backup_aside.checkpoint(notes.append, target)
        for existing, aside in backup_aside.asides(target, stamp=stamp):
            os.replace(existing, aside)
            replaced.append(str(aside))
    os.replace(staged_target, target)
    return replaced
