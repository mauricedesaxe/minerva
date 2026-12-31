"""Save, read, list and delete versioned records. A write repeated with its request key is answered
from its receipt and changes nothing."""

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Annotated, ClassVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.dates import EFFECTIVE_DAY
from lazar_library.store import write
from lazar_library.store_records_models import Record, RecordTag, RecordVersion, StoreRequest


class RecordInput(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    collection: Annotated[str, Field(min_length=1)]
    key: Annotated[str, Field(min_length=1)]
    title: str
    text: str
    data: dict[str, JsonValue]
    tags: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = ()
    url: str | None = None
    author: str | None = None
    occurred_at: AwareDatetime | None = None
    own: bool = False


class RecordFailure(BaseModel):
    code: str
    message: str


class RecordRef(BaseModel):
    """What a receipt or a saved search keeps in place of a copy of the record."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: int
    version: int
    tags: Annotated[list[str] | None, Field(exclude_if=lambda tags: tags is None)] = None
    """The tags that write saved, only where a host later changed them without a new version."""


LOCAL = "local"
"""The caller of a save made on the store's own computer, by its command or a program."""
_REFERENCE = "$record"


_JSON = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
"""One spelling per value, because hashes of this text decide whether a retried write matches."""


def _content_sha(value: RecordInput) -> str:
    content = f"{value.title}\n\n{value.text}" if value.title else value.text
    return hashlib.sha256(content.encode()).hexdigest()


def _snapshot(session: Session, row: Record) -> dict[str, JsonValue]:
    tags: list[JsonValue] = list(
        session.scalars(
            select(RecordTag.tag).where(RecordTag.record_id == row.id).order_by(RecordTag.tag)
        )
    )
    return {
        "id": row.id,
        "collection": row.collection,
        "key": row.key,
        "title": row.title,
        "text": row.text,
        "data": TypeAdapter(dict[str, JsonValue]).validate_json(row.data),
        "tags": tags,
        "url": row.url,
        "author": row.author,
        "occurred_at": row.occurred_at,
        "own": bool(row.own),
        "content_sha": row.content_sha,
        "version": row.version,
        "indexed_version": row.indexed_version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "deleted_at": row.deleted_at,
        "saved_by": row.saved_by,
    }


def _saved_version(saved: RecordVersion) -> dict[str, JsonValue]:
    """Versions kept before 0.4.0 do not say who saved them."""
    return {"saved_by": None} | TypeAdapter(dict[str, JsonValue]).validate_json(saved.snapshot)


def put(
    session: Session,
    value: RecordInput,
    *,
    request_key: str,
    expected_version: int | None = None,
    request_value: RecordInput | None = None,
    caller: str = LOCAL,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Save a validated record and retain the original result for idempotent retries. A request key
    is the caller's own: the same one from somebody else is a different request."""
    args = {
        "operation": "put",
        "record": (request_value or value).model_dump(mode="json"),
        "expected_version": expected_version,
    }
    digest = hashlib.sha256(_JSON.encode(args).encode()).hexdigest()
    with write(session):
        request = session.get(StoreRequest, (caller, request_key))
        if request is not None:
            if request.argument_digest != digest:
                return Failure(
                    RecordFailure(
                        code="request_conflict", message="Request key has different arguments."
                    )
                )
            record = session.get(Record, request.record_id)
            if record is None:
                raise RuntimeError("request points to a missing record")
            if record.deleted_at is not None:
                return Success(_snapshot(session, record))
            return Success(resolve(session, RecordRef.model_validate_json(request.outcome)))
        row = session.scalar(
            select(Record).where(Record.collection == value.collection, Record.key == value.key)
        )
        current = row.version if row is not None else 0
        if expected_version is not None and current != expected_version:
            return Failure(
                RecordFailure(code="version_conflict", message="The record version has changed.")
            )
        if row is not None and row.deleted_at is not None:
            return Failure(RecordFailure(code="deleted", message="The record is deleted."))
        now = datetime.now(UTC).isoformat()
        if row is None:
            row = Record(
                collection=value.collection,
                key=value.key,
                created_at=now,
                version=1,
                title=value.title,
                text=value.text,
                data=_JSON.encode(value.data),
                own=int(value.own),
                content_sha=_content_sha(value),
                updated_at=now,
            )
            session.add(row)
            session.flush()
        else:
            previous = _snapshot(session, row)
            session.add(
                RecordVersion(
                    record_id=row.id, version=row.version, snapshot=_JSON.encode(previous)
                )
            )
            row.version += 1
            for old_tag in session.scalars(select(RecordTag).where(RecordTag.record_id == row.id)):
                session.delete(old_tag)
            session.flush()
        row.title = value.title
        row.text = value.text
        row.data = _JSON.encode(value.data)
        row.url = value.url
        row.author = value.author
        row.occurred_at = value.occurred_at.isoformat() if value.occurred_at is not None else None
        row.own = int(value.own)
        row.content_sha = _content_sha(value)
        row.updated_at = now
        row.deleted_at = None
        row.saved_by = caller
        for tag in sorted(set(value.tags)):
            session.add(RecordTag(record_id=row.id, tag=tag))
        session.flush()
        result = _snapshot(session, row)
        session.add(
            StoreRequest(
                caller=caller,
                request_key=request_key,
                argument_digest=digest,
                record_id=row.id,
                outcome=RecordRef(id=row.id, version=row.version).model_dump_json(),
            )
        )
    return Success(result)


def get(
    session: Session, collection: str, *, key: str, version: int | None = None
) -> dict[str, JsonValue] | None:
    row = session.scalar(select(Record).where(Record.collection == collection, Record.key == key))
    if row is None:
        return None
    if version is not None and version != row.version:
        saved = session.get(RecordVersion, (row.id, version))
        return None if saved is None else _saved_version(saved)
    return _snapshot(session, row) if version is not None or row.deleted_at is None else None


def resolve(session: Session, ref: RecordRef) -> dict[str, JsonValue]:
    """The record as that version saved it. Its index state is today's when it is still the
    current version, else the state it had when a newer one replaced it."""
    row = session.get(Record, ref.id)
    if row is not None and row.version == ref.version:
        found = _snapshot(session, row)
    else:
        saved = session.get(RecordVersion, (ref.id, ref.version))
        if saved is None:
            raise RuntimeError(f"Record {ref.id} has no version {ref.version}.")
        found = _saved_version(saved)
    return found if ref.tags is None else {**found, "tags": [*ref.tags]}


def reference(ref: RecordRef) -> dict[str, object]:
    """How a saved answer names a record, for `hydrate` to fill in when it is read."""
    return {_REFERENCE: ref.model_dump()}


def hydrate(session: Session, value: object) -> object:
    """A saved answer with every `reference` in it replaced by the record it names."""
    if isinstance(value, list):
        return [hydrate(session, item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.keys() == {_REFERENCE}:
        return resolve(session, RecordRef.model_validate(value[_REFERENCE]))
    return {key: hydrate(session, item) for key, item in value.items()}


def versions(
    session: Session, collection: str, *, key: str, before: int | None = None, limit: int = 50
) -> tuple[list[int], int | None]:
    row = session.scalar(select(Record).where(Record.collection == collection, Record.key == key))
    if row is None:
        return [], None
    statement = select(RecordVersion.version).where(RecordVersion.record_id == row.id)
    if before is not None:
        statement = statement.where(RecordVersion.version < before)
    numbers = list(
        session.scalars(statement.order_by(RecordVersion.version.desc()).limit(limit + 1))
    )
    if before is None or row.version < before:
        numbers.insert(0, row.version)
    page = numbers[:limit]
    return page, page[-1] if len(numbers) > limit else None


def list_records(
    session: Session,
    collection: str,
    *,
    after: str | None = None,
    tags: tuple[str, ...] = (),
    limit: int = 50,
    since: date | None = None,
    until: date | None = None,
    descending: bool = False,
) -> tuple[list[dict[str, JsonValue]], str | None]:
    statement = select(Record).where(Record.collection == collection, Record.deleted_at.is_(None))
    if after is not None:
        statement = statement.where(Record.key < after if descending else Record.key > after)
    for tag in set(tags):
        statement = statement.where(
            Record.id.in_(select(RecordTag.record_id).where(RecordTag.tag == tag))
        )
    if since is not None:
        statement = statement.where(since.isoformat() <= EFFECTIVE_DAY)
    if until is not None:
        statement = statement.where(until.isoformat() > EFFECTIVE_DAY)
    order = Record.key.desc() if descending else Record.key.asc()
    rows = list(session.scalars(statement.order_by(order).limit(limit + 1)))
    page = rows[:limit]
    return ([_snapshot(session, row) for row in page], page[-1].key if len(rows) > limit else None)


def delete(
    session: Session, collection: str, *, key: str, request_key: str, caller: str = LOCAL
) -> Result[dict[str, JsonValue], RecordFailure]:
    digest = hashlib.sha256(
        _JSON.encode({"operation": "delete", "collection": collection, "key": key}).encode()
    ).hexdigest()
    with write(session):
        request = session.get(StoreRequest, (caller, request_key))
        if request is not None:
            if request.argument_digest != digest:
                return Failure(
                    RecordFailure(
                        code="request_conflict", message="Request key has different arguments."
                    )
                )
            return Success(resolve(session, RecordRef.model_validate_json(request.outcome)))
        row = session.scalar(
            select(Record).where(Record.collection == collection, Record.key == key)
        )
        if row is None or row.deleted_at is not None:
            return Failure(RecordFailure(code="missing", message="The record does not exist."))
        session.add(
            RecordVersion(
                record_id=row.id,
                version=row.version,
                snapshot=_JSON.encode(_snapshot(session, row)),
            )
        )
        now = datetime.now(UTC).isoformat()
        row.version += 1
        row.deleted_at = now
        row.saved_by = caller
        row.updated_at = now
        session.flush()
        result = _snapshot(session, row)
        session.add(
            StoreRequest(
                caller=caller,
                request_key=request_key,
                argument_digest=digest,
                record_id=row.id,
                outcome=RecordRef(id=row.id, version=row.version).model_dump_json(),
            )
        )
    return Success(result)
