"""Cloudflare D1 `MINERVA_SERVER_DB` adapter: caller token hashes and daily Gemini spend.

Kept in its own D1 database separate from `MINERVA_DB` so D1 Time Travel restores of notes never
revive removed caller tokens or reset daily Gemini spend. Zero dependency on SQLAlchemy,
`greenlet`, `fcntl`, or threads.
"""

import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import TypeAdapter, ValidationError
from returns.result import Failure, Result, Success

from minerva.caller_domain import (
    CALLER_PREFIX,
    NANO,
    Caller,
    CallerKind,
    CallerName,
    Reserved,
    to_nano,
)
from minerva.d1_protocol import D1Database, as_int, as_opt_str, as_str, d1_rows, d1_statement

_CALLER_NAME = TypeAdapter[str](CallerName)

_SELECT_CALLER = "SELECT name, kind, added_at, removed_at FROM callers WHERE name = ?"
_INSERT_CALLER_ONCE = """
INSERT INTO callers (name, kind, token_sha256, added_at) VALUES (?, ?, ?, ?)
ON CONFLICT (name) DO NOTHING
RETURNING name
"""
_UPSERT_CALLER = """
INSERT INTO callers (name, kind, token_sha256, added_at) VALUES (?, ?, ?, ?)
ON CONFLICT (name) DO UPDATE SET token_sha256 = excluded.token_sha256
WHERE callers.removed_at IS NULL
RETURNING name
"""
_REMOVE_CALLER = """
UPDATE callers SET token_sha256 = NULL, removed_at = ?
WHERE name = ? AND removed_at IS NULL
RETURNING name, kind, added_at, removed_at
"""
_EVERYONE = "SELECT name, kind, added_at, removed_at FROM callers ORDER BY name"
_ANY_ACTIVE = "SELECT name FROM callers WHERE removed_at IS NULL LIMIT 1"
_HOLDER = "SELECT name FROM callers WHERE token_sha256 = ? AND removed_at IS NULL"
_SELECT_SPEND = "SELECT nano_usd FROM spending WHERE day = ?"
_ENSURE_SPEND_DAY = "INSERT OR IGNORE INTO spending (day, nano_usd) VALUES (?, 0)"
_RESERVE_SPEND = """
UPDATE spending SET nano_usd = nano_usd + ?
WHERE day = ? AND nano_usd + ? <= ?
RETURNING nano_usd
"""
_REFUND_SPEND = """
INSERT INTO spending (day, nano_usd) VALUES (?, ?)
ON CONFLICT (day) DO UPDATE SET nano_usd = spending.nano_usd + excluded.nano_usd
"""


def _caller_from_row(row: dict[str, object]) -> Caller:
    return Caller(
        name=as_str(row["name"]),
        kind=CallerKind(as_str(row["kind"])),
        added_at=as_str(row["added_at"]),
        removed_at=as_opt_str(row["removed_at"]),
    )


async def add_caller(
    server_db: D1Database,
    name: str,
    *,
    kind: CallerKind,
    saved_before: bool,
    new_token: bool,
) -> Result[str, str]:
    """Create or rotate a caller token in `MINERVA_SERVER_DB`, never reusing a removed name and
    never silently overwriting an active token when `new_token` is false."""
    try:
        validated = _CALLER_NAME.validate_python(name)
    except ValidationError as error:
        return Failure(str(error))

    if saved_before and not new_token:
        return Failure(
            f"{validated} has saved notes here before. For the same person or agent, "
            + "--new-token makes a new token and stops the old one. For anyone else, "
            + "choose another name"
        )

    token = f"{CALLER_PREFIX}{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(UTC).isoformat()

    if not new_token:
        written = await server_db.batch(
            [d1_statement(server_db, _INSERT_CALLER_ONCE, validated, str(kind), token_hash, now)]
        )
        if d1_rows(written[0]):
            return Success(token)
        lookup = await server_db.batch([d1_statement(server_db, _SELECT_CALLER, validated)])
        rows = d1_rows(lookup[0])
        if rows and rows[0]["removed_at"] is not None:
            return Failure(f"{validated} was removed, and a removed name is never used again")
        return Failure(
            f"{validated} already has a token. For the same person or agent, --new-token makes a "
            + "new token and stops the old one. For anyone else, choose another name"
        )

    written = await server_db.batch(
        [d1_statement(server_db, _UPSERT_CALLER, validated, str(kind), token_hash, now)]
    )
    if not d1_rows(written[0]):
        return Failure(f"{validated} was removed, and a removed name is never used again")
    return Success(token)


async def remove_caller(server_db: D1Database, name: str) -> Result[Caller, str]:
    """Revoke a caller's token in `MINERVA_SERVER_DB`; the name stays permanently retired."""
    now = datetime.now(UTC).isoformat()
    results = await server_db.batch([d1_statement(server_db, _REMOVE_CALLER, now, name)])
    rows = d1_rows(results[0])
    if not rows:
        return Failure(f"nobody named {name} has a token")
    return Success(_caller_from_row(rows[0]))


async def everyone(server_db: D1Database) -> list[Caller]:
    """All callers in `MINERVA_SERVER_DB`, including removed ones."""
    results = await server_db.batch([d1_statement(server_db, _EVERYONE)])
    return [_caller_from_row(row) for row in d1_rows(results[0])]


async def anyone_may_call(server_db: D1Database) -> bool:
    """Whether at least one active (non-removed) caller exists in `MINERVA_SERVER_DB`."""
    results = await server_db.batch([d1_statement(server_db, _ANY_ACTIVE)])
    return bool(d1_rows(results[0]))


async def token_holder(server_db: D1Database, token: str) -> str | None:
    """Return the active caller name for `token`, or `None` if unknown or removed."""
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    results = await server_db.batch([d1_statement(server_db, _HOLDER, token_hash)])
    rows = d1_rows(results[0])
    return as_str(rows[0]["name"]) if rows else None


@dataclass(frozen=True)
class D1DailyBudget:
    """Atomic daily UTC Gemini spend cap backed by `MINERVA_SERVER_DB`."""

    server_db: D1Database
    limit: Decimal
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    async def spent(self) -> Decimal:
        results = await self.server_db.batch(
            [d1_statement(self.server_db, _SELECT_SPEND, self._today())]
        )
        rows = d1_rows(results[0])
        if not rows:
            return Decimal(0)
        return Decimal(as_int(rows[0]["nano_usd"])) / NANO

    async def reserve(self, usd: Decimal, *, up_to: Decimal) -> Reserved | None:
        """Atomically reserve `usd` for today in one `batch`, or return `None` if over cap."""
        day = self._today()
        wanted = to_nano(usd)
        most = int(min(up_to, self.limit) * NANO)
        results = await self.server_db.batch(
            [
                d1_statement(self.server_db, _ENSURE_SPEND_DAY, day),
                d1_statement(self.server_db, _RESERVE_SPEND, wanted, day, wanted, most),
            ]
        )
        if not d1_rows(results[1]):
            return None
        return Reserved(day=day, usd=Decimal(wanted) / NANO)

    async def give_back(self, reserved: Reserved) -> None:
        """Return an unbilled reservation to `MINERVA_SERVER_DB`."""
        _ = await self.server_db.batch(
            [d1_statement(self.server_db, _REFUND_SPEND, reserved.day, -to_nano(reserved.usd))]
        )

    def _today(self) -> str:
        return self.now().astimezone(UTC).date().isoformat()
