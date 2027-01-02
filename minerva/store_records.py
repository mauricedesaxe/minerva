"""Save, read, list and delete versioned records. A write repeated with its request key is answered
from its receipt and changes nothing."""

from datetime import UTC, date, datetime
from typing import overload

from pydantic import JsonValue, TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from minerva.dates import EFFECTIVE_DAY
from minerva.record_domain import (
    CANONICAL_JSON as _JSON,
)
from minerva.record_domain import (
    LOCAL as LOCAL,
)
from minerva.record_domain import (
    REFERENCE_KEY as _REFERENCE,
)
from minerva.record_domain import (
    InWorkspaces as InWorkspaces,
)
from minerva.record_domain import (
    ListPosition as ListPosition,
)
from minerva.record_domain import (
    RecordFailure as RecordFailure,
)
from minerva.record_domain import (
    RecordInput as RecordInput,
)
from minerva.record_domain import (
    RecordRef as RecordRef,
)
from minerva.record_domain import (
    content_sha as _content_sha,
)
from minerva.record_domain import (
    next_fields as next_fields,
)
from minerva.record_domain import (
    receipt_digest as receipt_digest,
)
from minerva.record_domain import (
    reference as reference,
)
from minerva.record_domain import (
    workspace_problem as workspace_problem,
)
from minerva.store import write
from minerva.store_records_models import Record, RecordTag, RecordVersion, StoreRequest
from minerva.workspaces import SHARED


def snapshot(session: Session, row: Record) -> dict[str, JsonValue]:
    tags: list[JsonValue] = list(
        session.scalars(
            select(RecordTag.tag).where(RecordTag.record_id == row.id).order_by(RecordTag.tag)
        )
    )
    return {
        "id": row.id,
        "workspace": row.workspace,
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


def _saved_version(saved: RecordVersion, *, workspace: str) -> dict[str, JsonValue]:
    """Versions kept before 0.4.0 do not say who saved them. Every version is in the workspace its
    record is in now, as a move takes the whole history along."""
    kept = TypeAdapter(dict[str, JsonValue]).validate_json(saved.snapshot)
    return {"saved_by": None} | kept | {"workspace": workspace}


def record_row(session: Session, collection: str, *, key: str, workspace: str) -> Record | None:
    return session.scalar(
        select(Record).where(
            Record.workspace == workspace, Record.collection == collection, Record.key == key
        )
    )


def _found(
    session: Session, collection: str, *, key: str, workspace: str | None
) -> Record | InWorkspaces | None:
    """The record in that workspace, or in whichever one holds the key when none is named."""
    if workspace is not None:
        return record_row(session, collection, key=key, workspace=workspace)
    rows = list(
        session.scalars(
            select(Record)
            .where(Record.collection == collection, Record.key == key)
            .order_by(Record.workspace)
        )
    )
    if len(rows) > 1:
        return InWorkspaces(tuple(row.workspace for row in rows))
    return rows[0] if rows else None


def _replayed(
    session: Session, request: StoreRequest, *, digest: str
) -> Result[dict[str, JsonValue], RecordFailure]:
    """The answer a put already gave under this request key, or a conflict when the key now comes
    with other arguments. A record deleted since answers as it is now."""
    if request.argument_digest != digest:
        return Failure(
            RecordFailure(code="request_conflict", message="Request key has different arguments.")
        )
    record = session.get(Record, request.record_id)
    if record is None:
        raise RuntimeError("request points to a missing record")
    if record.deleted_at is not None:
        return Success(snapshot(session, record))
    return Success(resolve(session, RecordRef.model_validate_json(request.outcome)))


def put(
    session: Session,
    value: RecordInput,
    *,
    request_key: str,
    expected_version: int | None = None,
    request_value: RecordInput | None = None,
    caller: str = LOCAL,
    workspace: str = SHARED,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Save a validated record in a workspace and retain the original result for idempotent retries.
    A request key is the caller's own: the same one from somebody else is a different request."""
    refused = workspace_problem(workspace)
    if refused is not None:
        return Failure(refused)
    args = {
        "operation": "put",
        "record": (request_value or value).model_dump(mode="json"),
        "expected_version": expected_version,
    }
    digest = receipt_digest(args, workspace=workspace)
    with write(session):
        request = session.get(StoreRequest, (caller, request_key))
        if request is not None:
            return _replayed(session, request, digest=digest)
        row = record_row(session, value.collection, key=value.key, workspace=workspace)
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
                workspace=workspace,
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
            previous = snapshot(session, row)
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
        result = snapshot(session, row)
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


@overload
def get(
    session: Session, collection: str, *, key: str, version: int | None = None, workspace: str
) -> dict[str, JsonValue] | None: ...
@overload
def get(
    session: Session,
    collection: str,
    *,
    key: str,
    version: int | None = None,
    workspace: None = None,
) -> dict[str, JsonValue] | InWorkspaces | None: ...
def get(
    session: Session,
    collection: str,
    *,
    key: str,
    version: int | None = None,
    workspace: str | None = None,
) -> dict[str, JsonValue] | InWorkspaces | None:
    """Without a workspace, from whichever one holds the key."""
    row = _found(session, collection, key=key, workspace=workspace)
    if not isinstance(row, Record):
        return row
    if version is not None and version != row.version:
        saved = session.get(RecordVersion, (row.id, version))
        return None if saved is None else _saved_version(saved, workspace=row.workspace)
    return snapshot(session, row) if version is not None or row.deleted_at is None else None


def resolve(session: Session, ref: RecordRef) -> dict[str, JsonValue]:
    """The record as that version saved it. Its index state is today's when it is still the
    current version, else the state it had when a newer one replaced it."""
    row = session.get(Record, ref.id)
    if row is not None and row.version == ref.version:
        found = snapshot(session, row)
    else:
        saved = session.get(RecordVersion, (ref.id, ref.version))
        if saved is None or row is None:
            raise RuntimeError(f"Record {ref.id} has no version {ref.version}.")
        found = _saved_version(saved, workspace=row.workspace)
    return found if ref.tags is None else {**found, "tags": [*ref.tags]}


def hydrate(session: Session, value: object) -> object:
    """A saved answer with every `reference` in it replaced by the record it names."""
    if isinstance(value, list):
        return [hydrate(session, item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.keys() == {_REFERENCE}:
        return resolve(session, RecordRef.model_validate(value[_REFERENCE]))
    return {key: hydrate(session, item) for key, item in value.items()}


@overload
def versions(
    session: Session,
    collection: str,
    *,
    key: str,
    before: int | None = None,
    limit: int = 50,
    workspace: str,
) -> tuple[list[int], int | None]: ...
@overload
def versions(
    session: Session,
    collection: str,
    *,
    key: str,
    before: int | None = None,
    limit: int = 50,
    workspace: None = None,
) -> tuple[list[int], int | None] | InWorkspaces: ...
def versions(
    session: Session,
    collection: str,
    *,
    key: str,
    before: int | None = None,
    limit: int = 50,
    workspace: str | None = None,
) -> tuple[list[int], int | None] | InWorkspaces:
    row = _found(session, collection, key=key, workspace=workspace)
    if isinstance(row, InWorkspaces):
        return row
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
    workspace: str | None = None,
) -> tuple[list[dict[str, JsonValue]], ListPosition | None]:
    """By key, then workspace, in one workspace or in every one, from after `after`, a key or the
    `ListPosition` the page before ended at."""
    statement = select(Record).where(Record.collection == collection, Record.deleted_at.is_(None))
    if workspace is not None:
        statement = statement.where(Record.workspace == workspace)
    for tag in set(tags):
        statement = statement.where(
            Record.id.in_(select(RecordTag.record_id).where(RecordTag.tag == tag))
        )
    if since is not None:
        statement = statement.where(since.isoformat() <= EFFECTIVE_DAY)
    if until is not None:
        statement = statement.where(until.isoformat() > EFFECTIVE_DAY)
    if after is not None:
        key = str(after)
        inside = after.workspace if isinstance(after, ListPosition) else None
        beyond = Record.key < key if descending else Record.key > key
        if inside is not None:
            beyond = or_(beyond, and_(Record.key == key, Record.workspace > inside))
        statement = statement.where(beyond)
    order = Record.key.desc() if descending else Record.key.asc()
    rows = list(session.scalars(statement.order_by(order, Record.workspace).limit(limit + 1)))
    page = [snapshot(session, row) for row in rows[:limit]]
    if len(rows) <= limit:
        return page, None
    last, following = rows[limit - 1], rows[limit]
    if following.key != last.key:
        return page, ListPosition(last.key)
    return page, ListPosition(last.key, last.workspace)


def delete(
    session: Session,
    collection: str,
    *,
    key: str,
    request_key: str,
    caller: str = LOCAL,
    workspace: str = SHARED,
    expected_version: int | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Delete a record in a workspace. Its row stays as a tombstone, one version past the last one
    saved, which is kept. A repeated request is answered from its receipt."""
    refused = workspace_problem(workspace)
    if refused is not None:
        return Failure(refused)
    args: dict[str, object] = {"operation": "delete", "collection": collection, "key": key}
    # Only when given, so a retry of a delete made before deletes took a version still matches.
    if expected_version is not None:
        args["expected_version"] = expected_version
    digest = receipt_digest(args, workspace=workspace)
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
        row = record_row(session, collection, key=key, workspace=workspace)
        if row is None or row.deleted_at is not None:
            return Failure(RecordFailure(code="missing", message="The record does not exist."))
        if expected_version is not None and row.version != expected_version:
            return Failure(
                RecordFailure(code="version_conflict", message="The record version has changed.")
            )
        session.add(
            RecordVersion(
                record_id=row.id,
                version=row.version,
                snapshot=_JSON.encode(snapshot(session, row)),
            )
        )
        now = datetime.now(UTC).isoformat()
        row.version += 1
        row.deleted_at = now
        row.saved_by = caller
        row.updated_at = now
        session.flush()
        result = snapshot(session, row)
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
