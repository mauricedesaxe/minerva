"""Check a record against its collection before it is written or deleted."""

import re
from collections.abc import Sequence

from pydantic import JsonValue
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session

from minerva.collections import Collection
from minerva.store_records import (
    LOCAL,
    RecordFailure,
    RecordInput,
    delete,
    put,
    workspace_problem,
)
from minerva.workspaces import SHARED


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
    definition = _definition(collections, value.collection)
    if isinstance(definition, RecordFailure):
        return Failure(definition)
    place = _admitted(definition, value, expected_version=expected_version, workspace=workspace)
    if isinstance(place, RecordFailure):
        return Failure(place)
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    shaped = _shaped(definition, value)
    if isinstance(shaped, RecordFailure):
        return Failure(shaped)
    return put(
        session,
        shaped,
        request_key=request_key,
        expected_version=expected_version,
        request_value=value if request_value is None else request_value,
        caller=caller,
        workspace=place,
    )


def _definition(collections: Sequence[Collection], name: str) -> Collection | RecordFailure:
    definition = next((item for item in collections if item.name == name), None)
    if definition is None:
        return RecordFailure(code="unknown_collection", message=f"There is no collection {name!r}.")
    return definition


def _admitted(
    definition: Collection,
    value: RecordInput,
    *,
    expected_version: int | None,
    workspace: str | None,
) -> str | RecordFailure:
    """The workspace a save goes to, once its key and the collection's demands are met."""
    if re.fullmatch(definition.key_pattern, value.key) is None:
        return RecordFailure(
            code="invalid_key", message=f"The key does not match {definition.key_pattern}"
        )
    if definition.guarded and expected_version is None:
        return RecordFailure(
            code="guarded", message="This collection needs the version the write replaces."
        )
    place = _workspace(definition, workspace)
    if isinstance(place, RecordFailure):
        return place
    refused = workspace_problem(place)
    return place if refused is None else refused


def _shaped(definition: Collection, value: RecordInput) -> RecordInput | RecordFailure:
    """The record as its collection writes it: typed data, derived tags and written text."""
    parsed = definition.validate(value.data)
    if isinstance(parsed, Failure):
        return RecordFailure(code="invalid_data", message=parsed.failure())
    data = parsed.unwrap()
    if definition.key_fits is not None and not definition.key_fits(value, data):
        return RecordFailure(
            code="invalid_key", message="The key does not match the record's identity."
        )
    reason = None if definition.refuse_tags is None else definition.refuse_tags(value.tags, data)
    if reason is not None:
        return RecordFailure(code="refused", message=reason)
    text = (
        Success(value.text) if definition.write_text is None else definition.write_text(value, data)
    )
    if isinstance(text, Failure):
        return RecordFailure(code="refused", message=text.failure())
    tags = _tags(definition, value, data=data)
    return value.model_copy(update={"data": data, "tags": tags, "text": text.unwrap()})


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
    definition = _definition(collections, collection)
    if isinstance(definition, RecordFailure):
        return Failure(definition)
    if definition.guarded and expected_version is None:
        return Failure(
            RecordFailure(
                code="guarded", message="This collection needs the version the delete replaces."
            )
        )
    place = _workspace(definition, workspace)
    if isinstance(place, RecordFailure):
        return Failure(place)
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    return delete(
        session,
        collection,
        key=key,
        request_key=request_key,
        caller=caller,
        workspace=place,
        expected_version=expected_version,
    )


def _workspace(definition: Collection, workspace: str | None) -> str | RecordFailure:
    if workspace is not None:
        return workspace
    if definition.needs_workspace:
        return RecordFailure(
            code="workspace_required", message="This collection needs the workspace named."
        )
    return SHARED


def _tags(
    definition: Collection, value: RecordInput, *, data: dict[str, JsonValue]
) -> tuple[str, ...]:
    if definition.derive_tags is None:
        return value.tags
    owned, derived = definition.derive_tags(value, data)
    kept = [tag for tag in value.tags if not tag.startswith(owned)]
    return tuple(sorted({*kept, *derived}))
