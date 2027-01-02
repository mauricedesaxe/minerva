CREATE TABLE callers (
	name TEXT PRIMARY KEY,
	kind TEXT NOT NULL,
	token_sha256 TEXT UNIQUE,
	added_at TEXT NOT NULL,
	removed_at TEXT
);

CREATE TABLE spending (
	day TEXT PRIMARY KEY,
	nano_usd INTEGER NOT NULL
);
