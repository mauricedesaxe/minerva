"""The tables the library reads and writes, as SQLite stores their definitions.

A host with its own tables runs each statement of `LIBRARY_TABLES` in its first revision, each of
`CALLERS` in the revision with which it takes version 0.4.0, and each of `WORKSPACES` and then of
`set_aside_dependents` in the one with which it takes workspaces. The text never
changes, spacing included: every store's schema is compared with it character by character, so an
edit would make each existing store look damaged. A later change belongs in a new
revision.
"""

from sqlalchemy import Connection

from lazar_library.store_errors import StoreUnavailable

LIBRARY_TABLES = (
    "CREATE TABLE records (\n"
    + "\tid INTEGER NOT NULL, \n"
    + "\tcollection TEXT NOT NULL, \n"
    + '\t"key" TEXT NOT NULL, \n'
    + "\ttitle TEXT NOT NULL, \n"
    + "\ttext TEXT NOT NULL, \n"
    + "\tdata TEXT NOT NULL, \n"
    + "\turl TEXT, \n"
    + "\tauthor TEXT, \n"
    + "\toccurred_at TEXT, \n"
    + "\town INTEGER NOT NULL, \n"
    + "\tcontent_sha TEXT NOT NULL, \n"
    + "\tversion INTEGER NOT NULL, \n"
    + "\tindexed_version INTEGER DEFAULT '0' NOT NULL, \n"
    + "\tcreated_at TEXT NOT NULL, \n"
    + "\tupdated_at TEXT NOT NULL, \n"
    + "\tdeleted_at TEXT, \n"
    + "\tPRIMARY KEY (id), \n"
    + '\tUNIQUE (collection, "key")\n'
    + ")",
    "CREATE TABLE record_tags (\n"
    + "\trecord_id INTEGER NOT NULL, \n"
    + "\ttag TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (record_id, tag), \n"
    + "\tFOREIGN KEY(record_id) REFERENCES records (id)\n"
    + ")",
    "CREATE TABLE record_versions (\n"
    + "\trecord_id INTEGER NOT NULL, \n"
    + "\tversion INTEGER NOT NULL, \n"
    + "\tsnapshot TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (record_id, version), \n"
    + "\tFOREIGN KEY(record_id) REFERENCES records (id)\n"
    + ")",
    "CREATE TABLE requests (\n"
    + "\trequest_key TEXT NOT NULL, \n"
    + "\targument_digest TEXT NOT NULL, \n"
    + "\trecord_id INTEGER NOT NULL, \n"
    + "\toutcome TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (request_key), \n"
    + "\tFOREIGN KEY(record_id) REFERENCES records (id)\n"
    + ")",
    "CREATE TABLE index_chunks (\n"
    + "\trecord_id INTEGER NOT NULL, \n"
    + "\tchunk INTEGER NOT NULL, \n"
    + "\tcontent_hash TEXT NOT NULL, \n"
    + "\ttoken_count INTEGER NOT NULL, \n"
    + "\tvector_id TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (record_id, chunk), \n"
    + "\tFOREIGN KEY(record_id) REFERENCES records (id)\n"
    + ")",
    "CREATE TABLE search_vectors (\n"
    + "    doc_id TEXT PRIMARY KEY,\n"
    + "    embedding_model TEXT NOT NULL,\n"
    + "    embedding TEXT NOT NULL,\n"
    + "    embedded_sha256 TEXT NOT NULL,\n"
    + "    indexed_sha256 TEXT\n"
    + ")",
    "CREATE TABLE search_chunks (\n"
    + "\tdoc_id TEXT NOT NULL, \n"
    + "\tchunk INTEGER NOT NULL, \n"
    + "\tsection TEXT NOT NULL, \n"
    + "\tembedding TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (doc_id, chunk)\n"
    + ")",
    "CREATE TABLE token_counts (\n"
    + "\tcontent_sha256 TEXT NOT NULL, \n"
    + "\tmodel TEXT NOT NULL, \n"
    + "\ttokens INTEGER NOT NULL, \n"
    + "\tPRIMARY KEY (content_sha256, model)\n"
    + ")",
)

CALLERS = (
    "ALTER TABLE records ADD COLUMN saved_by TEXT",
    "ALTER TABLE requests RENAME TO requests_without_callers",
    "CREATE TABLE requests (\n"
    + "\tcaller TEXT NOT NULL, \n"
    + "\trequest_key TEXT NOT NULL, \n"
    + "\targument_digest TEXT NOT NULL, \n"
    + "\trecord_id INTEGER NOT NULL, \n"
    + "\toutcome TEXT NOT NULL, \n"
    + "\tPRIMARY KEY (caller, request_key), \n"
    + "\tFOREIGN KEY(record_id) REFERENCES records (id)\n"
    + ")",
    "INSERT INTO requests (caller, request_key, argument_digest, record_id, outcome) "
    + "SELECT 'local', request_key, argument_digest, record_id, outcome "
    + "FROM requests_without_callers",
    "DROP TABLE requests_without_callers",
)
"""Who made each save, and request keys kept apart per caller. The keys that were there belong to
this computer's own commands, so their retries still match."""

WORKSPACES = (
    "CREATE TABLE records_new (\n"
    + "\tid INTEGER NOT NULL, \n"
    + "\tworkspace TEXT NOT NULL, \n"
    + "\tcollection TEXT NOT NULL, \n"
    + '\t"key" TEXT NOT NULL, \n'
    + "\ttitle TEXT NOT NULL, \n"
    + "\ttext TEXT NOT NULL, \n"
    + "\tdata TEXT NOT NULL, \n"
    + "\turl TEXT, \n"
    + "\tauthor TEXT, \n"
    + "\toccurred_at TEXT, \n"
    + "\town INTEGER NOT NULL, \n"
    + "\tcontent_sha TEXT NOT NULL, \n"
    + "\tversion INTEGER NOT NULL, \n"
    + "\tindexed_version INTEGER DEFAULT '0' NOT NULL, \n"
    + "\tindexed_workspace TEXT, \n"
    + "\tcreated_at TEXT NOT NULL, \n"
    + "\tupdated_at TEXT NOT NULL, \n"
    + "\tdeleted_at TEXT, \n"
    + "\tsaved_by TEXT, \n"
    + "\tPRIMARY KEY (id), \n"
    + '\tUNIQUE (workspace, collection, "key")\n'
    + ")",
    'INSERT INTO records_new (id, workspace, collection, "key", title, text, data, url, author, '
    + "occurred_at, own, content_sha, version, indexed_version, indexed_workspace, created_at, "
    + "updated_at, deleted_at, saved_by) "
    + "SELECT id, 'shared', collection, \"key\", title, text, data, url, author, occurred_at, own, "
    + "content_sha, version, 0, NULL, created_at, updated_at, deleted_at, saved_by "
    + "FROM records",
    "DROP TABLE records",
    "ALTER TABLE records_new RENAME TO records",
    "CREATE TABLE index_resets (\n" + "\tworkspace TEXT\n" + ")",
)
"""A workspace on every note, and keys unique inside a workspace. SQLite cannot change a unique key
in place, so the table is built again under a new name and takes the old one's name last. Renaming
the old table first would point the foreign keys of `record_tags`, `record_versions`, `requests` and
`index_chunks` at it. Ids stay as they were, so those rows, receipts and index rows still match.

The store upgrades through it on a copy, committing the revisions before it, and turns foreign
keys off for this revision alone, as SQLite's own way of changing a table asks, then checks them
all before it commits (`store_upgrade`). A host's views, triggers and indexes of `records` are set
aside first and made again after it (`set_aside_dependents`).

`indexed_workspace` names the workspace whose TurboPuffer namespace may hold the record's rows. No
workspace namespace holds any yet: rows indexed before sat in the library's one namespace. So every
record waits for the index again, which sends it to its workspace's namespace with the vector the
store keeps, and Gemini is not asked again.

`index_resets` names each workspace whose TurboPuffer namespace a rebuild asked to empty and no run
has emptied yet, or holds a row with no workspace for a rebuild of every one. It is kept apart from
the notes, because the rows a reset has to remove can belong to notes the store no longer has."""


def refuse_dangling_rows(connection: Connection) -> None:
    """Refuse, before it commits, the revision that rebuilds `records` if it would leave any row
    pointing at no row of its parent, in the library's tables or a host's."""
    broken = connection.exec_driver_sql("PRAGMA foreign_key_check").first()
    if broken is not None:
        raise StoreUnavailable(
            f"the upgrade would leave a row of {broken[0]} that points at no row of "
            + f"{broken[2]}, so nothing was changed. Restore the store from a backup, or open it "
            + "with the program that wrote it"
        )


def set_aside_dependents(connection: Connection) -> tuple[str, ...]:
    """Drop what a host attached to `records` or that may read it, and return the statements that
    make it again, to run after `WORKSPACES`: every view and trigger, which SQLite checks when a
    table is renamed and which would name a missing table midway, and each index of `records`,
    which goes with the old table. They come back in the order they were made."""
    kept = connection.exec_driver_sql(
        """SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL
        AND (type IN ('view', 'trigger') OR (type = 'index' AND tbl_name = 'records'))
        ORDER BY rowid"""
    ).all()
    for kind, name, _sql in kept:
        if kind != "index":
            quoted = str(name).replace('"', '""')
            _ = connection.exec_driver_sql(f'DROP {kind.upper()} "{quoted}"')
    return tuple(str(sql) for _kind, _name, sql in kept)
