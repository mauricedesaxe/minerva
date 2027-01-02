"""Coordinated source ingestion operations across `records` and `library.server.sqlite3`.

Every MCP tool and CLI verb calls these functions so raw-save-first, SHA-256 skip-when-unchanged,
5-minute lease validation, stale-version rejection, and idempotent `request_key` replay behave
identically everywhere.
"""

import json
from collections.abc import Sequence
from datetime import datetime

from pydantic import JsonValue, TypeAdapter, ValidationError
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session

from minerva.captures import Provenance
from minerva.ingest_store import (
    DEFAULT_LEASE_SECONDS,
    IngestFailure,
    IngestJob,
    IngestQueue,
    Route,
    argument_digest,
)
from minerva.library import Library
from minerva.saving import put_record
from minerva.sources import (
    SOURCE,
    SourceDocument,
    SourceEnrichment,
    source_content_sha,
)
from minerva.store_records import LOCAL, InWorkspaces, RecordInput, get

_DICT_ADAPTER = TypeAdapter(dict[str, JsonValue])


def ingest_save(
    session: Session,
    *,
    library: Library,
    queue: IngestQueue,
    workspace: str,
    title: str,
    document: SourceDocument,
    request_key: str,
    route: Route = "b",
    enqueue: bool = True,
    expected_version: int | None = None,
    tags: Sequence[str] = (),
    url: str | None = None,
    author: str | None = None,
    occurred_at: datetime | None = None,
    own: bool = False,
    caller: str = LOCAL,
) -> Result[dict[str, JsonValue], IngestFailure]:
    """Save a `source` record (raw Markdown first) and optionally enqueue an enrichment job.

    If an existing version already has the exact same raw content SHA-256 and already carries
    model enrichment (or if `sync_state == 'removed'`), preserve enrichment / skip re-queuing.
    """
    existing = _existing_source(session, key=document.key, workspace=workspace)
    unchanged_enriched = _preserve_enrichment_if_unchanged(existing, title=title, incoming=document)
    doc_to_save = unchanged_enriched if unchanged_enriched is not None else document
    caller_value = RecordInput(
        collection=SOURCE,
        key=document.key,
        title=title,
        text="",
        data=_DICT_ADAPTER.validate_python(document.model_dump(mode="json")),
        tags=tuple(tags),
        url=url,
        author=author,
        occurred_at=occurred_at,
        own=own,
    )
    value = caller_value.model_copy(
        update={"data": _DICT_ADAPTER.validate_python(doc_to_save.model_dump(mode="json"))}
    )
    saved = put_record(
        session,
        value,
        collections=library.collections,
        request_key=request_key,
        expected_version=expected_version,
        caller=caller,
        workspace=workspace,
        request_value=caller_value,
    )
    if isinstance(saved, Failure):
        err = saved.failure()
        return Failure(IngestFailure(err.code, err.message))
    record = saved.unwrap()
    version = _int_version(record["version"])
    should_enqueue = (
        enqueue
        and doc_to_save.sync_state == "active"
        and unchanged_enriched is None
        and doc_to_save.machine.empty
    )
    job: IngestJob | None = None
    if should_enqueue:
        job = queue.enqueue(
            workspace=workspace, record_key=doc_to_save.key, record_version=version, route=route
        )
    return Success(
        {
            "record": {k: v for k, v in record.items() if k != "text"},
            "job": None
            if job is None
            else _DICT_ADAPTER.validate_python(job.model_dump(mode="json")),
            "skipped_enrichment": not should_enqueue,
        }
    )


def ingest_claim(
    session: Session,
    queue: IngestQueue,
    *,
    job_id: str,
    holder: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    expected_route: Route | None = None,
) -> Result[dict[str, JsonValue], IngestFailure]:
    """Claim a pending/expired job and return the leased job alongside the current source record."""
    claimed = queue.claim(
        job_id, holder=holder, lease_seconds=lease_seconds, expected_route=expected_route
    )
    if isinstance(claimed, Failure):
        return claimed
    job = claimed.unwrap()
    found = get(session, SOURCE, key=job.record_key, workspace=job.workspace)
    if found is None or isinstance(found, InWorkspaces):
        queue.set_state(
            job.job_id,
            state="failed",
            reason=f"Source record {job.record_key!r} in workspace {job.workspace!r} was not found.",
        )
        return Failure(
            IngestFailure(
                "missing_record",
                f"Source record {job.record_key!r} in workspace {job.workspace!r} was not found.",
            )
        )
    current_version = _int_version(found["version"])
    if current_version != job.record_version:
        reason = (
            f"Record {job.record_key!r} is at version {current_version}, not {job.record_version}."
        )
        queue.set_state(job.job_id, state="failed", reason=reason)
        return Failure(IngestFailure("stale_version", reason))
    return Success(
        {
            "job": _DICT_ADAPTER.validate_python(job.model_dump(mode="json")),
            "record": found,
        }
    )


def ingest_submit(
    session: Session,
    *,
    library: Library,
    queue: IngestQueue,
    job_id: str,
    holder: str,
    record_version: int,
    enrichment: SourceEnrichment,
    provenance: Provenance,
    request_key: str,
) -> Result[dict[str, JsonValue], IngestFailure]:
    """Validate lease, record_version and idempotency, then persist enrichment to `records`."""
    if not request_key:
        return Failure(IngestFailure("invalid_request", "A request_key is required."))
    if enrichment.empty:
        return Failure(
            IngestFailure(
                "empty_enrichment",
                "At least one of summary, takeaways, or extracted_text must be provided.",
            )
        )
    digest = argument_digest(
        {
            "job_id": job_id,
            "record_version": record_version,
            "enrichment": enrichment.model_dump(mode="json"),
            "provenance": provenance.model_dump(mode="json"),
        }
    )
    replayed = queue.lookup_receipt(holder=holder, request_key=request_key, digest=digest)
    if isinstance(replayed, Failure):
        return replayed
    replayed_outcome = replayed.unwrap()
    if replayed_outcome is not None:
        return Success(replayed_outcome)

    validated = queue.validate_lease(job_id, holder=holder, record_version=record_version)
    if isinstance(validated, Failure):
        return validated
    job = validated.unwrap()

    found = get(session, SOURCE, key=job.record_key, workspace=job.workspace)
    if found is None or isinstance(found, InWorkspaces):
        return Failure(
            IngestFailure("missing_record", f"Source record {job.record_key!r} missing.")
        )
    current_version = _int_version(found["version"])
    if current_version != record_version:
        return Failure(
            IngestFailure(
                "stale_version",
                f"Record {job.record_key!r} is at version {current_version}, not {record_version}.",
            )
        )
    updated_doc = _with_enrichment(found["data"], enrichment=enrichment, provenance=provenance)
    if isinstance(updated_doc, Failure):
        return updated_doc

    saved = put_record(
        session,
        _rebuild_input(found, updated_doc.unwrap()),
        collections=library.collections,
        request_key=f"ingest-submit:{job_id}:{holder}:{request_key}",
        expected_version=record_version,
        caller=holder,
        workspace=job.workspace,
    )
    if isinstance(saved, Failure):
        err = saved.failure()
        return Failure(IngestFailure(err.code, err.message))
    saved_record = saved.unwrap()
    outcome: dict[str, JsonValue] = {
        "job_id": job_id,
        "state": "done",
        "record": {k: v for k, v in saved_record.items() if k != "text"},
    }
    completed = queue.complete(
        job_id,
        holder=holder,
        record_version=record_version,
        request_key=request_key,
        digest=digest,
        outcome=outcome,
    )
    if isinstance(completed, Failure):
        return completed
    return Success(outcome)


def _existing_source(
    session: Session, *, key: str, workspace: str
) -> tuple[str, SourceDocument] | None:
    found = get(session, SOURCE, key=key, workspace=workspace)
    if found is None or isinstance(found, InWorkspaces):
        return None
    try:
        doc = SourceDocument.model_validate_json(json.dumps(found["data"]))
    except ValidationError:
        return None
    title = found["title"]
    return (title, doc) if isinstance(title, str) else None


def _preserve_enrichment_if_unchanged(
    existing: tuple[str, SourceDocument] | None, *, title: str, incoming: SourceDocument
) -> SourceDocument | None:
    """When raw content SHA-256 is unchanged and existing already has AI enrichment (and caller
    did not supply new enrichment), keep the existing enrichment so AI work is skipped."""
    if existing is None or not incoming.machine.empty:
        return None
    old_title, old_doc = existing
    if old_doc.machine.empty or old_doc.provenance is None:
        return None
    if source_content_sha(old_title, old_doc) != source_content_sha(title, incoming):
        return None
    return incoming.model_copy(
        update={"machine": old_doc.machine, "provenance": old_doc.provenance}
    )


def _with_enrichment(
    raw_data: JsonValue, *, enrichment: SourceEnrichment, provenance: Provenance
) -> Result[SourceDocument, IngestFailure]:
    try:
        doc = SourceDocument.model_validate_json(json.dumps(raw_data))
    except ValidationError as error:
        return Failure(IngestFailure("invalid_data", str(error)))
    return Success(doc.model_copy(update={"machine": enrichment, "provenance": provenance}))


def _rebuild_input(found: dict[str, JsonValue], doc: SourceDocument) -> RecordInput:
    tags = found.get("tags")
    kept_tags = tuple(
        t
        for t in (tags if isinstance(tags, list) else [])
        if isinstance(t, str) and not t.startswith("status:")
    )
    raw_url = found.get("url")
    raw_author = found.get("author")
    raw_occurred = found.get("occurred_at")
    return RecordInput(
        collection=SOURCE,
        key=doc.key,
        title=str(found["title"]),
        text="",
        data=_DICT_ADAPTER.validate_python(doc.model_dump(mode="json")),
        tags=kept_tags,
        url=raw_url if isinstance(raw_url, str) else None,
        author=raw_author if isinstance(raw_author, str) else None,
        occurred_at=datetime.fromisoformat(raw_occurred) if isinstance(raw_occurred, str) else None,
        own=bool(found.get("own", False)),
    )


def _int_version(raw: JsonValue) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    raise TypeError(f"expected int version, got {type(raw).__name__}")
