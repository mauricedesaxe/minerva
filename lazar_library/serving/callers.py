"""The people and agents who may call the server, each with a token of their own.

Only a token's hash is kept, and a plain one is enough, because a token is 256 random bits and not a
chosen password. A name is the identity that saves are recorded under, so the name of a
caller who was removed is never given to anyone else.
"""

import hashlib
import secrets
import sqlite3
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, ClassVar

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, TypeAdapter
from pydantic_core import PydanticCustomError
from returns.result import Failure, Result, Success
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.serving.server_file import ServerFile
from lazar_library.store_records import LOCAL
from lazar_library.store_records_models import StoreRequest

_PREFIX = "lzl_"
"""Lets a secret scanner recognize a token that was pasted where it does not belong."""


class CallerKind(StrEnum):
    PERSON = "person"
    AGENT = "agent"


def _not_the_computer_itself(name: str) -> str:
    if name == LOCAL:
        raise PydanticCustomError("reserved", "this name stands for the store's own computer")
    return name


CallerName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$", max_length=60),
    AfterValidator(_not_the_computer_itself),
]


class Caller(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    kind: CallerKind
    added_at: str
    removed_at: str | None


_EVERYONE = "SELECT name, kind, added_at, removed_at FROM callers ORDER BY name"
_BY_NAME = "SELECT name, kind, added_at, removed_at FROM callers WHERE name = ?"
_HOLDER = "SELECT name, kind, added_at, removed_at FROM callers WHERE token_sha256 = ?"
_ADD = """
INSERT INTO callers (name, kind, token_sha256, added_at) VALUES (?, ?, ?, ?)
ON CONFLICT (name) DO UPDATE SET token_sha256 = excluded.token_sha256
"""
_ROW: TypeAdapter[tuple[str, CallerKind, str, str | None]] = TypeAdapter(
    tuple[str, CallerKind, str, str | None]
)


def _caller(row: object) -> Caller:
    name, kind, added_at, removed_at = _ROW.validate_python(row)
    return Caller(name=name, kind=kind, added_at=added_at, removed_at=removed_at)


def has_saved(session: Session, name: str) -> bool:
    """Every save leaves a receipt under its caller, so this also knows a caller whom a lost
    server file no longer names."""
    receipts = select(StoreRequest.caller).where(StoreRequest.caller == name).limit(1)
    return session.scalar(receipts) is not None


def add(
    file: ServerFile, name: str, *, kind: CallerKind, saved_before: bool, new_token: bool
) -> Result[str, str]:
    """The caller's token, which nothing can show again. `new_token` says that a name already in
    use is the same person or agent, who gets a new token in place of the old one."""
    token = f"{_PREFIX}{secrets.token_urlsafe(32)}"
    with file.write() as rows:
        known = _find(rows, name)
        if known is not None and known.removed_at is not None:
            return Failure(f"{name} was removed, and a removed name is never used again")
        if (known is not None or saved_before) and not new_token:
            reason = "already has a token" if known is not None else "has saved notes here before"
            return Failure(
                f"{name} {reason}. For the same person or agent, --new-token makes a new token "
                + "and stops the old one. For anyone else, choose another name"
            )
        _ = rows.execute(
            _ADD,
            (
                name,
                str(kind),
                hashlib.sha256(token.encode()).hexdigest(),
                datetime.now(UTC).isoformat(),
            ),
        )
    return Success(token)


def remove(file: ServerFile, name: str) -> Result[Caller, str]:
    """The name stays, so that it is never used again. Its hash goes, so no token can match it."""
    if all(caller.name != name for caller in everyone(file)):
        return Failure(f"nobody named {name} has a token")
    with file.write() as rows:
        known = _find(rows, name)
        if known is None or known.removed_at is not None:
            return Failure(f"nobody named {name} has a token")
        removed = known.model_copy(update={"removed_at": datetime.now(UTC).isoformat()})
        _ = rows.execute(
            "UPDATE callers SET token_sha256 = NULL, removed_at = ? WHERE name = ?",
            (removed.removed_at, name),
        )
    return Success(removed)


def everyone(file: ServerFile) -> list[Caller]:
    """Removed ones too."""
    with file.read() as rows:
        if rows is None:
            return []
        found = rows.execute(_EVERYONE)
        return [_caller(row) for row in found]


def anyone_may_call(file: ServerFile) -> bool:
    return any(caller.removed_at is None for caller in everyone(file))


def holder(file: ServerFile, token: str) -> str | None:
    """Whose token this is now. Read from the file on every call, so a removal needs no restart."""
    with file.read() as rows:
        if rows is None:
            return None
        found = rows.execute(_HOLDER, (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    caller = None if found is None else _caller(found)
    return None if caller is None or caller.removed_at is not None else caller.name


def _find(rows: sqlite3.Connection, name: str) -> Caller | None:
    found = rows.execute(_BY_NAME, (name,)).fetchone()
    return None if found is None else _caller(found)
