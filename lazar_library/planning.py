"""Decide which documents an index run embeds, and read back the vectors it cached.

`search_vectors` caches each document's embedding by the hash of the text embedded, so only what
changed is planned. A document no split brings under the embedding limit is skipped and named,
never fatal.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from returns.result import Failure, Result, Success
from sqlalchemy import bindparam, select, update
from sqlalchemy.orm import Session

from lazar_library.chunking import fits_without_counting
from lazar_library.chunks import Plan, TokenCounter, plan, skip_line, stored_counts
from lazar_library.documents import DocId, SearchDocument
from lazar_library.gemini import EMBEDDING_TOKEN_LIMIT, ProviderFailure
from lazar_library.vectors import CachedVector, SearchIndex, SearchVectorRow

COUNT_LOG_THRESHOLD = 5
"""Above this many fresh token counts in one run, `index` says so before it starts them."""
COUNT_REFUSAL_LIMIT = 3
"""Consecutive counts Gemini rejects before the run fails: a dead key rejects every one."""


@dataclass(frozen=True)
class Plans:
    pending: list[Plan]
    """Plans whose embedding the cache lacks."""
    hashes: dict[DocId, str]
    """`embedded_sha256` of every document planned this run, pending or current, so the upsert
    phase can tell a split document's current vector from a stale one."""
    skipped: list[DocId]
    """Documents the run cannot embed. Whatever row and vector each had before stays as it was."""
    counter: TokenCounter


def plan_pending(
    session: Session,
    target: SearchIndex,
    *,
    projected: Sequence[SearchDocument],
    vectors: dict[DocId, CachedVector],
) -> Result[Plans, ProviderFailure]:
    """A document whose cached hash is its content hash and that fits the limit without counting
    is current with no planning at all; every other one is planned, which costs a Gemini count
    only the first time a text over the limit is seen."""
    counter = TokenCounter(
        session, target.client, target.model, stored_counts(session, target.model)
    )
    candidates = [
        document
        for document in projected
        if not _current_unsplit(vectors.get(document.id), document, model=target.embedding_model)
    ]
    to_count = sum(1 for document in candidates if counter.needs_gemini(document.content))
    if to_count > COUNT_LOG_THRESHOLD:
        target.log(
            f"Counting the tokens of {to_count} documents over {EMBEDDING_TOKEN_LIMIT:,} bytes "
            + "with Gemini. Each text is counted once ever."
        )
    return _plan_documents(target, counter, candidates=candidates, vectors=vectors)


def _plan_documents(
    target: SearchIndex,
    counter: TokenCounter,
    *,
    candidates: list[SearchDocument],
    vectors: dict[DocId, CachedVector],
) -> Result[Plans, ProviderFailure]:
    plans = Plans([], {}, [], counter)
    refusals = 0
    for document in candidates:
        planned = plan(document, counter.count)
        refusals = refusals + 1 if isinstance(planned, ProviderFailure) else 0
        if isinstance(planned, ProviderFailure) and _fatal(planned, refusals):
            return Failure(planned)
        if not isinstance(planned, Plan):
            target.log(skip_line(document, planned))
            plans.skipped.append(document.id)
            continue
        plans.hashes[document.id] = planned.embedded_sha256
        if _needs_embedding(vectors.get(document.id), planned, model=target.embedding_model):
            plans.pending.append(planned)
    return Success(plans)


def _fatal(failure: ProviderFailure, refusals: int) -> bool:
    return failure.retryable or refusals >= COUNT_REFUSAL_LIMIT


def _current_unsplit(cached: CachedVector | None, document: SearchDocument, *, model: str) -> bool:
    return (
        cached is not None
        and cached.model == model
        and cached.embedded_sha256 == document.content_sha256
        and fits_without_counting(document.content, EMBEDDING_TOKEN_LIMIT)
    )


def _needs_embedding(cached: CachedVector | None, planned: Plan, *, model: str) -> bool:
    return (
        cached is None or cached.model != model or cached.embedded_sha256 != planned.embedded_sha256
    )


MARK_INDEXED = (
    update(SearchVectorRow)
    .where(SearchVectorRow.doc_id == bindparam("id"))
    .values(indexed_sha256=bindparam("sha"))
    .execution_options(dml_strategy="core_only")
)
"""A plain executemany. The ORM's bulk update by primary key raises on a row another run deleted,
where this skips it."""


def embeddings_for(session: Session, ids: Sequence[DocId]) -> dict[DocId, str]:
    rows = session.execute(
        select(SearchVectorRow.doc_id, SearchVectorRow.embedding).where(
            SearchVectorRow.doc_id.in_(ids)
        )
    ).tuples()
    return {DocId(doc_id): embedding for doc_id, embedding in rows}
