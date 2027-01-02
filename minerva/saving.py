"""Check a record against its collection before it is written or deleted."""

from collections.abc import Sequence

from pydantic import JsonValue
from returns.result import Failure, Result
from sqlalchemy.orm import Session

from minerva.collections import Collection, validate_delete, validate_put
from minerva.store_records import LOCAL, RecordFailure, RecordInput, delete, put


def put_record(
    session: Session,
    value: RecordInput,
    *,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    caller: str = LOCAL,
    workspace: str | None = None,
    request_value: RecordInput | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Save a record in a workspace, `shared` when it names none, as its collection says. The
    receipt covers `request_value` (or `value` as the caller gave it), so a retry matches even when
    the collection or service merges or rewrites data or tags. `caller` is who makes the save,
    which a server takes from the token and never from the record."""
    checked = validate_put(
        value,
        collections=collections,
        request_key=request_key,
        expected_version=expected_version,
        workspace=workspace,
    )
    if isinstance(checked, Failure):
        return checked
    shaped, place = checked.unwrap()
    return put(
        session,
        shaped,
        request_key=request_key,
        expected_version=expected_version,
        request_value=value if request_value is None else request_value,
        caller=caller,
        workspace=place,
    )


def delete_record(
    session: Session,
    collection: str,
    *,
    key: str,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    caller: str = LOCAL,
    workspace: str | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Delete a record from a workspace, `shared` when it names none, as its collection allows: a
    guarded one only with the version it replaces. The answer is the tombstone, which names
    `caller` in `saved_by`."""
    checked = validate_delete(
        collection,
        collections=collections,
        request_key=request_key,
        expected_version=expected_version,
        workspace=workspace,
    )
    if isinstance(checked, Failure):
        return checked
    return delete(
        session,
        collection,
        key=key,
        request_key=request_key,
        caller=caller,
        workspace=checked.unwrap(),
        expected_version=expected_version,
    )
