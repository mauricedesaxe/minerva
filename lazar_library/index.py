"""Send records to the search index, embedding only text the store has no vector for."""

import hashlib
from collections.abc import Collection as Group
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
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
from lazar_library.namespace import STORE_SCHEMA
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
RESETTING = -1
"""The `indexed_version` of a record whose rows wait to be cleared from the index. It equals no
version, so the record also counts as pending."""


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
    pending = [
        document
        for document in documents
        if (vector := cached.get(document.id)) is not None
        and vector.model == target.embedding_model
        and vector.embedded_sha256 == hashes.get(document.id, document.content_sha256)
        and _needs_upsert(document, by_doc[document.id], indexed_sha=vector.indexed_sha256)
    ]
    count = 0
    for batch in batches(pending):
        rows, counts = _provider_rows(session, batch, by_doc=by_doc)
        try:
            _ = target.namespace.write(
                distance_metric="cosine_distance",
                schema=STORE_SCHEMA,
                extra_body={"upsert_rows": rows},
            )
            _ = target.namespace.write(delete_by_filter=stale_chunks_filter(counts))
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer write failed: {error}", retryable=True))
        with write(session):
            _ = session.execute(
                MARK_INDEXED,
                [{"id": document.id, "sha": document.row_sha256} for document in batch],
            )
        count += len(batch)
    return Success(count)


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
    removed = 0
    for row in rows:
        document_id = DocId(f"record:{row.id}")
        chunks = list(session.scalars(select(IndexChunk).where(IndexChunk.record_id == row.id)))
        ids = sorted({row_id(document_id), *(chunk.vector_id for chunk in chunks)})
        try:
            _ = target.namespace.write(
                deletes=ids, delete_by_filter=dropped_chunks_filter([document_id])
            )
        except NotFoundError:
            pass
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer delete failed: {error}", retryable=True))
        with write(session):
            _ = session.execute(delete(IndexChunk).where(IndexChunk.record_id == row.id))
            row.indexed_version = row.version
        removed += len(ids)
    return Success(removed)


def start_reset(session: Session, *, searchable: Group[str]) -> None:
    """Ask for the index to be emptied of records and filled again from the vectors the store
    keeps. The mark is durable, so whichever run comes next finishes a reset that broke off."""
    with write(session):
        _ = session.execute(
            update(Record)
            .where(Record.collection.in_(searchable), Record.deleted_at.is_(None))
            .values(indexed_version=RESETTING)
        )


def is_resetting(session: Session, *, searchable: Group[str]) -> bool:
    marked = select(Record.id).where(
        Record.collection.in_(searchable), Record.indexed_version == RESETTING
    )
    return session.scalar(marked.limit(1)) is not None


def finish_reset(
    session: Session, target: SearchIndex, *, searchable: Group[str]
) -> Result[None, ProviderFailure]:
    """The marks go last: until the index is known to be empty of records, it can hold ones this
    store never had, which no later step would remove."""
    try:
        _ = target.namespace.write(delete_by_filter=("collection", "In", sorted(searchable)))
    except NotFoundError:
        pass
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer delete failed: {error}", retryable=True))
    with write(session):
        _ = session.execute(
            update(Record)
            .where(Record.collection.in_(searchable), Record.indexed_version == RESETTING)
            .values(indexed_version=0)
        )
    return Success(None)


def _mark_indexed(
    session: Session, row: Record, *, chunks: Plan, counted: list[int], version: int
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
            .where(Record.id == row.id, Record.version == version)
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


def pending_records(searchable: Group[str]) -> Select[tuple[Record]]:
    """Every searchable record whose current version the index does not hold."""
    return (
        select(Record)
        .where(Record.collection.in_(searchable), Record.indexed_version != Record.version)
        .order_by(Record.id)
    )


def index_records(
    session: Session,
    target: SearchIndex,
    *,
    searchable: Group[str],
    max_usd: Decimal,
    record_id: int | None = None,
) -> Result[IndexOutcome, ProviderFailure | OverCap]:
    """Index a snapshot; callers serialize concurrent index runs for this namespace."""
    query = pending_records(searchable).limit(RECORDS_PER_RUN)
    if record_id is not None:
        query = query.where(Record.id == record_id)
    live, stale = _split_records(list(session.scalars(query)))
    documents = [record_document(row) for row in live]
    versions = {row.id: row.version for row in live}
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
    _mark_completed(session, live, documents=documents, versions=versions, plans=plans)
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
