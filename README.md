# Lazar Library

Keep notes and other records in one SQLite file, with every version of each, and find them by word or by meaning.

- **One file.** Records live in SQLite. Each edit keeps the version before it, and a retried write changes nothing.
- **Search by meaning and by word.** Gemini turns text into embeddings, TurboPuffer holds the index, and only changed text is paid for again.
- **Free to try.** Word search also runs inside SQLite on your computer, with no account.
- **Points to Git.** Decisions and specs stay in their repositories. A search returns the file, the section and the commit.
- **Says what it could not search.** An edited record is still found, and one that waits for the index is named.
- **Yours to extend.** Add your own note kinds, collections and tables.

## What you need

- Python 3.12 and [uv](https://docs.astral.sh/uv/), on Linux or macOS.

That is enough to save, read, list and search by word. To search by meaning, you also need:

- A [Gemini API key](https://ai.google.dev/gemini-api/docs/api-key). Embedding costs $0.15 per million tokens. On the free tier, Google may use what you send to improve its products.
- A [TurboPuffer account](https://turbopuffer.com/pricing). Its smallest plan has a monthly minimum of $16.

Prices are as of December 2026. `index` and a search by meaning send text to both services. `search --mode local` sends nothing anywhere.

## Start

```sh
uv tool install git+https://github.com/mauricedesaxe/lazar-library@v0.1.0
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
