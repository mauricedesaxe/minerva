CREATE TABLE _word_meta (
	id INTEGER PRIMARY KEY CHECK (id = 1),
	last_doc INTEGER NOT NULL
);

INSERT INTO _word_meta (id, last_doc) VALUES (1, 0);

CREATE TABLE _word_notes (
	id INTEGER PRIMARY KEY,
	doc INTEGER NOT NULL UNIQUE,
	version INTEGER NOT NULL,
	workspace TEXT NOT NULL,
	collection TEXT NOT NULL,
	"key" TEXT NOT NULL,
	author TEXT NOT NULL,
	own INTEGER NOT NULL,
	day TEXT NOT NULL,
	length INTEGER NOT NULL
);

CREATE INDEX _word_notes_filter ON _word_notes (collection, workspace, day);

CREATE VIRTUAL TABLE _word_fts USING fts5(
	text,
	content='',
	tokenize='porter unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE _word_places USING fts5vocab('_word_fts', 'instance');
