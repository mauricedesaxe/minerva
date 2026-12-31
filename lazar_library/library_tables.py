"""The eight tables the library reads and writes, as SQLite stores their definitions.

A host with its own tables runs each statement of `LIBRARY_TABLES` in its first revision, and each
of `CALLERS` in the revision with which it takes version 0.4.0. The text never
changes, spacing included: every store's schema is compared with it character by character, so an
edit would make each existing store look damaged. A later change belongs in a new
revision.
"""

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
