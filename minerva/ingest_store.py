"""Server-side persistence for external connectors (AES-256-GCM sealed credentials and sync cursors)
and leased ingestion enrichment jobs in `library.server.sqlite3`.

These tables live beside `callers` and `spending` outside `library.sqlite3`, so portable SQL
exports and store backups never carry sealed credentials, webhook secrets or transient job leases.
"""

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar, Literal
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter
from returns.result import Failure, Result, Success

from minerva.serving.server_file import ServerFile

Route = Literal["a", "b"]
JobState = Literal["pending_api", "pending_mcp", "leased", "done", "over_cap", "failed"]

DEFAULT_LEASE_SECONDS = 300
_SEAL_VERSION = b"\x01"
_NONCE_BYTES = 12

_ENSURE_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS connectors (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        workspace TEXT NOT NULL,
        sealed_credentials BLOB NOT NULL,
        sync_cursor TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_jobs (
        job_id TEXT PRIMARY KEY,
        workspace TEXT NOT NULL,
        record_key TEXT NOT NULL,
        record_version INTEGER NOT NULL,
        route TEXT NOT NULL CHECK (route IN ('a', 'b')),
        state TEXT NOT NULL CHECK (
            state IN ('pending_api', 'pending_mcp', 'leased', 'done', 'over_cap', 'failed')
        ),
        lease_holder TEXT,
        lease_expires_at INTEGER,
        reason TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_receipts (
        holder TEXT NOT NULL,
        request_key TEXT NOT NULL,
        argument_digest TEXT NOT NULL,
        job_id TEXT NOT NULL,
        outcome_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (holder, request_key)
    )
    """,
)

_SELECT_CONNECTOR_BY_ID = """
SELECT id, provider, workspace, sealed_credentials, sync_cursor, updated_at
FROM connectors WHERE id = ?
"""
_SELECT_CONNECTORS_ALL = """
SELECT id, provider, workspace, sealed_credentials, sync_cursor, updated_at
FROM connectors ORDER BY id
"""
_SELECT_CONNECTORS_BY_WS = """
SELECT id, provider, workspace, sealed_credentials, sync_cursor, updated_at
FROM connectors WHERE workspace = ? ORDER BY id
"""
_SELECT_JOB_BY_ID = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs WHERE job_id = ?
"""
_SELECT_JOB_BY_KEY = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs
WHERE workspace = ? AND record_key = ? AND record_version = ? AND route = ?
"""
_SELECT_PENDING_ALL = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs
WHERE route = ?
  AND (
      state = ?
      OR (route = 'a' AND state = 'over_cap')
      OR (state = 'leased' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
  )
ORDER BY updated_at ASC, job_id ASC LIMIT ?
"""
_SELECT_PENDING_BY_WS = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs
WHERE route = ?
  AND (
      state = ?
      OR (route = 'a' AND state = 'over_cap')
      OR (state = 'leased' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
  )
  AND workspace = ?
ORDER BY updated_at ASC, job_id ASC LIMIT ?
"""
_SELECT_RECENT_ALL = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs ORDER BY updated_at DESC LIMIT ?
"""
_SELECT_RECENT_BY_WS = """
SELECT job_id, workspace, record_key, record_version, route, state,
       lease_holder, lease_expires_at, reason, updated_at
FROM ingest_jobs WHERE workspace = ? ORDER BY updated_at DESC LIMIT ?
"""
_SELECT_RECEIPT = """
SELECT argument_digest, job_id, outcome_json
FROM ingest_receipts WHERE holder = ? AND request_key = ?
"""

_CONNECTOR_ROW = TypeAdapter(tuple[str, str, str, bytes, str | None, str])
_JOB_ROW = TypeAdapter(
    tuple[str, str, str, int, Route, JobState, str | None, int | None, str | None, str]
)
_RECEIPT_ROW = TypeAdapter(tuple[str, str, str])
_COUNT_ROW = TypeAdapter(tuple[JobState, int])
_JSON_DICT = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True)
class IngestFailure:
    code: str
    message: str


class Connector(BaseModel):
    """Metadata of a configured external connector; credentials stay sealed in the database."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    id: str
    provider: str
    workspace: str
    sync_cursor: str | None = None
    updated_at: str


class IngestJob(BaseModel):
    """One enrichment job for a specific `(workspace, record_key, record_version)`."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    job_id: str
    workspace: str
    record_key: str
    record_version: int
    route: Route
    state: JobState
    lease_holder: str | None = None
    lease_expires_at: int | None = None
    reason: str | None = None
    updated_at: str


def _ensure(conn: sqlite3.Connection) -> None:
    for statement in _ENSURE_TABLES:
        _ = conn.execute(statement)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)
    ).fetchone()
    return row is not None


def _connector_aad(*, connector_id: str, provider: str, workspace: str) -> bytes:
    return f"{connector_id}:{provider}:{workspace}".encode()


def seal_credentials(
    key: bytes,
    *,
    connector_id: str,
    provider: str,
    workspace: str,
    credentials: Mapping[str, JsonValue],
) -> Result[bytes, str]:
    """Seal connector credentials with AES-256-GCM bound to connector identity via AAD."""
    if len(key) != 32:
        return Failure("seal key must be 32 bytes for AES-256-GCM")
    nonce = os.urandom(_NONCE_BYTES)
    plaintext = json.dumps(dict(credentials), sort_keys=True, separators=(",", ":")).encode()
    aad = _connector_aad(connector_id=connector_id, provider=provider, workspace=workspace)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return Success(_SEAL_VERSION + nonce + ciphertext)


def unseal_credentials(
    key: bytes,
    *,
    connector_id: str,
    provider: str,
    workspace: str,
    blob: bytes,
) -> Result[dict[str, JsonValue], str]:
    """Decrypt and validate AES-256-GCM sealed connector credentials."""
    if len(key) != 32:
        return Failure("seal key must be 32 bytes for AES-256-GCM")
    if len(blob) < 1 + _NONCE_BYTES + 16 or blob[:1] != _SEAL_VERSION:
        return Failure("sealed credentials have an unsupported format")
    nonce = blob[1 : 1 + _NONCE_BYTES]
    ciphertext = blob[1 + _NONCE_BYTES :]
    aad = _connector_aad(connector_id=connector_id, provider=provider, workspace=workspace)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag:
        return Failure("sealed credentials could not be decrypted with the current seal key")
    try:
        return Success(_JSON_DICT.validate_json(plaintext))
    except ValueError as error:
        return Failure(f"unsealed credentials are invalid JSON: {error}")


def argument_digest(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(dict(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class ConnectorStore:
    """CRUD for sealed connectors in `library.server.sqlite3`."""

    file: ServerFile

    def save(
        self,
        *,
        connector_id: str,
        provider: str,
        workspace: str,
        seal_key: bytes,
        credentials: Mapping[str, JsonValue],
        sync_cursor: str | None = None,
    ) -> Result[Connector, str]:
        sealed = seal_credentials(
            seal_key,
            connector_id=connector_id,
            provider=provider,
            workspace=workspace,
            credentials=credentials,
        )
        if isinstance(sealed, Failure):
            return sealed
        now = datetime.now(UTC).isoformat()
        with self.file.write() as conn:
            _ensure(conn)
            _ = conn.execute(
                """
                INSERT INTO connectors (
                    id, provider, workspace, sealed_credentials, sync_cursor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    provider = excluded.provider,
                    workspace = excluded.workspace,
                    sealed_credentials = excluded.sealed_credentials,
                    sync_cursor = COALESCE(excluded.sync_cursor, connectors.sync_cursor),
                    updated_at = excluded.updated_at
                """,
                (
                    connector_id,
                    provider,
                    workspace,
                    sealed.unwrap(),
                    sync_cursor,
                    now,
                ),
            )
            row = conn.execute(_SELECT_CONNECTOR_BY_ID, (connector_id,)).fetchone()
        return Success(_connector_from_row(row))

    def get(self, connector_id: str) -> Connector | None:
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "connectors"):
                return None
            row = conn.execute(_SELECT_CONNECTOR_BY_ID, (connector_id,)).fetchone()
        return None if row is None else _connector_from_row(row)

    def read_credentials(
        self, connector_id: str, *, seal_key: bytes
    ) -> Result[dict[str, JsonValue], str]:
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "connectors"):
                return Failure(f"connector {connector_id!r} not found")
            row = conn.execute(_SELECT_CONNECTOR_BY_ID, (connector_id,)).fetchone()
        if row is None:
            return Failure(f"connector {connector_id!r} not found")
        cid, provider, workspace, blob, _, _ = _CONNECTOR_ROW.validate_python(row)
        return unseal_credentials(
            seal_key, connector_id=cid, provider=provider, workspace=workspace, blob=blob
        )

    def list_all(self, *, workspace: str | None = None) -> list[Connector]:
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "connectors"):
                return []
            if workspace is None:
                rows = conn.execute(_SELECT_CONNECTORS_ALL).fetchall()
            else:
                rows = conn.execute(_SELECT_CONNECTORS_BY_WS, (workspace,)).fetchall()
        return [_connector_from_row(row) for row in rows]

    def update_cursor(self, connector_id: str, sync_cursor: str | None) -> bool:
        with self.file.write() as conn:
            _ensure(conn)
            cur = conn.execute(
                "UPDATE connectors SET sync_cursor = ?, updated_at = ? WHERE id = ?",
                (sync_cursor, datetime.now(UTC).isoformat(), connector_id),
            )
            return cur.rowcount > 0

    def delete(self, connector_id: str) -> bool:
        with self.file.write() as conn:
            _ensure(conn)
            cur = conn.execute("DELETE FROM connectors WHERE id = ?", (connector_id,))
            return cur.rowcount > 0


@dataclass(frozen=True)
class IngestQueue:
    """Leased job queue and idempotent submit receipts in `library.server.sqlite3`."""

    file: ServerFile
    now: Callable[[], int] = lambda: int(time.time())

    def enqueue(
        self, *, workspace: str, record_key: str, record_version: int, route: Route
    ) -> IngestJob:
        """Create a pending job for `(workspace, record_key, record_version, route)`, or return
        the existing job idempotently if one already exists."""
        initial_state: JobState = "pending_api" if route == "a" else "pending_mcp"
        ts = datetime.now(UTC).isoformat()
        with self.file.write() as conn:
            _ensure(conn)
            existing = conn.execute(
                _SELECT_JOB_BY_KEY, (workspace, record_key, record_version, route)
            ).fetchone()
            if existing is not None:
                return _job_from_row(existing)
            job_id = f"job-{uuid4().hex[:16]}"
            _ = conn.execute(
                """
                INSERT INTO ingest_jobs (
                    job_id, workspace, record_key, record_version, route, state,
                    lease_holder, lease_expires_at, reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                """,
                (job_id, workspace, record_key, record_version, route, initial_state, ts),
            )
            return IngestJob(
                job_id=job_id,
                workspace=workspace,
                record_key=record_key,
                record_version=record_version,
                route=route,
                state=initial_state,
                updated_at=ts,
            )

    def get(self, job_id: str) -> IngestJob | None:
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "ingest_jobs"):
                return None
            row = conn.execute(_SELECT_JOB_BY_ID, (job_id,)).fetchone()
        return None if row is None else _job_from_row(row)

    def list_pending(
        self, *, route: Route = "b", workspace: str | None = None, limit: int = 50
    ) -> list[IngestJob]:
        """List pending jobs for `route`, plus leased jobs whose lease has expired."""
        pending_state: JobState = "pending_api" if route == "a" else "pending_mcp"
        now_s = self.now()
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "ingest_jobs"):
                return []
            if workspace is None:
                rows = conn.execute(
                    _SELECT_PENDING_ALL, (route, pending_state, now_s, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    _SELECT_PENDING_BY_WS, (route, pending_state, now_s, workspace, limit)
                ).fetchall()
        return [_job_from_row(row) for row in rows]

    def claim(
        self,
        job_id: str,
        *,
        holder: str,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        expected_route: Route | None = None,
    ) -> Result[IngestJob, IngestFailure]:
        """Atomically acquire a time-bounded lease on a pending or expired-lease job."""
        if lease_seconds <= 0:
            return Failure(IngestFailure("invalid_lease", "lease_seconds must be positive"))
        now_s = self.now()
        expires_at = now_s + lease_seconds
        ts = datetime.now(UTC).isoformat()
        with self.file.write() as conn:
            _ensure(conn)
            row = conn.execute(_SELECT_JOB_BY_ID, (job_id,)).fetchone()
            if row is None:
                return Failure(IngestFailure("missing", f"Job {job_id!r} does not exist."))
            job = _job_from_row(row)
            refused = _claim_refusal(job, now_s=now_s, expected_route=expected_route)
            if refused is not None:
                return Failure(refused)
            _ = conn.execute(
                """
                UPDATE ingest_jobs
                SET state = 'leased', lease_holder = ?, lease_expires_at = ?,
                    reason = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (holder, expires_at, ts, job_id),
            )
            return Success(
                job.model_copy(
                    update={
                        "state": "leased",
                        "lease_holder": holder,
                        "lease_expires_at": expires_at,
                        "reason": None,
                        "updated_at": ts,
                    }
                )
            )

    def lookup_receipt(
        self, *, holder: str, request_key: str, digest: str
    ) -> Result[dict[str, JsonValue] | None, IngestFailure]:
        """Check whether `(holder, request_key)` was already completed."""
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "ingest_receipts"):
                return Success(None)
            row = conn.execute(_SELECT_RECEIPT, (holder, request_key)).fetchone()
        if row is None:
            return Success(None)
        stored_digest, _, outcome_json = _RECEIPT_ROW.validate_python(row)
        if stored_digest != digest:
            return Failure(
                IngestFailure(
                    "request_conflict",
                    "This request_key was already used for a different ingest submission.",
                )
            )
        return Success(_JSON_DICT.validate_json(outcome_json))

    def validate_lease(
        self, job_id: str, *, holder: str, record_version: int
    ) -> Result[IngestJob, IngestFailure]:
        """Verify that `holder` currently holds an unexpired lease on `job_id` at `record_version`."""
        now_s = self.now()
        job = self.get(job_id)
        if job is None:
            return Failure(IngestFailure("missing", f"Job {job_id!r} does not exist."))
        refused = _complete_refusal(job, holder=holder, record_version=record_version, now_s=now_s)
        if refused is not None:
            return Failure(refused)
        return Success(job)

    def complete(
        self,
        job_id: str,
        *,
        holder: str,
        record_version: int,
        request_key: str,
        digest: str,
        outcome: Mapping[str, JsonValue],
    ) -> Result[IngestJob, IngestFailure]:
        """Atomically verify the lease, mark the job done, and save the idempotency receipt."""
        now_s = self.now()
        ts = datetime.now(UTC).isoformat()
        outcome_json = json.dumps(dict(outcome), sort_keys=True, ensure_ascii=False)
        with self.file.write() as conn:
            _ensure(conn)
            receipt = conn.execute(_SELECT_RECEIPT, (holder, request_key)).fetchone()
            if receipt is not None:
                stored_digest, _, _ = _RECEIPT_ROW.validate_python(receipt)
                if stored_digest != digest:
                    return Failure(
                        IngestFailure(
                            "request_conflict",
                            "This request_key was already used for a different ingest submission.",
                        )
                    )
                existing = conn.execute(_SELECT_JOB_BY_ID, (job_id,)).fetchone()
                if existing is not None:
                    return Success(_job_from_row(existing))
            row = conn.execute(_SELECT_JOB_BY_ID, (job_id,)).fetchone()
            if row is None:
                return Failure(IngestFailure("missing", f"Job {job_id!r} does not exist."))
            job = _job_from_row(row)
            refused = _complete_refusal(
                job, holder=holder, record_version=record_version, now_s=now_s
            )
            if refused is not None:
                return Failure(refused)
            _ = conn.execute(
                """
                UPDATE ingest_jobs
                SET state = 'done', lease_holder = NULL, lease_expires_at = NULL,
                    reason = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (ts, job_id),
            )
            _ = conn.execute(
                """
                INSERT INTO ingest_receipts (
                    holder, request_key, argument_digest, job_id, outcome_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (holder, request_key, digest, job_id, outcome_json, ts),
            )
            return Success(
                job.model_copy(
                    update={
                        "state": "done",
                        "lease_holder": None,
                        "lease_expires_at": None,
                        "reason": None,
                        "updated_at": ts,
                    }
                )
            )

    def set_state(
        self,
        job_id: str,
        *,
        state: Literal["pending_api", "pending_mcp", "over_cap", "failed"],
        reason: str,
    ) -> None:
        with self.file.write() as conn:
            _ensure(conn)
            _ = conn.execute(
                """
                UPDATE ingest_jobs
                SET state = ?, lease_holder = NULL, lease_expires_at = NULL,
                    reason = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (state, reason, datetime.now(UTC).isoformat(), job_id),
            )

    def status(self, *, workspace: str | None = None, recent_limit: int = 20) -> dict[str, object]:
        counts: dict[str, int] = {
            "pending_api": 0,
            "pending_mcp": 0,
            "leased": 0,
            "done": 0,
            "over_cap": 0,
            "failed": 0,
        }
        with self.file.read() as conn:
            if conn is None or not _table_exists(conn, "ingest_jobs"):
                return {"counts": counts, "recent": []}
            if workspace is None:
                count_rows = conn.execute(
                    "SELECT state, COUNT(*) FROM ingest_jobs GROUP BY state"
                ).fetchall()
                recent_rows = conn.execute(_SELECT_RECENT_ALL, (recent_limit,)).fetchall()
            else:
                count_rows = conn.execute(
                    "SELECT state, COUNT(*) FROM ingest_jobs WHERE workspace = ? GROUP BY state",
                    (workspace,),
                ).fetchall()
                recent_rows = conn.execute(
                    _SELECT_RECENT_BY_WS, (workspace, recent_limit)
                ).fetchall()
        for state_name, count in (_COUNT_ROW.validate_python(row) for row in count_rows):
            counts[state_name] = count
        return {
            "counts": counts,
            "recent": [_job_from_row(row).model_dump(mode="json") for row in recent_rows],
        }


def _claim_refusal(
    job: IngestJob, *, now_s: int, expected_route: Route | None
) -> IngestFailure | None:
    if expected_route is not None and job.route != expected_route:
        return IngestFailure(
            "wrong_route", f"Job {job.job_id!r} is on route {job.route!r}, not {expected_route!r}."
        )
    if job.state == "done":
        return IngestFailure("already_done", f"Job {job.job_id!r} is already done.")
    if job.state == "failed" or (job.state == "over_cap" and job.route != "a"):
        return IngestFailure(
            "not_claimable", f"Job {job.job_id!r} is in state {job.state!r} and cannot be claimed."
        )
    if job.state == "leased" and job.lease_expires_at is not None and job.lease_expires_at > now_s:
        return IngestFailure("already_leased", f"Job {job.job_id!r} already has an active lease.")
    return None


def _complete_refusal(
    job: IngestJob, *, holder: str, record_version: int, now_s: int
) -> IngestFailure | None:
    if job.state != "leased":
        return IngestFailure(
            "not_leased", f"Job {job.job_id!r} is in state {job.state!r}, not leased."
        )
    if job.lease_holder != holder:
        return IngestFailure("lease_mismatch", f"Job {job.job_id!r} is leased by another worker.")
    if job.lease_expires_at is None or job.lease_expires_at <= now_s:
        return IngestFailure("lease_expired", f"Lease for job {job.job_id!r} has expired.")
    if job.record_version != record_version:
        return IngestFailure(
            "stale_version",
            f"Job {job.job_id!r} expects record_version {job.record_version}, got {record_version}.",
        )
    return None


def _connector_from_row(row: object) -> Connector:
    cid, provider, workspace, _, sync_cursor, updated_at = _CONNECTOR_ROW.validate_python(row)
    return Connector(
        id=cid,
        provider=provider,
        workspace=workspace,
        sync_cursor=sync_cursor,
        updated_at=updated_at,
    )


def _job_from_row(row: object) -> IngestJob:
    (
        job_id,
        workspace,
        record_key,
        record_version,
        route,
        state,
        lease_holder,
        lease_expires_at,
        reason,
        updated_at,
    ) = _JOB_ROW.validate_python(row)
    return IngestJob(
        job_id=job_id,
        workspace=workspace,
        record_key=record_key,
        record_version=record_version,
        route=route,
        state=state,
        lease_holder=lease_holder,
        lease_expires_at=lease_expires_at,
        reason=reason,
        updated_at=updated_at,
    )
