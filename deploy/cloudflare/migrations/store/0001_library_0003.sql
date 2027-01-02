CREATE TABLE "records" (
	id INTEGER NOT NULL, 
	workspace TEXT NOT NULL, 
	collection TEXT NOT NULL, 
	"key" TEXT NOT NULL, 
	title TEXT NOT NULL, 
	text TEXT NOT NULL, 
	data TEXT NOT NULL, 
	url TEXT, 
	author TEXT, 
	occurred_at TEXT, 
	own INTEGER NOT NULL, 
	content_sha TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	indexed_version INTEGER DEFAULT '0' NOT NULL, 
	indexed_workspace TEXT, 
	created_at TEXT NOT NULL, 
	updated_at TEXT NOT NULL, 
	deleted_at TEXT, 
	saved_by TEXT, 
	PRIMARY KEY (id), 
	UNIQUE (workspace, collection, "key")
);

CREATE TABLE record_tags (
	record_id INTEGER NOT NULL, 
	tag TEXT NOT NULL, 
	PRIMARY KEY (record_id, tag), 
	FOREIGN KEY(record_id) REFERENCES records (id)
);

CREATE TABLE record_versions (
	record_id INTEGER NOT NULL, 
	version INTEGER NOT NULL, 
	snapshot TEXT NOT NULL, 
	PRIMARY KEY (record_id, version), 
	FOREIGN KEY(record_id) REFERENCES records (id)
);

CREATE TABLE requests (
	caller TEXT NOT NULL, 
	request_key TEXT NOT NULL, 
	argument_digest TEXT NOT NULL, 
	record_id INTEGER NOT NULL, 
	outcome TEXT NOT NULL, 
	PRIMARY KEY (caller, request_key), 
	FOREIGN KEY(record_id) REFERENCES records (id)
);

CREATE TABLE index_chunks (
	record_id INTEGER NOT NULL, 
	chunk INTEGER NOT NULL, 
	content_hash TEXT NOT NULL, 
	token_count INTEGER NOT NULL, 
	vector_id TEXT NOT NULL, 
	PRIMARY KEY (record_id, chunk), 
	FOREIGN KEY(record_id) REFERENCES records (id)
);

CREATE TABLE search_vectors (
    doc_id TEXT PRIMARY KEY,
    embedding_model TEXT NOT NULL,
    embedding TEXT NOT NULL,
    embedded_sha256 TEXT NOT NULL,
    indexed_sha256 TEXT
);

CREATE TABLE search_chunks (
	doc_id TEXT NOT NULL, 
	chunk INTEGER NOT NULL, 
	section TEXT NOT NULL, 
	embedding TEXT NOT NULL, 
	PRIMARY KEY (doc_id, chunk)
);

CREATE TABLE token_counts (
	content_sha256 TEXT NOT NULL, 
	model TEXT NOT NULL, 
	tokens INTEGER NOT NULL, 
	PRIMARY KEY (content_sha256, model)
);

CREATE TABLE index_resets (
	workspace TEXT
);

CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

INSERT INTO alembic_version (version_num) VALUES ('library_0003');
