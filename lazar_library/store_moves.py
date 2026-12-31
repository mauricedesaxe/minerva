"""Move a record from one workspace to another. A move repeated with its request key is answered
from its receipt and changes nothing."""

from pydantic import JsonValue
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session

from lazar_library.store import write
from lazar_library.store_records import (
    LOCAL,
    RecordFailure,
    RecordRef,
    receipt_digest,
    record_row,
    resolve,
    snapshot,
    workspace_problem,
)
from lazar_library.store_records_models import StoreRequest
from lazar_library.workspaces import SHARED


def move(
    session: Session,
    collection: str,
    *,
    key: str,
    source: str,
    target: str,
    request_key: str,
    caller: str = LOCAL,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Move a record, its versions and its receipts' answers from one workspace to another. Its
    content, version, `updated_at` and `saved_by` stay as they are. The index learns of it as of
    any change: the record waits for the index until its rows leave the old workspace's namespace
    for the new one's."""
    refused = workspace_problem(source, target)
    if refused is not None:
        return Failure(refused)
    digest = receipt_digest(
        {"operation": "move", "collection": collection, "key": key, "from": source, "to": target},
        workspace=SHARED,
    )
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
        if source == target:
            return Failure(
                RecordFailure(code="invalid_move", message="The record is in that workspace.")
            )
        row = record_row(session, collection, key=key, workspace=source)
        if row is None or row.deleted_at is not None:
            return Failure(RecordFailure(code="missing", message="The record does not exist."))
        if record_row(session, collection, key=key, workspace=target) is not None:
            return Failure(
                RecordFailure(
                    code="taken",
                    message=f"The workspace {target} already holds a record with this key.",
                )
            )
        row.workspace = target
        row.indexed_version = 0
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
