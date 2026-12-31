"""Send records to the search index, embedding only text the store has no vector for.

A record's rows live in the namespace of its workspace. `indexed_workspace` names the namespace that
may hold them: it is set before rows are sent there, and emptied only once they are gone, so rows a
moved record left behind are always found and removed.
"""

import hashlib
from collections.abc import Collection as Group
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from typing import NamedTuple

from returns.result import Failure, Result, Success
from sqlalchemy import Select, delete, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session
from turbopuffer import NotFoundError, TurbopufferError

from lazar_library.chunks import (
    Plan,
    SearchChunkRow,
    chunk_vectors,
    dropped_chunks_filter,
    measure_tokens,
    plan,
    replace_chunks,
    stale_chunks_filter,
    turbopuffer_rows,
)
from lazar_library.dates import effective_at
from lazar_library.documents import DocId, DocKind, SearchDocument, Source, row_id
from lazar_library.embedding import batches
from lazar_library.gemini import EMBEDDING_USD_PER_MILLION_TOKENS, ProviderFailure
from lazar_library.namespace import STORE_SCHEMA, ContentNamespace
from lazar_library.planning import (
    MARK_INDEXED,
    Plans,
    embeddings_for,
    plan_pending,
)
from lazar_library.store import write
from lazar_library.store_records_models import IndexChunk, Record, RecordTag
from lazar_library.vector_cache import cached_texts, complete
from lazar_library.vectors import SearchIndex, SearchVectorRow, cached_vectors

RECORDS_PER_RUN = 50


@dataclass(frozen=True)
class OverCap:
    """The batch's estimated cost exceeds the cap. Refused before any embedding or upsert, so nothing
    was spent."""

    message: str


class IndexOutcome(NamedTuple):
    embedded: int
    upserted: int
    deleted: int
    skipped: int
    tokens: int
    cost: Decimal


def record_document(row: Record) -> SearchDocument:
    return SearchDocument(
        id=DocId(f"record:{row.id}"),
        source=Source.NOTES,
        kind=DocKind.NOTE,
        author=row.author or "",
        own=bool(row.own),
        published_at=effective_at(row),
        title=row.title,
        text=row.text,
    )


def _reuse_plan(session: Session, target: SearchIndex, *, item: Plan) -> bool:
    candidates = session.scalars(
        select(SearchVectorRow)
        .where(
            SearchVectorRow.doc_id != str(item.document.id),
            SearchVectorRow.embedding_model == target.embedding_model,
            SearchVectorRow.embedded_sha256 == item.embedded_sha256,
        )
        .execution_options(populate_existing=True)
    )
    for cached in candidates:
        chunks = list(
            session.scalars(
                select(SearchChunkRow)
                .where(SearchChunkRow.doc_id == cached.doc_id)
                .order_by(SearchChunkRow.chunk)
            )
        )
        if item.split:
            if [chunk.chunk for chunk in chunks] != [chunk.index for chunk in item.chunks]:
                continue
            vectors = [chunk.embedding for chunk in chunks]
        else:
            if chunks:
                continue
            vectors = [cached.embedding]
        statement = insert(SearchVectorRow).values(
            doc_id=str(item.document.id),
            embedding_model=target.embedding_model,
            embedding=vectors[0],
            embedded_sha256=item.embedded_sha256,
            indexed_sha256=None,
        )
        with write(session):
            _ = session.execute(
                statement.on_conflict_do_update(
                    index_elements=[SearchVectorRow.doc_id],
                    set_={
                        "embedding_model": statement.excluded.embedding_model,
                        "embedding": statement.excluded.embedding,
                        "embedded_sha256": statement.excluded.embedded_sha256,
                        "indexed_sha256": None,
                    },
                )
            )
            replace_chunks(session, item, vectors=vectors)
        return True
    return False


def _upsert_records(
    session: Session,
    target: SearchIndex,
    *,
    records: list[Record],
    documents: list[SearchDocument],
    hashes: dict[DocId, str],
) -> Result[int, ProviderFailure]:
    cached = cached_vectors(session)
    by_doc = {document.id: record for document, record in zip(documents, records, strict=True)}
    due = [
        document
        for document in documents
        if (vector := cached.get(document.id)) is not None
        and vector.model == target.embedding_model
        and vector.embedded_sha256 == hashes.get(document.id, document.content_sha256)
        and _needs_upsert(document, by_doc[document.id], indexed_sha=vector.indexed_sha256)
    ]
    count = 0

    def workspace(document: SearchDocument) -> str:
        return by_doc[document.id].workspace

    for name, group in groupby(sorted(due, key=workspace), key=workspace):
        namespace = target.namespaces.child("workspace", name)
        for some in batches(list(group)):
            records = [by_doc[document.id] for document in some]
            claimed = _claim(session, target, rows=records, workspace=name)
            if isinstance(claimed, Failure):
                return claimed
            batch = [document for document in some if by_doc[document.id].id in claimed.unwrap()]
            if not batch:
                continue
            sent = _send_rows(session, namespace, batch=batch, by_doc=by_doc)
            if isinstance(sent, Failure):
                return sent
            count += len(batch)
    return Success(count)


def _send_rows(
    session: Session,
    namespace: ContentNamespace,
    *,
    batch: Sequence[SearchDocument],
    by_doc: dict[DocId, Record],
) -> Result[None, ProviderFailure]:
    rows, counts = _provider_rows(session, batch, by_doc=by_doc)
    try:
        _ = namespace.write(
            distance_metric="cosine_distance",
            schema=STORE_SCHEMA,
            extra_body={"upsert_rows": rows},
        )
        _ = namespace.write(delete_by_filter=stale_chunks_filter(counts))
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer write failed: {error}", retryable=True))
    with write(session):
        _ = session.execute(
            MARK_INDEXED,
            [{"id": document.id, "sha": document.row_sha256} for document in batch],
        )
    return Success(None)


def _claim(
    session: Session, target: SearchIndex, *, rows: Sequence[Record], workspace: str
) -> Result[set[int], ProviderFailure]:
    """The ids of the records still in `workspace`, now named as held by its namespace. Rows a
    record left in another workspace's namespace are removed first."""
    for row in rows:
        old = row.indexed_workspace
        if old is not None and old != workspace:
            removed = _remove_rows(session, target.namespaces.child("workspace", old), row=row)
            if isinstance(removed, Failure):
                return removed
    ids = [row.id for row in rows]
    with write(session):
        claimed = set(
            session.scalars(
                update(Record)
                .where(Record.id.in_(ids), Record.workspace == workspace)
                .values(indexed_workspace=workspace)
                .returning(Record.id)
            )
        )
    for row in rows:
        session.expire(row, ["workspace", "indexed_workspace"])
    return Success(claimed)


def _remove_rows(
    session: Session, namespace: ContentNamespace, *, row: Record
) -> Result[int, ProviderFailure]:
    """Every row of the record in that namespace. How many ids were named."""
    document_id = DocId(f"record:{row.id}")
    chunks = list(session.scalars(select(IndexChunk).where(IndexChunk.record_id == row.id)))
    ids = sorted({row_id(document_id), *(chunk.vector_id for chunk in chunks)})
    try:
        _ = namespace.write(deletes=ids, delete_by_filter=dropped_chunks_filter([document_id]))
    except NotFoundError:
        pass
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer delete failed: {error}", retryable=True))
    return Success(len(ids))


def _needs_upsert(document: SearchDocument, record: Record, *, indexed_sha: str | None) -> bool:
    return indexed_sha != document.row_sha256 or record.indexed_version != record.version


def _provider_rows(
    session: Session,
    batch: Sequence[SearchDocument],
    *,
    by_doc: dict[DocId, Record],
) -> tuple[list[dict[str, object]], dict[DocId, int]]:
    ids = [document.id for document in batch]
    embeddings = embeddings_for(session, ids)
    chunks = chunk_vectors(session, ids)
    record_ids = [by_doc[doc_id].id for doc_id in ids]
    tags: dict[int, list[str]] = {record_id: [] for record_id in record_ids}
    for record_id, tag in session.execute(
        select(RecordTag.record_id, RecordTag.tag)
        .where(RecordTag.record_id.in_(record_ids))
        .order_by(RecordTag.tag)
    ).tuples():
        tags[record_id].append(tag)
    rows: list[dict[str, object]] = []
    counts: dict[DocId, int] = {}
    for document in batch:
        record = by_doc[document.id]
        for item in turbopuffer_rows(
            document, embeddings[document.id], chunks=chunks.get(document.id, [])
        ):
            item["collection"] = record.collection
            item["tags"] = tags[record.id]
            rows.append(item)
        counts[document.id] = 1 + len(chunks.get(document.id, []))
    return rows, counts


def remove_stale(
    session: Session, target: SearchIndex, *, rows: list[Record]
) -> Result[int, ProviderFailure]:
    """Take deleted and emptied records out of the namespace that holds them, if any does."""
    removed = 0
    for row in rows:
        held = row.indexed_workspace
        if held is not None:
            gone = _remove_rows(session, target.namespaces.child("workspace", held), row=row)
            if isinstance(gone, Failure):
                return gone
            removed += gone.unwrap()
        with write(session):
            _ = session.execute(delete(IndexChunk).where(IndexChunk.record_id == row.id))
            row.indexed_version = row.version
            row.indexed_workspace = None
    return Success(removed)


def _mark_indexed(
    session: Session,
    row: Record,
    *,
    chunks: Plan,
    counted: list[int],
    version: int,
    workspace: str,
) -> None:
    with write(session):
        _ = session.execute(delete(IndexChunk).where(IndexChunk.record_id == row.id))
        for chunk, count in zip(chunks.chunks, counted, strict=True):
            vector_id = row_id(chunks.document.id, chunk.index)
            session.add(
                IndexChunk(
                    record_id=row.id,
                    chunk=chunk.index,
                    content_hash=hashlib.sha256(chunk.text.encode()).hexdigest(),
                    token_count=count,
                    vector_id=vector_id,
                )
            )
        _ = session.execute(
            update(Record)
            .where(
                Record.id == row.id,
                Record.version == version,
                Record.indexed_workspace == workspace,
                Record.workspace == workspace,
            )
            .values(indexed_version=version)
        )


def _group_plans(
    session: Session, target: SearchIndex, *, pending: list[Plan]
) -> tuple[list[Plan], list[Plan]]:
    unique: dict[str, Plan] = {}
    duplicates: list[Plan] = []
    for item in pending:
        if _reuse_plan(session, target, item=item):
            continue
        if item.embedded_sha256 in unique:
            duplicates.append(item)
        else:
            unique[item.embedded_sha256] = item
    return list(unique.values()), duplicates


def _estimate(
    plans: Plans, texts: Iterable[str], *, max_usd: Decimal
) -> Result[tuple[int, Decimal], ProviderFailure | OverCap]:
    tokens = 0
    for text in texts:
        count = measure_tokens(text, plans.counter.count)
        if isinstance(count, ProviderFailure):
            return Failure(count)
        tokens += count
    cost = Decimal(tokens) * Decimal(str(EMBEDDING_USD_PER_MILLION_TOKENS)) / Decimal(1_000_000)
    if cost > max_usd:
        return Failure(OverCap("Indexing exceeds the requested spend cap."))
    return Success((tokens, cost))


def _mark_completed(
    session: Session,
    rows: list[Record],
    *,
    documents: list[SearchDocument],
    versions: dict[int, int],
    workspaces: dict[int, str],
    plans: Plans,
) -> None:
    for row, document in zip(rows, documents, strict=True):
        if row.indexed_version == versions[row.id]:
            continue
        vector = session.scalar(
            select(SearchVectorRow)
            .where(SearchVectorRow.doc_id == str(document.id))
            .execution_options(populate_existing=True)
        )
        if vector is None or vector.indexed_sha256 != document.row_sha256:
            continue
        chunks = plan(document, plans.counter.count)
        if not isinstance(chunks, Plan):
            continue
        counted = _count_chunks(chunks, plans)
        if counted is None:
            continue
        _mark_indexed(
            session,
            row,
            chunks=chunks,
            counted=counted,
            version=versions[row.id],
            workspace=workspaces[row.id],
        )


def _count_chunks(chunks: Plan, plans: Plans) -> list[int] | None:
    counted: list[int] = []
    for chunk in chunks.chunks:
        value = measure_tokens(chunk.text, plans.counter.count)
        if not isinstance(value, int):
            return None
        counted.append(value)
    return counted


def _embed_plans(
    session: Session, target: SearchIndex, *, plans: Plans, max_usd: Decimal
) -> Result[tuple[int, int, Decimal], ProviderFailure | OverCap]:
    unique, duplicates = _group_plans(session, target, pending=plans.pending)
    texts = dict.fromkeys(text for item in unique for text in item.texts)
    reused = cached_texts(session, model=target.embedding_model, texts=texts)
    estimate = _estimate(plans, (text for text in texts if text not in reused), max_usd=max_usd)
    if isinstance(estimate, Failure):
        return Failure(estimate.failure())
    tokens, cost = estimate.unwrap()
    embedded = complete(session, target, plans=unique, reused=reused)
    if isinstance(embedded, Failure):
        return Failure(embedded.failure())
    for item in duplicates:
        if not _reuse_plan(session, target, item=item):
            raise RuntimeError("The newly embedded vector is missing from the cache")
    return Success((embedded.unwrap(), tokens, cost))


def pending_records(
    searchable: Group[str], *, workspaces: Group[str] | None = None
) -> Select[tuple[Record]]:
    """Every searchable record whose current version the index does not hold, in these workspaces
    or in every one."""
    found = select(Record).where(
        Record.collection.in_(searchable), Record.indexed_version != Record.version
    )
    if workspaces is not None:
        found = found.where(Record.workspace.in_(sorted(workspaces)))
    return found.order_by(Record.id)


def index_records(
    session: Session,
    target: SearchIndex,
    *,
    searchable: Group[str],
    max_usd: Decimal,
    record_id: int | None = None,
    workspaces: Group[str] | None = None,
) -> Result[IndexOutcome, ProviderFailure | OverCap]:
    """Index a snapshot; callers serialize concurrent index runs for this namespace."""
    query = pending_records(searchable, workspaces=workspaces).limit(RECORDS_PER_RUN)
    if record_id is not None:
        query = query.where(Record.id == record_id)
    live, stale = _split_records(list(session.scalars(query)))
    documents = [record_document(row) for row in live]
    versions = {row.id: row.version for row in live}
    workspaces_of = {row.id: row.workspace for row in live}
    planned = plan_pending(session, target, projected=documents, vectors=cached_vectors(session))
    if isinstance(planned, Failure):
        return Failure(planned.failure())
    plans = planned.unwrap()
    embedded = _embed_plans(session, target, plans=plans, max_usd=max_usd)
    if isinstance(embedded, Failure):
        return Failure(embedded.failure())
    embedded_count, tokens, cost = embedded.unwrap()
    upserted = _upsert_records(
        session, target, records=live, documents=documents, hashes=plans.hashes
    )
    if isinstance(upserted, Failure):
        return Failure(upserted.failure())
    removed = remove_stale(session, target, rows=stale)
    if isinstance(removed, Failure):
        return Failure(removed.failure())
    _mark_completed(
        session, live, documents=documents, versions=versions, workspaces=workspaces_of, plans=plans
    )
    return Success(
        IndexOutcome(
            embedded_count, upserted.unwrap(), removed.unwrap(), len(plans.skipped), tokens, cost
        )
    )


def _split_records(rows: list[Record]) -> tuple[list[Record], list[Record]]:
    live: list[Record] = []
    stale: list[Record] = []
    for row in rows:
        if row.deleted_at is None and (row.title.strip() or row.text.strip()):
            live.append(row)
        else:
            stale.append(row)
    return live, stale
