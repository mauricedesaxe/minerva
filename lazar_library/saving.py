"""Check a record against its collection before it is written or deleted."""

import re
from collections.abc import Sequence

from pydantic import JsonValue
from returns.result import Failure, Result
from sqlalchemy.orm import Session

from lazar_library.collections import Collection
from lazar_library.store_records import (
    LOCAL,
    RecordFailure,
    RecordInput,
    delete,
    put,
    workspace_problem,
)
from lazar_library.workspaces import SHARED


def put_record(
    session: Session,
    value: RecordInput,
    *,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    caller: str = LOCAL,
    workspace: str = SHARED,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Save a record in a workspace as its collection says. The receipt covers the record as the caller gave it,
    so a retry matches even when the collection rewrites its data or tags. `caller` is who makes the
    save, which a server takes from the token and never from the record."""
    definition = next((item for item in collections if item.name == value.collection), None)
    if definition is None:
        return Failure(
            RecordFailure(
                code="unknown_collection", message=f"There is no collection {value.collection!r}."
            )
        )
    if re.fullmatch(definition.key_pattern, value.key) is None:
        return Failure(
            RecordFailure(
                code="invalid_key", message=f"The key does not match {definition.key_pattern}"
            )
        )
    if definition.guarded and expected_version is None:
        return Failure(
            RecordFailure(
                code="guarded", message="This collection needs the version the write replaces."
            )
        )
    refused = workspace_problem(workspace)
    if refused is not None:
        return Failure(refused)
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    parsed = definition.validate(value.data)
    if isinstance(parsed, Failure):
        return Failure(RecordFailure(code="invalid_data", message=parsed.failure()))
    data = parsed.unwrap()
    if definition.key_fits is not None and not definition.key_fits(value, data):
        return Failure(
            RecordFailure(
                code="invalid_key", message="The key does not match the record's identity."
            )
        )
    reason = None if definition.refuse_tags is None else definition.refuse_tags(value.tags, data)
    if reason is not None:
        return Failure(RecordFailure(code="refused", message=reason))
    return put(
        session,
        value.model_copy(update={"data": data, "tags": _tags(definition, value, data=data)}),
        request_key=request_key,
        expected_version=expected_version,
        request_value=value,
        caller=caller,
        workspace=workspace,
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
    workspace: str = SHARED,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Delete a record as its collection allows: a guarded one only with the version it replaces.
    The answer is the tombstone, which names `caller` in `saved_by`."""
    definition = next((item for item in collections if item.name == collection), None)
    if definition is None:
        return Failure(
            RecordFailure(
                code="unknown_collection", message=f"There is no collection {collection!r}."
            )
        )
    if definition.guarded and expected_version is None:
        return Failure(
            RecordFailure(
                code="guarded", message="This collection needs the version the delete replaces."
            )
        )
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    return delete(
        session,
        collection,
        key=key,
        request_key=request_key,
        caller=caller,
        workspace=workspace,
        expected_version=expected_version,
    )


def _tags(
    definition: Collection, value: RecordInput, *, data: dict[str, JsonValue]
) -> tuple[str, ...]:
    if definition.derive_tags is None:
        return value.tags
    owned, derived = definition.derive_tags(value, data)
    kept = [tag for tag in value.tags if not tag.startswith(owned)]
    return tuple(sorted({*kept, *derived}))
