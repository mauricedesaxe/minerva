"""Bounded formal state-machine check for ingestion job leases, stale-revision rejection, and
idempotent `request_key` replay.

Rules checked exhaustively against the real SQLite `IngestQueue` and `ingest_service` code:
1. Lease exclusivity and expiry: At any moment, an ingest job has at most one active lease holder,
   and another worker can reclaim the job only after the lease has expired.
2. Stale-version and lease guard: Submitting an enrichment for a stale `record_version`, an
   expired lease, or a job leased by another worker is always rejected and never mutates the job
   state or the source record.
3. Idempotent `request_key` replay: Replaying `ingest_submit` with the same `request_key` and
   identical arguments returns the exact same outcome without advancing the record version, while
   reusing a `request_key` with different arguments is always rejected with `request_conflict`.

Bound: Every 3-step action sequence over all 7 actions (7^3 = 343 sequences, checking every 1-, 2-,
and 3-step prefix from the initial pending_mcp state, covering every starting action including
tick_expire, update_record, unleased submit, claim_w1, and claim_w2).
"""

import itertools
from pathlib import Path

from returns.result import Failure, Success
from sqlalchemy.orm import Session

from minerva.captures import Provenance
from minerva.ingest_service import ingest_save, ingest_submit
from minerva.ingest_store import IngestQueue
from minerva.library import Library
from minerva.serving.server_file import beside
from minerva.sources import SOURCE, SourceDocument, SourceEnrichment
from minerva.store_records import get

LIBRARY = Library()
LEASE_SECONDS = 300
BOUND_LENGTH = 3

ACTIONS = (
    "claim_w1",
    "claim_w2",
    "tick_expire",
    "update_record",
    "submit_w1_v1",
    "submit_w2_v1",
    "submit_w1_v1_diff",
)


def _run_sequence(
    session: Session, *, server_path: Path, seq_id: int, sequence: tuple[str, ...]
) -> None:
    clock = [1_700_000_000 + seq_id * 10_000]
    queue = IngestQueue(beside(server_path, LIBRARY.db_file), now=lambda: clock[0])
    ext_id = f"sm-doc-{seq_id}"
    rk_prefix = f"s{seq_id}-"

    doc_v1 = SourceDocument(
        provider="notion",
        external_id=ext_id,
        source_revision="rev-1",
        body_markdown="Initial source markdown.",
    )
    saved = ingest_save(
        session,
        library=LIBRARY,
        queue=queue,
        workspace="team",
        title="State Machine Doc",
        document=doc_v1,
        request_key=f"{rk_prefix}init",
        route="b",
    ).unwrap()
    job_info = saved["job"]
    assert isinstance(job_info, dict)
    job_id = str(job_info["job_id"])

    ref_state = "pending_mcp"
    ref_holder: str | None = None
    ref_expires_at: int | None = None
    ref_record_version = 1
    ref_receipts: dict[tuple[str, str], tuple[str, dict[str, object]]] = {}

    for step in sequence:
        if step in ("claim_w1", "claim_w2"):
            worker = "w1" if step == "claim_w1" else "w2"
            res = queue.claim(
                job_id, holder=worker, lease_seconds=LEASE_SECONDS, expected_route="b"
            )
            active_lease = (
                ref_state == "leased" and ref_expires_at is not None and ref_expires_at > clock[0]
            )
            if ref_state == "done" or active_lease:
                assert isinstance(res, Failure), f"expected claim refusal at {sequence}: {step}"
            else:
                assert isinstance(res, Success), f"expected claim success at {sequence}: {step}"
                ref_state = "leased"
                ref_holder = worker
                ref_expires_at = clock[0] + LEASE_SECONDS
                job = res.unwrap()
                assert job.lease_holder == worker
                assert job.lease_expires_at == ref_expires_at

        elif step == "tick_expire":
            clock[0] += LEASE_SECONDS + 1

        elif step == "update_record":
            if ref_record_version == 1:
                doc_v2 = SourceDocument(
                    provider="notion",
                    external_id=ext_id,
                    source_revision="rev-2",
                    body_markdown="Updated source markdown.",
                )
                _ = ingest_save(
                    session,
                    library=LIBRARY,
                    queue=queue,
                    workspace="team",
                    title="State Machine Doc",
                    document=doc_v2,
                    request_key=f"{rk_prefix}ext-update",
                    route="b",
                    enqueue=False,
                ).unwrap()
                ref_record_version += 1

        elif step in ("submit_w1_v1", "submit_w2_v1", "submit_w1_v1_diff"):
            worker = "w2" if step == "submit_w2_v1" else "w1"
            req_key = f"{rk_prefix}rk2" if step == "submit_w2_v1" else f"{rk_prefix}rk1"
            payload_tag = "B" if step == "submit_w1_v1_diff" else "A"
            summary_text = "Summary A" if payload_tag == "A" else "Summary B"
            enrichment = SourceEnrichment(summary=summary_text)
            provenance = Provenance(model="claude-sub", route="b")

            submit_res = ingest_submit(
                session,
                library=LIBRARY,
                queue=queue,
                job_id=job_id,
                holder=worker,
                record_version=1,
                enrichment=enrichment,
                provenance=provenance,
                request_key=req_key,
            )

            receipt_key = (worker, req_key)
            if receipt_key in ref_receipts:
                prev_tag, prev_outcome = ref_receipts[receipt_key]
                if prev_tag == payload_tag:
                    assert isinstance(submit_res, Success), f"replay must succeed: {sequence}"
                    assert submit_res.unwrap() == prev_outcome
                else:
                    assert isinstance(submit_res, Failure), f"conflict must fail: {sequence}"
                    assert submit_res.failure().code == "request_conflict"
            else:
                lease_valid = (
                    ref_state == "leased"
                    and ref_holder == worker
                    and ref_expires_at is not None
                    and ref_expires_at > clock[0]
                )
                version_matches = ref_record_version == 1
                if lease_valid and version_matches:
                    assert isinstance(submit_res, Success), f"valid submit must succeed: {sequence}"
                    ref_state = "done"
                    ref_holder = None
                    ref_expires_at = None
                    ref_record_version += 1
                    ref_receipts[receipt_key] = (payload_tag, dict(submit_res.unwrap()))
                else:
                    assert isinstance(submit_res, Failure), f"invalid submit must fail: {sequence}"

        actual_job = queue.get(job_id)
        assert actual_job is not None
        assert actual_job.state == ref_state
        assert actual_job.lease_holder == ref_holder
        assert actual_job.lease_expires_at == ref_expires_at
        rec = get(session, SOURCE, key=f"notion:{ext_id}", workspace="team")
        assert isinstance(rec, dict)
        assert rec["version"] == ref_record_version


def test_bounded_state_machine_leases_stale_versions_and_idempotent_replay(tmp_path: Path) -> None:
    """Exhaustively checks all 7^3 = 343 action sequences of length 3 (verifying every 1-, 2-,
    and 3-step prefix from the initial pending_mcp state)."""
    checked = 0
    with LIBRARY.session(tmp_path) as session:
        for sequence in itertools.product(ACTIONS, repeat=BOUND_LENGTH):
            _run_sequence(session, server_path=tmp_path, seq_id=checked, sequence=sequence)
            checked += 1

    assert checked == 343
