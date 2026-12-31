# Lazar Library

Lazar Library is a very lightweight, very searchable data store for any content or information you want to keep. It is a command-line tool and Python package: add your notes, get them back and search through them.

You can search by word for free, with no account. With a Gemini and a TurboPuffer account, you can also search by meaning. People use it from a shell. Scripts and AI agents can too, because records go in as JSON and answers come out as JSON.

<img src="docs/figures/overview.svg" width="760" alt="You, a script or an AI agent save notes into library.sqlite3 on your computer. A search by word reads them there. Search by meaning is optional: index sends what changed to Gemini, which turns text into numbers, and TurboPuffer finds the closest. A note comes back whole.">

- **One file.** Your records live in SQLite, on your computer. Each edit keeps the version before it.
- **Anything worth keeping.** Ideas, research, feedback, logs, or [kinds of your own](#add-your-own-kinds-and-collections).
- **Safe to retry.** Sending the same save twice changes nothing, and an edit can refuse to overwrite a version you have not seen.
- **Honest answers.** A search says which results the index has not caught up with, and names what it could not match.
- **Yours to extend.** Add your own note kinds, collections and tables.

## What you need

- Python 3.12 and [uv](https://docs.astral.sh/uv/), on Linux or macOS.

That is enough to save, read, list and search by word. To search by meaning, you also need:

- A [Gemini API key](https://ai.google.dev/gemini-api/docs/api-key). Embedding costs $0.15 per million tokens. On the free tier, Google may use what you send to improve its products.
- A [TurboPuffer account](https://turbopuffer.com/pricing). Its smallest plan has a monthly minimum of $16.

Prices are as of December 2026. `index` and a search by meaning send text to both services. `search --mode local` sends nothing anywhere.

## Start

```sh
uv tool install git+https://github.com/mauricedesaxe/lazar-library@v0.2.0
mkdir -p ~/library
export LAZAR_LIBRARY_DATA_DIR=~/library
```

Save a note and find it by word, with no account:

```sh
lazar-library put --request-key mint-tea-1 <<'JSON'
{
  "collection": "note",
  "key": "idea:mint-tea",
  "title": "Mint tea",
  "text": "Offer mint tea after dinner.",
  "data": {"kind": "idea", "project": "teahouse", "status": "draft"}
}
JSON
lazar-library search "mint teas" --mode local
```

With both accounts, index it and find it by meaning:

```sh
export LAZAR_LIBRARY_NAMESPACE=my-library
export GEMINI_API_KEY=...
export TURBOPUFFER_API_KEY=...
export TURBOPUFFER_REGION=gcp-us-central1

lazar-library index
lazar-library search "herbal drinks in the evening"
```

Give each store a namespace of its own. Rows are numbered from 1 in every store, so two stores in one namespace overwrite each other.

## How it works

### Saving a note

Each save carries a request key that you choose. If you never saw the reply, send the same save again: the library recognizes the key and changes nothing. An edit can also name the version it replaces, so a second person or agent cannot overwrite a change they have not read.

<img src="docs/figures/versions.svg" width="760" alt="Four saves of one note. The first makes version 1. The same request key again changes nothing. An edit that expects version 1 makes version 2 and keeps version 1. A later edit that still expects version 1 is refused with version_conflict, and version 2 stays.">

Read an earlier version with `lazar-library get note idea:mint-tea --version 1`.

### Searching by word or by meaning

A search by word finds a note that shares words with your question. A search by meaning also finds one that shares none. You pick with `--mode`: `local` and `keyword` match words, and `semantic` also matches meaning. [Three ways to search](#three-ways-to-search) compares them.

<img src="docs/figures/word-or-meaning.svg" width="760" alt="One note says: Offer mint tea after dinner. The question mint teas shares its words, so the local, keyword and semantic modes all find it. The question herbal drinks in the evening shares no word with it, so only the semantic mode finds it.">

### Indexing for search by meaning

An embedding is a list of numbers that stands for what a text means. Gemini makes one for each text, and TurboPuffer finds the ones closest to your question. Gemini charges for the text it reads, so `index` sends only what is new or changed.

<img src="docs/figures/index.svg" width="760" alt="Four items since the last index run. A note with no change is not sent anywhere. A note with a new status and the same text keeps its embedding, and only TurboPuffer is updated. A note with edited text is embedded again. A Git file with one edited line is embedded again as a whole and replaced in the index.">

Embeddings of records are kept in your SQLite file. Those of Git files are kept only in the index. Long texts are split at their headings, so a result can name the section that matched.

### Answering a search

The index only suggests. The library merges its suggestions with whatever has not been indexed yet, then checks each result against your file and your repositories. So an edited note comes back as it is now, never as it was when it was indexed.

<img src="docs/figures/answer.svg" width="760" alt="A keyword search for mint tea. Two ranked lists are merged: what the index matched by word, and what is not indexed yet, matched by word on your computer. The semantic mode adds a third list, by meaning. Each result is then checked in the store and in Git. Mint tea comes back as version 3 and is marked stale, Mint syrup is marked pending, and a section of decisions/water.md is current. A waiting note whose words did not match is named.">

Each result carries an `index_state`:

| `index_state` | What it tells you |
| --- | --- |
| `current` | The index holds this version. |
| `stale` | The index holds an older version. You get the newest one. |
| `pending` | It is not indexed yet. Its words matched. |
| `unverified` | The Git repository could not be read, so the file may have changed. |

A `local` search uses no index, so everything it finds is `current`.

## Commands

| Command | What it does |
| --- | --- |
| `put --request-key KEY` | Saves the JSON record on stdin. The same key and record again changes nothing. `--expected-version` refuses the write if someone else edited first. |
| `get COLLECTION KEY` | Reads a record, or an earlier one with `--version`. |
| `list COLLECTION` | Pages by key. Narrow with `--tag`, `--since` and `--until`. |
| `search QUERY` | Finds records and Git files. Narrow with `--project`, `--kind`, `--status`, `--tag`, `--author`, `--since` and `--until`. `--mode` picks the search, as below. |
| `index` | Sends what changed to the index. `--rebuild` sends every record again, as after a restore. |

### Three ways to search

| `--mode` | Matches | Needs | Reads |
| --- | --- | --- | --- |
| `semantic`, the default | Meaning and words | Gemini and TurboPuffer | The index, plus what waits for it |
| `keyword` | Words | TurboPuffer | The index, plus what waits for it |
| `local` | Words | No account | Every record and Git file, as they are now |

All three take the same filters and dates, and refuse an unknown project, kind or collection. The answer's `mode` says which one ran. A search never switches to another mode by itself.

`local` builds its word index in memory with SQLite's FTS5, for that one search, from the text that passes the filters. Nothing is stored, so there is nothing to rebuild, back up or fall behind. The price is time: about one second for 10,000 notes of 300 words, and two for 200 Git files.

Ask in plain English. Small words such as "in" and "the" are left out when a search matches words, but they stay in the text Gemini embeds, so they can still change the match by meaning. A `keyword` or `local` search made only of small words uses them.

`index` and `search` take `--max-usd` and refuse to spend more on embeddings. It defaults to $0.10 for `index` and $0.01 for `search`. TurboPuffer's charges are outside that cap.

Results are JSON. A failure is one line on stderr, with exit code 1.

A note's key starts with its kind: `research`, `feedback`, `idea` or `progress_log`. Its `status` is `draft`, `accepted`, `superseded` or `retired`. A search leaves out progress logs and superseded notes unless you ask for that kind or status.

## Add your own kinds and collections

Register them in a small program that has the same commands:

```python
from pathlib import Path

from pydantic import BaseModel

from lazar_library.cli import main
from lazar_library.collections import Collection
from lazar_library.git_files import GitHome, GitPaths, GitProject
from lazar_library.library import Library
from lazar_library.metadata import GitKind, NoteKinds


class Recipe(BaseModel):
    minutes: int
    serves: int = 2


LIBRARY = Library(
    kinds=NoteKinds(names=("tasting", "supplier")),
    extra=(Collection("recipe", r"^[a-z0-9-]+$", "Something to cook", Recipe),),
    namespace="teahouse",
    git=GitHome(
        root=Path.home() / "projects",
        projects=(
            GitProject(
                name="teahouse",
                folder="teahouse",
                ref="refs/remotes/origin/main",
                paths=(GitPaths(GitKind.DECISION, "decisions"),),
            ),
        ),
    ),
)

if __name__ == "__main__":
    raise SystemExit(main(library=LIBRARY))
```

The `git` setting is optional. With it, a search also covers Markdown files committed to your Git repositories, here each file under `decisions`. The library never copies them into its file.

To use the library from your own code, open `LIBRARY.session(data_dir)`. Then use `saving.put_record`, `store_records.get`, `search.search`, `local_search.search_local` and `runs.index_all`. Every write runs inside `store.write(session)`.

### Add your own tables

Your tables can share the file. Give `Library` a `Schema` that names your [Alembic](https://alembic.sqlalchemy.org/) folder and its newest revision:

- `env.py` imports `run_revisions` from `lazar_library.migrations.runner` and calls it.
- Your first revision runs `op.execute` on each statement in `lazar_library.library_tables.LIBRARY_TABLES`, then creates your tables.

[`tests/host_migrations`](tests/host_migrations) is a working example. The library refuses a store whose schema it does not know, so it never changes another program's file.

## Back it up

Your records exist only in that one file, so copy it somewhere else as you work. [Litestream](https://litestream.io) does this continuously, to any storage that speaks S3: AWS S3, Cloudflare R2, Backblaze B2, MinIO and others.

Write `litestream.yml`:

```yaml
dbs:
  - path: ${LAZAR_LIBRARY_DATA_DIR}/library.sqlite3
    replica:
      type: s3
      endpoint: ${S3_ENDPOINT}
      region: ${S3_REGION}
      bucket: ${S3_BUCKET}
      path: library
      access-key-id: ${S3_ACCESS_KEY_ID}
      secret-access-key: ${S3_SECRET_ACCESS_KEY}
```

Set those variables from your provider, then keep this running as a service:

```sh
litestream replicate -config litestream.yml
```

To restore into a new folder and check it:

```sh
mkdir -p ~/restored
litestream restore -config litestream.yml -o ~/restored/library.sqlite3 "$LAZAR_LIBRARY_DATA_DIR/library.sqlite3"
LAZAR_LIBRARY_DATA_DIR=~/restored lazar-library list note
```

Before you use the restored store, stop whatever still writes to the old one. Then rebuild the search index from the restored folder, in the namespace that store uses. The command stops if `LAZAR_LIBRARY_NAMESPACE` is not set:

```sh
LAZAR_LIBRARY_DATA_DIR=~/restored LAZAR_LIBRARY_NAMESPACE="${LAZAR_LIBRARY_NAMESPACE:?set it to the namespace of that store}" lazar-library index --rebuild
```

A restored store can be older than the index, so search would match text the store no longer holds. The rebuild removes every record from the index and sends the restored ones again. If it breaks off, run it again.

- **Records** cost Gemini nothing if they were embedded before, because their embeddings are in the store.
- **Git files** keep their embeddings only in the index. A rebuild leaves them alone. If the namespace itself is lost, they are embedded and paid for again, up to `--max-usd` in each run.

The index itself needs no backup. From then on, set `LAZAR_LIBRARY_DATA_DIR` to the restored folder.

Try a restore before you need one. Commands for checking backups are planned for a later version.

## Work on it

```sh
uv sync --locked
tools/check.sh
```

GitHub Actions runs the same script and a secret scan on every push and pull request. The tests replace both services, so they need no keys.

## License

[MIT + No Claude (MITNC-1.0)](LICENSE). You may use, change, share and sell it, as with MIT, if you keep the notice and the exclusion. It grants no rights to Anthropic, PBC, its affiliates, anyone acting for them, or systems they run for their own benefit. Everyone else may use it with any tools they like. The LICENSE file is what counts; this is a summary.
