"""Local Cloudflare D1 harness backed by SQLite3 under `workerd`'s `sqlite-policy.h` authorizer.

Enforces Cloudflare D1's exact runtime constraints on every statement:
- `workerd` `src/workerd/util/sqlite-policy.h` authorizer (denies `BEGIN`/`COMMIT`/`ROLLBACK`,
  `SAVEPOINT`, `ATTACH`/`DETACH`, and non-allowlisted `PRAGMA`s)
- Maximum 100 bound parameters per statement
- Maximum 100,000 UTF-8 bytes per SQL statement
- Atomic single-transaction execution for every `db.batch([...])` call
"""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from minerva.d1_protocol import D1_MAX_BIND_PARAMS, D1PreparedStatement, D1Result
from minerva.portable import MAX_STATEMENT_BYTES
from tests.test_portable import split_sql_statements

MIGRATIONS_ROOT = Path(__file__).resolve().parent.parent / "deploy" / "cloudflare" / "migrations"

# Mirror of cloudflare/workerd src/workerd/util/sqlite-policy.h:
# - Allowlisted PRAGMAs (plus read-only `data_version` invoked internally by SQLite's FTS5 vtable)
# - Allowlisted virtual tables (`fts5`, `fts5vocab`)
# - Denied transaction control (`BEGIN`/`COMMIT`/`ROLLBACK`/`SAVEPOINT`) and `ATTACH`/`DETACH`
_WORKERD_ALLOWED_PRAGMAS = frozenset(
    {
        "foreign_keys",
        "defer_foreign_keys",
        "data_version",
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
_WORKERD_ALLOWED_VTABLES = frozenset({"fts5", "fts5vocab"})


def workerd_d1_authorizer(  # noqa: PLR0917  # SQLite set_authorizer callback signature is fixed.
    action: int,
    arg1: str | None,
    arg2: str | None,
    _db_name: str | None,
    _trigger_name: str | None,
) -> int:
    """Mirror of Cloudflare `workerd` `src/workerd/util/sqlite-policy.h` for D1 SQL execution."""
    if action in (
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
    ):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name not in _WORKERD_ALLOWED_PRAGMAS:
            return sqlite3.SQLITE_DENY
        if name == "data_version" and arg2 is not None:
            return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_CREATE_VTABLE
        and (arg2 or "").lower() not in _WORKERD_ALLOWED_VTABLES
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@dataclass(frozen=True)
class LocalD1Result:
    results: list[dict[str, object]]


@dataclass(frozen=True)
class LocalD1Statement:
    sql: str
    params: tuple[object, ...] = ()

    def bind(self, *values: object) -> "LocalD1Statement":
        return LocalD1Statement(self.sql, values)


@dataclass
class LocalD1Database:
    """SQLite-backed `D1Database` enforcing `workerd` D1 policy and atomic `batch` transactions."""

    path: Path
    connection: sqlite3.Connection = field(init=False)
    statements_run: int = field(default=0, init=False)
    batches_run: int = field(default=0, init=False)
    max_params_seen: int = field(default=0, init=False)
    before_batch_at: tuple[int, Callable[["LocalD1Database"], None]] | None = field(
        default=None, init=False
    )

    def __post_init__(self) -> None:
        conn = sqlite3.connect(self.path, isolation_level=None)
        _ = conn.execute("PRAGMA synchronous = OFF")
        _ = conn.execute("PRAGMA foreign_keys = ON")
        self.connection = conn

    def close(self) -> None:
        self.connection.close()

    def prepare(self, query: str) -> LocalD1Statement:
        return LocalD1Statement(query)

    async def batch(self, statements: Sequence[D1PreparedStatement]) -> list[D1Result]:
        self.batches_run += 1
        scheduled = self.before_batch_at
        if scheduled is not None and self.batches_run == scheduled[0]:
            self.before_batch_at = None
            scheduled[1](self)

        local_stmts: list[LocalD1Statement] = []
        for stmt in statements:
            if not isinstance(stmt, LocalD1Statement):
                raise TypeError(f"expected LocalD1Statement, got {type(stmt).__name__}")
            if len(stmt.params) > D1_MAX_BIND_PARAMS:
                raise AssertionError(
                    f"statement binds {len(stmt.params)} params (> {D1_MAX_BIND_PARAMS})"
                )
            sql_bytes = len(stmt.sql.encode("utf-8"))
            if sql_bytes > MAX_STATEMENT_BYTES:
                raise AssertionError(f"statement is {sql_bytes} bytes (> {MAX_STATEMENT_BYTES})")
            local_stmts.append(stmt)

        outputs: list[D1Result] = []
        _ = self.connection.execute("BEGIN")
        self.connection.set_authorizer(workerd_d1_authorizer)
        try:
            for stmt in local_stmts:
                self.statements_run += 1
                self.max_params_seen = max(self.max_params_seen, len(stmt.params))
                cursor = self.connection.execute(stmt.sql, stmt.params)
                if cursor.description is not None:
                    cols = [col[0] for col in cursor.description]
                    rows = [dict(zip(cols, row, strict=True)) for row in cursor.fetchall()]
                else:
                    rows = []
                outputs.append(LocalD1Result(results=rows))
        except BaseException:
            self.connection.set_authorizer(None)
            _ = self.connection.execute("ROLLBACK")
            raise
        self.connection.set_authorizer(None)
        _ = self.connection.execute("COMMIT")
        return outputs

    def apply_migrations(self, kind: str) -> list[str]:
        """Apply every `.sql` file in `deploy/cloudflare/migrations/<kind>/` under D1 policy."""
        folder = MIGRATIONS_ROOT / kind
        files = sorted(folder.glob("*.sql"))
        assert files, f"no migration files in {folder}"
        applied: list[str] = []
        self.connection.set_authorizer(workerd_d1_authorizer)
        try:
            for sql_file in files:
                sql_text = sql_file.read_text(encoding="utf-8")
                for stmt in split_sql_statements(sql_text):
                    assert len(stmt.encode("utf-8")) <= MAX_STATEMENT_BYTES
                    upper = stmt.lstrip().upper()
                    assert not upper.startswith(
                        ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "PRAGMA")
                    ), f"forbidden D1 migration statement in {sql_file.name}: {stmt[:80]!r}"
                    _ = self.connection.execute(stmt)
                applied.append(sql_file.name)
        finally:
            self.connection.set_authorizer(None)
        return applied
