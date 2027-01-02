"""Cloudflare D1 `MINERVA_DB` storage adapter for versioned records, receipts, and FTS5 sync.

Reuses Minerva's pure-Python collection validation, receipt digests, and workspace rules without
SQLAlchemy, `greenlet`, `fcntl`, threads, or `BEGIN IMMEDIATE`.

Every save and delete executes atomically inside a single `db.batch([...])` call using guarded
SQL (`WHERE version = ? AND deleted_at IS NULL AND NOT EXISTS (...) RETURNING id, version` paired
with `WHERE changes() = 1`), updating `_word_meta`, `_word_fts`, and `_word_notes` in the same
atomic batch so word searches never scan `records` or write at query time. Multi-value filters
pass JSON arrays via `json_each(?)` to stay well under Cloudflare D1's 100-bind-parameter cap.
"""

import json
from collections.abc import Sequence
from datetime import UTC, date, datetime

from pydantic import JsonValue, TypeAdapter
from returns.result import Failure, Result, Success

from minerva.collections import Collection, validate_delete, validate_put
from minerva.d1_protocol import D1Database, as_int, as_opt_str, as_str, d1_rows, d1_statement
from minerva.record_domain import (
    CANONICAL_JSON,
    LOCAL,
    InWorkspaces,
    ListPosition,
    RecordFailure,
    RecordInput,
    RecordRef,
    content_sha,
    effective_at,
    receipt_digest,
    workspace_problem,
)
from minerva.word_tokens import record_content, tokens
from minerva.workspaces import SHARED

_JSON_DICT = TypeAdapter(dict[str, JsonValue])

_SELECT_TAGS_BY_IDS = """
SELECT record_id, tag FROM record_tags
WHERE record_id IN (SELECT value FROM json_each(?))
ORDER BY record_id, tag
"""
_SELECT_REQUEST = """
SELECT caller, request_key, argument_digest, record_id, outcome
FROM requests WHERE caller = ? AND request_key = ?
"""
_SELECT_RECORD_BY_KEY = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records WHERE workspace = ? AND collection = ? AND "key" = ?
"""
_SELECT_RECORDS_ANY_WS = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records WHERE collection = ? AND "key" = ? ORDER BY workspace
"""
_SELECT_RECORD_BY_ID = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records WHERE id = ?
"""
_SELECT_RECORDS_BY_IDS = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records WHERE id IN (SELECT value FROM json_each(?))
"""
_SELECT_TAGS_FOR_KEY = """
SELECT tag FROM record_tags
WHERE record_id = (SELECT id FROM records WHERE workspace = ? AND collection = ? AND "key" = ?)
ORDER BY tag
"""
_SELECT_TAGS_FOR_ID = "SELECT tag FROM record_tags WHERE record_id = ? ORDER BY tag"
_SELECT_VERSION_SNAPSHOT = (
    "SELECT snapshot FROM record_versions WHERE record_id = ? AND version = ?"
)
_SELECT_VERSIONS_ALL = (
    "SELECT version FROM record_versions WHERE record_id = ? ORDER BY version DESC LIMIT ?"
)
_SELECT_VERSIONS_BEFORE = """
SELECT version FROM record_versions
WHERE record_id = ? AND version < ?
ORDER BY version DESC LIMIT ?
"""
_INSERT_RECORD_GUARDED = """
INSERT INTO records (
    workspace, collection, "key", title, text, data, url, author,
    occurred_at, own, content_sha, version, indexed_version, indexed_workspace,
    created_at, updated_at, deleted_at, saved_by
)
SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, NULL, ?, ?, NULL, ?
WHERE NOT EXISTS (SELECT 1 FROM requests WHERE caller = ? AND request_key = ?)
  AND NOT EXISTS (SELECT 1 FROM records WHERE workspace = ? AND collection = ? AND "key" = ?)
RETURNING id, version
"""
_INSERT_REQUEST_AFTER_CREATE = """
INSERT INTO requests (caller, request_key, argument_digest, record_id, outcome)
SELECT ?, ?, ?, r.id, json_object('id', r.id, 'version', 1)
FROM records r
WHERE r.workspace = ? AND r.collection = ? AND r."key" = ? AND changes() = 1
"""
_BUMP_WORD_META_GUARDED = """
UPDATE _word_meta SET last_doc = last_doc + 1 WHERE id = 1 AND changes() = 1
"""
_INSERT_WORD_FTS_GUARDED = """
INSERT INTO _word_fts (rowid, text)
SELECT m.last_doc, ? FROM _word_meta m WHERE m.id = 1 AND changes() = 1
"""
_INSERT_WORD_NOTE_AFTER_CREATE = """
INSERT INTO _word_notes (
    id, doc, version, workspace, collection, "key", author, own, day, length
)
SELECT req.record_id, m.last_doc, 1, ?, ?, ?, ?, ?, ?, ?
FROM requests req, _word_meta m
WHERE req.caller = ? AND req.request_key = ? AND m.id = 1 AND changes() = 1
"""
_UPSERT_WORD_NOTE_AFTER_UPDATE = """
INSERT INTO _word_notes (
    id, doc, version, workspace, collection, "key", author, own, day, length
)
SELECT ?, m.last_doc, ?, ?, ?, ?, ?, ?, ?, ?
FROM _word_meta m
WHERE m.id = 1 AND changes() = 1
ON CONFLICT (id) DO UPDATE SET
    doc = excluded.doc,
    version = excluded.version,
    workspace = excluded.workspace,
    collection = excluded.collection,
    "key" = excluded."key",
    author = excluded.author,
    own = excluded.own,
    day = excluded.day,
    length = excluded.length
"""
_DELETE_WORD_NOTE_GUARDED = "DELETE FROM _word_notes WHERE id = ? AND changes() = 1"
_INSERT_TAGS_AFTER_CREATE = """
INSERT INTO record_tags (record_id, tag)
SELECT req.record_id, j.value FROM requests req, json_each(?) j
WHERE req.caller = ? AND req.request_key = ? AND changes() = 1
"""
_UPDATE_RECORD_GUARDED = """
UPDATE records
SET title = ?, text = ?, data = ?, url = ?, author = ?, occurred_at = ?,
    own = ?, content_sha = ?, version = version + 1, updated_at = ?,
    deleted_at = NULL, saved_by = ?
WHERE id = ? AND version = ? AND deleted_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM requests WHERE caller = ? AND request_key = ?)
RETURNING id, version
"""
_INSERT_VERSION_GUARDED = """
INSERT INTO record_versions (record_id, version, snapshot)
SELECT ?, ?, ? WHERE changes() = 1
"""
_INSERT_REQUEST_GUARDED = """
INSERT INTO requests (caller, request_key, argument_digest, record_id, outcome)
SELECT ?, ?, ?, ?, ? WHERE changes() = 1
"""
_ADD_TAGS_GUARDED = """
INSERT INTO record_tags (record_id, tag)
SELECT ?, j.value FROM json_each(?) j WHERE changes() = 1
"""
_REMOVE_TAGS_GUARDED = """
DELETE FROM record_tags
WHERE record_id = ? AND tag IN (SELECT value FROM json_each(?)) AND changes() >= 1
"""
_DELETE_RECORD_GUARDED = """
UPDATE records
SET version = version + 1, deleted_at = ?, saved_by = ?, updated_at = ?
WHERE id = ? AND version = ? AND deleted_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM requests WHERE caller = ? AND request_key = ?)
RETURNING id, version
"""
_LIST_ASC = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records
WHERE collection = ? AND deleted_at IS NULL
  AND (? IS NULL OR workspace = ?)
  AND (? IS NULL OR (
      SELECT count(DISTINCT rt.tag) FROM record_tags rt
      WHERE rt.record_id = records.id AND rt.tag IN (SELECT value FROM json_each(?))
  ) = ?)
  AND (? IS NULL OR ? <= date(coalesce(json_extract(data, '$.effective_on'), occurred_at, created_at)))
  AND (? IS NULL OR ? > date(coalesce(json_extract(data, '$.effective_on'), occurred_at, created_at)))
  AND (? IS NULL OR "key" > ? OR (? IS NOT NULL AND "key" = ? AND workspace > ?))
ORDER BY "key" ASC, workspace ASC LIMIT ?
"""
_LIST_DESC = """
SELECT id, workspace, collection, "key", title, text, data, url, author, occurred_at,
       own, content_sha, version, indexed_version, indexed_workspace,
       created_at, updated_at, deleted_at, saved_by
FROM records
WHERE collection = ? AND deleted_at IS NULL
  AND (? IS NULL OR workspace = ?)
  AND (? IS NULL OR (
      SELECT count(DISTINCT rt.tag) FROM record_tags rt
      WHERE rt.record_id = records.id AND rt.tag IN (SELECT value FROM json_each(?))
  ) = ?)
  AND (? IS NULL OR ? <= date(coalesce(json_extract(data, '$.effective_on'), occurred_at, created_at)))
  AND (? IS NULL OR ? > date(coalesce(json_extract(data, '$.effective_on'), occurred_at, created_at)))
  AND (? IS NULL OR "key" < ? OR (? IS NOT NULL AND "key" = ? AND workspace > ?))
ORDER BY "key" DESC, workspace ASC LIMIT ?
"""
_HAS_SAVED = "SELECT caller FROM requests WHERE caller = ? LIMIT 1"


def _snapshot_from_row(row: dict[str, object], tags: list[str]) -> dict[str, JsonValue]:
    tag_values: list[JsonValue] = list(tags)
    return {
        "id": as_int(row["id"]),
        "workspace": as_str(row["workspace"]),
        "collection": as_str(row["collection"]),
        "key": as_str(row["key"]),
        "title": as_str(row["title"]),
        "text": as_str(row["text"]),
        "data": _JSON_DICT.validate_json(as_str(row["data"])),
        "tags": tag_values,
        "url": as_opt_str(row["url"]),
        "author": as_opt_str(row["author"]),
        "occurred_at": as_opt_str(row["occurred_at"]),
        "own": bool(as_int(row["own"])),
        "content_sha": as_str(row["content_sha"]),
        "version": as_int(row["version"]),
        "indexed_version": as_int(row["indexed_version"]),
        "created_at": as_str(row["created_at"]),
        "updated_at": as_str(row["updated_at"]),
        "deleted_at": as_opt_str(row["deleted_at"]),
        "saved_by": as_opt_str(row["saved_by"]),
    }


def _saved_version(snapshot_json: str, *, workspace: str) -> dict[str, JsonValue]:
    kept = _JSON_DICT.validate_json(snapshot_json)
    return {"saved_by": None} | kept | {"workspace": workspace}


def _word_fields(
    value: RecordInput, *, data_json: str, occurred: str | None, created_at: str
) -> tuple[str, str, str, int]:
    content = record_content(value.title, value.text)
    length = len(tokens([content])[0])
    author = (value.author or "").casefold().removeprefix("@")
    day = effective_at(data_json, occurred_at=occurred, created_at=created_at).date().isoformat()
    return content, author, day, length


async def _tags_by_record_ids(db: D1Database, ids: Sequence[int]) -> dict[int, list[str]]:
    if not ids:
        return {}
    unique_ids = sorted(set(ids))
    results = await db.batch([d1_statement(db, _SELECT_TAGS_BY_IDS, json.dumps(unique_ids))])
    grouped: dict[int, list[str]] = {record_id: [] for record_id in unique_ids}
    for row in d1_rows(results[0]):
        grouped[as_int(row["record_id"])].append(as_str(row["tag"]))
    return grouped


async def _read_request_and_record(
    db: D1Database,
    *,
    caller: str,
    request_key: str,
    workspace: str,
    collection: str,
    key: str,
) -> tuple[dict[str, object] | None, dict[str, object] | None, list[str]]:
    results = await db.batch(
        [
            d1_statement(db, _SELECT_REQUEST, caller, request_key),
            d1_statement(db, _SELECT_RECORD_BY_KEY, workspace, collection, key),
            d1_statement(db, _SELECT_TAGS_FOR_KEY, workspace, collection, key),
        ]
    )
    req_rows = d1_rows(results[0])
    rec_rows = d1_rows(results[1])
    tags = [as_str(row["tag"]) for row in d1_rows(results[2])]
    return (req_rows[0] if req_rows else None, rec_rows[0] if rec_rows else None, tags)


async def resolve(db: D1Database, ref: RecordRef) -> dict[str, JsonValue]:
    """Resolve a `RecordRef` to the snapshot of that version."""
    results = await db.batch(
        [
            d1_statement(db, _SELECT_RECORD_BY_ID, ref.id),
            d1_statement(db, _SELECT_VERSION_SNAPSHOT, ref.id, ref.version),
            d1_statement(db, _SELECT_TAGS_FOR_ID, ref.id),
        ]
    )
    rec_rows = d1_rows(results[0])
    ver_rows = d1_rows(results[1])
    tags = [as_str(row["tag"]) for row in d1_rows(results[2])]
    row = rec_rows[0] if rec_rows else None
    if row is not None and as_int(row["version"]) == ref.version:
        found = _snapshot_from_row(row, tags)
    else:
        if not ver_rows or row is None:
            raise RuntimeError(f"Record {ref.id} has no version {ref.version}.")
        found = _saved_version(as_str(ver_rows[0]["snapshot"]), workspace=as_str(row["workspace"]))
    if ref.tags is None:
        return found
    tag_copy: list[JsonValue] = list(ref.tags)
    return {**found, "tags": tag_copy}


async def _replay_put(
    db: D1Database, request: dict[str, object], *, digest: str
) -> Result[dict[str, JsonValue], RecordFailure]:
    if as_str(request["argument_digest"]) != digest:
        return Failure(
            RecordFailure(code="request_conflict", message="Request key has different arguments.")
        )
    record_id = as_int(request["record_id"])
    results = await db.batch(
        [
            d1_statement(db, _SELECT_RECORD_BY_ID, record_id),
            d1_statement(db, _SELECT_TAGS_FOR_ID, record_id),
        ]
    )
    rec_rows = d1_rows(results[0])
    if not rec_rows:
        raise RuntimeError("request points to a missing record")
    record = rec_rows[0]
    if record["deleted_at"] is not None:
        tags = [as_str(row["tag"]) for row in d1_rows(results[1])]
        return Success(_snapshot_from_row(record, tags))
    return Success(await resolve(db, RecordRef.model_validate_json(as_str(request["outcome"]))))


async def put_record(
    db: D1Database,
    value: RecordInput,
    *,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    caller: str = LOCAL,
    workspace: str | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Validate against `collections` and atomically save a record in `MINERVA_DB`."""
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
    return await put(
        db,
        shaped,
        request_key=request_key,
        expected_version=expected_version,
        request_value=value,
        caller=caller,
        workspace=place,
    )


async def put(
    db: D1Database,
    value: RecordInput,
    *,
    request_key: str,
    expected_version: int | None = None,
    request_value: RecordInput | None = None,
    caller: str = LOCAL,
    workspace: str = SHARED,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Atomically save a validated record in `MINERVA_DB` with `expected_version`,
    `(caller, request_key)` idempotency, and `_word_*` FTS5 update in one `db.batch([...])`."""
    refused = workspace_problem(workspace)
    if refused is not None:
        return Failure(refused)
    args = {
        "operation": "put",
        "record": (request_value or value).model_dump(mode="json"),
        "expected_version": expected_version,
    }
    digest = receipt_digest(args, workspace=workspace)

    for _attempt in range(2):
        outcome = await _try_put_once(
            db,
            value,
            request_key=request_key,
            expected_version=expected_version,
            caller=caller,
            workspace=workspace,
            digest=digest,
        )
        if outcome is not None:
            return outcome
    return Failure(
        RecordFailure(code="version_conflict", message="The record version has changed.")
    )


async def _try_put_once(
    db: D1Database,
    value: RecordInput,
    *,
    request_key: str,
    expected_version: int | None,
    caller: str,
    workspace: str,
    digest: str,
) -> Result[dict[str, JsonValue], RecordFailure] | None:
    request, row, old_tags = await _read_request_and_record(
        db,
        caller=caller,
        request_key=request_key,
        workspace=workspace,
        collection=value.collection,
        key=value.key,
    )
    if request is not None:
        return await _replay_put(db, request, digest=digest)
    current = as_int(row["version"]) if row is not None else 0
    if expected_version is not None and current != expected_version:
        return Failure(
            RecordFailure(code="version_conflict", message="The record version has changed.")
        )
    if row is not None and row["deleted_at"] is not None:
        return Failure(RecordFailure(code="deleted", message="The record is deleted."))

    now = datetime.now(UTC).isoformat()
    written = (
        await _batch_insert_record(
            db,
            value,
            workspace=workspace,
            caller=caller,
            request_key=request_key,
            digest=digest,
            now=now,
        )
        if row is None
        else await _batch_update_record(
            db,
            row,
            old_tags=old_tags,
            value=value,
            caller=caller,
            request_key=request_key,
            digest=digest,
            now=now,
        )
    )
    if written is not None:
        return Success(written)
    if expected_version is None:
        return None
    return await _classify_put_race(
        db,
        value,
        caller=caller,
        request_key=request_key,
        workspace=workspace,
        digest=digest,
    )


async def _classify_put_race(
    db: D1Database,
    value: RecordInput,
    *,
    caller: str,
    request_key: str,
    workspace: str,
    digest: str,
) -> Result[dict[str, JsonValue], RecordFailure]:
    request, row, _ = await _read_request_and_record(
        db,
        caller=caller,
        request_key=request_key,
        workspace=workspace,
        collection=value.collection,
        key=value.key,
    )
    if request is not None:
        return await _replay_put(db, request, digest=digest)
    if row is not None and row["deleted_at"] is not None:
        return Failure(RecordFailure(code="deleted", message="The record is deleted."))
    return Failure(
        RecordFailure(code="version_conflict", message="The record version has changed.")
    )


async def _batch_insert_record(
    db: D1Database,
    value: RecordInput,
    *,
    workspace: str,
    caller: str,
    request_key: str,
    digest: str,
    now: str,
) -> dict[str, JsonValue] | None:
    data_json = CANONICAL_JSON.encode(value.data)
    occurred = value.occurred_at.isoformat() if value.occurred_at is not None else None
    sha = content_sha(value)
    new_tags = sorted(set(value.tags))
    content, author, day, length = _word_fields(
        value, data_json=data_json, occurred=occurred, created_at=now
    )

    stmts = [
        d1_statement(
            db,
            _INSERT_RECORD_GUARDED,
            workspace,
            value.collection,
            value.key,
            value.title,
            value.text,
            data_json,
            value.url,
            value.author,
            occurred,
            int(value.own),
            sha,
            now,
            now,
            caller,
            caller,
            request_key,
            workspace,
            value.collection,
            value.key,
        ),
        d1_statement(
            db,
            _INSERT_REQUEST_AFTER_CREATE,
            caller,
            request_key,
            digest,
            workspace,
            value.collection,
            value.key,
        ),
        d1_statement(db, _BUMP_WORD_META_GUARDED),
        d1_statement(db, _INSERT_WORD_FTS_GUARDED, content),
        d1_statement(
            db,
            _INSERT_WORD_NOTE_AFTER_CREATE,
            workspace,
            value.collection,
            value.key,
            author,
            int(value.own),
            day,
            length,
            caller,
            request_key,
        ),
    ]
    if new_tags:
        stmts.append(
            d1_statement(db, _INSERT_TAGS_AFTER_CREATE, json.dumps(new_tags), caller, request_key)
        )

    results = await db.batch(stmts)
    returning = d1_rows(results[0])
    if not returning:
        return None
    record_id = as_int(returning[0]["id"])
    row_dict: dict[str, object] = {
        "id": record_id,
        "workspace": workspace,
        "collection": value.collection,
        "key": value.key,
        "title": value.title,
        "text": value.text,
        "data": data_json,
        "url": value.url,
        "author": value.author,
        "occurred_at": occurred,
        "own": int(value.own),
        "content_sha": sha,
        "version": 1,
        "indexed_version": 0,
        "created_at": now,
        "updated_at": now,
        "deleted_at": None,
        "saved_by": caller,
    }
    return _snapshot_from_row(row_dict, new_tags)


async def _batch_update_record(
    db: D1Database,
    row: dict[str, object],
    *,
    old_tags: list[str],
    value: RecordInput,
    caller: str,
    request_key: str,
    digest: str,
    now: str,
) -> dict[str, JsonValue] | None:
    record_id = as_int(row["id"])
    current_version = as_int(row["version"])
    new_version = current_version + 1
    previous_json = CANONICAL_JSON.encode(_snapshot_from_row(row, old_tags))
    data_json = CANONICAL_JSON.encode(value.data)
    occurred = value.occurred_at.isoformat() if value.occurred_at is not None else None
    sha = content_sha(value)
    outcome_json = RecordRef(id=record_id, version=new_version).model_dump_json()
    content, author, day, length = _word_fields(
        value, data_json=data_json, occurred=occurred, created_at=as_str(row["created_at"])
    )

    new_tags = sorted(set(value.tags))
    tags_to_add = sorted(set(new_tags) - set(old_tags))
    tags_to_remove = sorted(set(old_tags) - set(new_tags))

    stmts = [
        d1_statement(
            db,
            _UPDATE_RECORD_GUARDED,
            value.title,
            value.text,
            data_json,
            value.url,
            value.author,
            occurred,
            int(value.own),
            sha,
            now,
            caller,
            record_id,
            current_version,
            caller,
            request_key,
        ),
        d1_statement(db, _INSERT_VERSION_GUARDED, record_id, current_version, previous_json),
        d1_statement(
            db, _INSERT_REQUEST_GUARDED, caller, request_key, digest, record_id, outcome_json
        ),
        d1_statement(db, _BUMP_WORD_META_GUARDED),
        d1_statement(db, _INSERT_WORD_FTS_GUARDED, content),
        d1_statement(
            db,
            _UPSERT_WORD_NOTE_AFTER_UPDATE,
            record_id,
            new_version,
            as_str(row["workspace"]),
            value.collection,
            value.key,
            author,
            int(value.own),
            day,
            length,
        ),
    ]
    if tags_to_add:
        stmts.append(d1_statement(db, _ADD_TAGS_GUARDED, record_id, json.dumps(tags_to_add)))
    if tags_to_remove:
        stmts.append(d1_statement(db, _REMOVE_TAGS_GUARDED, record_id, json.dumps(tags_to_remove)))

    results = await db.batch(stmts)
    if not d1_rows(results[0]):
        return None
    updated_row: dict[str, object] = {
        **row,
        "title": value.title,
        "text": value.text,
        "data": data_json,
        "url": value.url,
        "author": value.author,
        "occurred_at": occurred,
        "own": int(value.own),
        "content_sha": sha,
        "version": new_version,
        "updated_at": now,
        "deleted_at": None,
        "saved_by": caller,
    }
    return _snapshot_from_row(updated_row, new_tags)


async def _find_record(
    db: D1Database, collection: str, *, key: str, workspace: str | None
) -> dict[str, object] | InWorkspaces | None:
    if workspace is not None:
        results = await db.batch(
            [d1_statement(db, _SELECT_RECORD_BY_KEY, workspace, collection, key)]
        )
        rows = d1_rows(results[0])
        return rows[0] if rows else None
    results = await db.batch([d1_statement(db, _SELECT_RECORDS_ANY_WS, collection, key)])
    rows = d1_rows(results[0])
    if len(rows) > 1:
        return InWorkspaces(tuple(as_str(item["workspace"]) for item in rows))
    return rows[0] if rows else None


async def get(
    db: D1Database,
    collection: str,
    *,
    key: str,
    version: int | None = None,
    workspace: str | None = None,
) -> dict[str, JsonValue] | InWorkspaces | None:
    """Read a record (or one of its saved versions) from `MINERVA_DB`."""
    row = await _find_record(db, collection, key=key, workspace=workspace)
    if not isinstance(row, dict):
        return row
    record_id = as_int(row["id"])
    current_version = as_int(row["version"])
    if version is not None and version != current_version:
        results = await db.batch([d1_statement(db, _SELECT_VERSION_SNAPSHOT, record_id, version)])
        ver_rows = d1_rows(results[0])
        if not ver_rows:
            return None
        return _saved_version(as_str(ver_rows[0]["snapshot"]), workspace=as_str(row["workspace"]))
    if version is None and row["deleted_at"] is not None:
        return None
    tags = (await _tags_by_record_ids(db, [record_id])).get(record_id, [])
    return _snapshot_from_row(row, tags)


async def get_records_by_ids(db: D1Database, ids: Sequence[int]) -> dict[int, dict[str, JsonValue]]:
    """Fetch snapshots for any number of record IDs using `json_each(?)` (2 bind params total)."""
    unique_ids = sorted(set(ids))
    if not unique_ids:
        return {}
    encoded = json.dumps(unique_ids)
    results = await db.batch(
        [
            d1_statement(db, _SELECT_RECORDS_BY_IDS, encoded),
            d1_statement(db, _SELECT_TAGS_BY_IDS, encoded),
        ]
    )
    tags_by_id: dict[int, list[str]] = {record_id: [] for record_id in unique_ids}
    for tag_row in d1_rows(results[1]):
        tags_by_id[as_int(tag_row["record_id"])].append(as_str(tag_row["tag"]))
    return {
        as_int(row["id"]): _snapshot_from_row(row, tags_by_id.get(as_int(row["id"]), []))
        for row in d1_rows(results[0])
    }


async def versions(
    db: D1Database,
    collection: str,
    *,
    key: str,
    before: int | None = None,
    limit: int = 50,
    workspace: str | None = None,
) -> tuple[list[int], int | None] | InWorkspaces:
    """List version numbers of a record newest first."""
    row = await _find_record(db, collection, key=key, workspace=workspace)
    if isinstance(row, InWorkspaces):
        return row
    if row is None:
        return [], None
    record_id = as_int(row["id"])
    current_version = as_int(row["version"])
    stmt = (
        d1_statement(db, _SELECT_VERSIONS_ALL, record_id, limit + 1)
        if before is None
        else d1_statement(db, _SELECT_VERSIONS_BEFORE, record_id, before, limit + 1)
    )
    results = await db.batch([stmt])
    numbers = [as_int(item["version"]) for item in d1_rows(results[0])]
    if before is None or current_version < before:
        numbers.insert(0, current_version)
    page = numbers[:limit]
    return page, page[-1] if len(numbers) > limit else None


async def list_records(
    db: D1Database,
    collection: str,
    *,
    after: str | None = None,
    tags: tuple[str, ...] = (),
    limit: int = 50,
    since: date | None = None,
    until: date | None = None,
    descending: bool = False,
    workspace: str | None = None,
) -> tuple[list[dict[str, JsonValue]], ListPosition | None]:
    """List live records in a collection by key and workspace, matching `store_records.list_records`."""
    unique_tags = sorted(set(tags))
    tags_json = json.dumps(unique_tags) if unique_tags else None
    since_iso = None if since is None else since.isoformat()
    until_iso = None if until is None else until.isoformat()
    key_val = None if after is None else str(after)
    inside = after.workspace if isinstance(after, ListPosition) else None
    sql = _LIST_DESC if descending else _LIST_ASC
    stmt = d1_statement(
        db,
        sql,
        collection,
        workspace,
        workspace,
        tags_json,
        tags_json,
        len(unique_tags),
        since_iso,
        since_iso,
        until_iso,
        until_iso,
        key_val,
        key_val,
        inside,
        key_val,
        inside,
        limit + 1,
    )
    results = await db.batch([stmt])
    rows = d1_rows(results[0])
    page_rows = rows[:limit]
    tags_by_id = await _tags_by_record_ids(db, [as_int(r["id"]) for r in page_rows])
    page = [_snapshot_from_row(r, tags_by_id.get(as_int(r["id"]), [])) for r in page_rows]
    if len(rows) <= limit:
        return page, None
    last, following = rows[limit - 1], rows[limit]
    last_key = as_str(last["key"])
    if as_str(following["key"]) != last_key:
        return page, ListPosition(last_key)
    return page, ListPosition(last_key, as_str(last["workspace"]))


async def delete_record(
    db: D1Database,
    collection: str,
    *,
    key: str,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    caller: str = LOCAL,
    workspace: str | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Validate against `collections` and atomically tombstone a record in `MINERVA_DB`."""
    checked = validate_delete(
        collection,
        collections=collections,
        request_key=request_key,
        expected_version=expected_version,
        workspace=workspace,
    )
    if isinstance(checked, Failure):
        return checked
    return await delete(
        db,
        collection,
        key=key,
        request_key=request_key,
        caller=caller,
        workspace=checked.unwrap(),
        expected_version=expected_version,
    )


async def delete(
    db: D1Database,
    collection: str,
    *,
    key: str,
    request_key: str,
    caller: str = LOCAL,
    workspace: str = SHARED,
    expected_version: int | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    """Atomically delete a record in `MINERVA_DB` with `expected_version`, `(caller, request_key)`
    idempotency, and `_word_notes` removal enforced in one `db.batch([...])` call."""
    refused = workspace_problem(workspace)
    if refused is not None:
        return Failure(refused)
    args: dict[str, object] = {"operation": "delete", "collection": collection, "key": key}
    if expected_version is not None:
        args["expected_version"] = expected_version
    digest = receipt_digest(args, workspace=workspace)

    request, row, old_tags = await _read_request_and_record(
        db,
        caller=caller,
        request_key=request_key,
        workspace=workspace,
        collection=collection,
        key=key,
    )
    if request is not None:
        return await _replay_delete(db, request, digest=digest)
    if row is None or row["deleted_at"] is not None:
        return Failure(RecordFailure(code="missing", message="The record does not exist."))
    current_version = as_int(row["version"])
    if expected_version is not None and current_version != expected_version:
        return Failure(
            RecordFailure(code="version_conflict", message="The record version has changed.")
        )

    record_id = as_int(row["id"])
    new_version = current_version + 1
    now = datetime.now(UTC).isoformat()
    previous_json = CANONICAL_JSON.encode(_snapshot_from_row(row, old_tags))
    outcome_json = RecordRef(id=record_id, version=new_version).model_dump_json()

    results = await db.batch(
        [
            d1_statement(
                db,
                _DELETE_RECORD_GUARDED,
                now,
                caller,
                now,
                record_id,
                current_version,
                caller,
                request_key,
            ),
            d1_statement(db, _INSERT_VERSION_GUARDED, record_id, current_version, previous_json),
            d1_statement(
                db, _INSERT_REQUEST_GUARDED, caller, request_key, digest, record_id, outcome_json
            ),
            d1_statement(db, _DELETE_WORD_NOTE_GUARDED, record_id),
        ]
    )
    if d1_rows(results[0]):
        tombstone: dict[str, object] = {
            **row,
            "version": new_version,
            "deleted_at": now,
            "saved_by": caller,
            "updated_at": now,
        }
        return Success(_snapshot_from_row(tombstone, old_tags))

    request, row, _ = await _read_request_and_record(
        db,
        caller=caller,
        request_key=request_key,
        workspace=workspace,
        collection=collection,
        key=key,
    )
    if request is not None:
        return await _replay_delete(db, request, digest=digest)
    if row is None or row["deleted_at"] is not None:
        return Failure(RecordFailure(code="missing", message="The record does not exist."))
    return Failure(
        RecordFailure(code="version_conflict", message="The record version has changed.")
    )


async def _replay_delete(
    db: D1Database, request: dict[str, object], *, digest: str
) -> Result[dict[str, JsonValue], RecordFailure]:
    if as_str(request["argument_digest"]) != digest:
        return Failure(
            RecordFailure(code="request_conflict", message="Request key has different arguments.")
        )
    return Success(await resolve(db, RecordRef.model_validate_json(as_str(request["outcome"]))))


async def has_saved(db: D1Database, caller_name: str) -> bool:
    """Whether `caller_name` has any receipt in `MINERVA_DB`."""
    results = await db.batch([d1_statement(db, _HAS_SAVED, caller_name)])
    return bool(d1_rows(results[0]))
