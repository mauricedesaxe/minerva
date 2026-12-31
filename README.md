# Lazar Library

Lazar Library is a very lightweight, very searchable data store for any content or information you want to keep. It is a command-line tool and Python package: add your notes, get them back and search through them.

You can search by word for free, with no account. With a Gemini and a TurboPuffer account, you can also search by meaning. People use it from a shell. Scripts and AI agents can too, because records go in as JSON and answers come out as JSON.

<img src="docs/figures/overview.svg" width="760" alt="You, a script or an AI agent save notes into library.sqlite3 on your computer. A search by word reads them there. Search by meaning is optional: index sends what changed to Gemini, which turns text into numbers, and TurboPuffer finds the closest. A note comes back whole.">

- **One file.** Your records live in SQLite, on your computer. Each edit keeps the version before it.
- **Anything worth keeping.** Ideas, research, feedback, logs, or [kinds of your own](#add-your-own-kinds-and-collections).
- **Safe to retry.** Sending the same save twice changes nothing, and an edit can refuse to overwrite a version you have not seen.
- **Honest answers.** A search says which results the index has not caught up with, and names what it could not match.
- **Alone or shared.** It is a tool for one person by default. [Serve it](#share-it-with-other-computers-and-people) and your other computers, your team and your agents use the same library over MCP.
- **Yours to extend.** Add your own note kinds, collections and tables.

## What you need

- Python 3.12 and [uv](https://docs.astral.sh/uv/), on Linux or macOS.

That is enough to save, read, list and search by word. To search by meaning, you also need:

- A [Gemini API key](https://ai.google.dev/gemini-api/docs/api-key). Embedding costs $0.15 per million tokens. On the free tier, Google may use what you send to improve its products.
- A [TurboPuffer account](https://turbopuffer.com/pricing). Its smallest plan has a monthly minimum of $16.

To share it, install the `serve` extra. To [back it up](#back-it-up), you need a bucket in any storage that speaks S3.

Prices are as of December 2026. `index` and a search by meaning send text to both services. `search --mode local` sends nothing anywhere.

## Start

```sh
uv tool install git+https://github.com/mauricedesaxe/minerva@v0.5.0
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

<img src="docs/figures/index.svg" width="760" alt="Four items since the last index run. A note with no change is not sent anywhere. A note with a new status and the same text keeps its embedding, and only TurboPuffer is updated. A note with edited text is embedded again. A Git file with one edited section has only that section embedded again, and its other sections keep their embeddings.">

Embeddings of records are kept in your SQLite file. Those of Git files are kept only in the index. Long texts are split at their headings, so a result can name the section that matched. When a Git file changes, each section whose text is unchanged, even one that moved, keeps the embedding the index holds for it, and only new or edited sections are paid for. The spend cap counts only those. A new title changes every section, since each one starts with it.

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

A `local` search never uses that index, so everything it finds is `current`.

## Commands

| Command | What it does |
| --- | --- |
| `put --request-key KEY` | Saves the JSON record on stdin. The same key and record again changes nothing. `--expected-version` refuses the write if someone else edited first. |
| `get COLLECTION KEY` | Reads a record, or an earlier one with `--version`. |
| `list COLLECTION` | Pages by key. Narrow with `--tag`, `--since` and `--until`. |
| `search QUERY` | Finds records and Git files. Narrow with `--project`, `--kind`, `--status`, `--tag`, `--author`, `--since` and `--until`. `--mode` picks the search, as below. |
| `index` | Sends what changed to the index. `--rebuild` sends every record again, as after a restore. |
| `serve` | Shares the store over MCP. [More below](#share-it-with-other-computers-and-people). |
| `access add NAME`, `access list`, `access remove NAME` | Says who may call the server. |
| `backup run` | Copies the store to S3 storage until you stop it. On macOS, `backup install` does it in the background. |
| `backup status` | Names the last upload, and fails when it is late or new saves are not copied. |
| `backup restore` | Rebuilds the store or, with `--target`, another file. [More below](#back-it-up). |

### Three ways to search

| `--mode` | Matches | Needs | Reads |
| --- | --- | --- | --- |
| `semantic`, the default | Meaning and words | Gemini and TurboPuffer | The index, plus what waits for it |
| `keyword` | Words | TurboPuffer | The index, plus what waits for it |
| `local` | Words | No account | Your notes and Git files, as they are now |

All three take the same filters and dates, and refuse an unknown project, kind or collection. The answer's `mode` says which one ran. A search never switches to another mode by itself.

`local` keeps a word index beside your store, in `library.sqlite3.words`. Each search first reads what was saved or deleted since the last one, by any program, so it finds every note saved before it began. A typical search takes about 20 ms over 10,000 notes of 300 words, and a tenth of a second over 100,000. Very common words can take ten times as long. The first search builds the index, which takes about one second for 10,000 notes and 12 for 100,000.

The words of your Git files are kept in a second file, `library.sqlite3.git-words`. Each search asks Git for your branch's commit and its list of files, so it never misses a commit, and reads only files with new content. Over 160 real files a typical search takes about 20 ms, and over 1,700 about 40 ms. The first one reads them all, in about half a second and 4 seconds. After each commit, the first search with `--since` or `--until` also asks Git when each file last changed, unless the file says so. That takes about 2 seconds for 160 files with 8,000 commits behind them.

You never have to look after these files. They are made from your notes and your Git repositories, so leave them out of your backups and delete them whenever you like: the next search builds them again. A search does the same after an update and when a file is damaged, and for your notes after a restore. If a file cannot be used, because the disk is full for example, the search builds the index in memory instead. They hold the words of your notes and Git files, and the files' titles and headings, so they get the store's permissions: whoever can read the store can read them.

Ask in plain English. Small words such as "in" and "the" are left out when a search matches words, but they stay in the text Gemini embeds, so they can still change the match by meaning. A `keyword` or `local` search made only of small words uses them.

`index` and `search` take `--max-usd` and refuse to spend more on embeddings. It defaults to $0.10 for `index` and $0.01 for `search`. TurboPuffer's charges are outside that cap.

Results are JSON. A failure is one line on stderr, with exit code 1.

A note's key starts with its kind: `research`, `feedback`, `idea` or `progress_log`. Its `status` is `draft`, `accepted`, `superseded` or `retired`. A note needs only its kind, unless your own program [requires more](#require-a-project-status-and-date). A search leaves out progress logs and superseded notes unless you ask for that kind or status.

### Settings

The command reads its settings from environment variables. Each part needs only its own.

| Variable | What it sets |
| --- | --- |
| `LAZAR_LIBRARY_DATA_DIR` | The folder that holds `library.sqlite3`. Every command needs it. |
| `LAZAR_LIBRARY_NAMESPACE` | The TurboPuffer namespace of this store. |
| `GEMINI_API_KEY` | Embeds text for search by meaning. |
| `TURBOPUFFER_API_KEY`, `TURBOPUFFER_REGION` | The search index. |
| `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | The backup's storage. |
| `S3_ENDPOINT` | The storage provider's address, with its path if it has one but without the bucket's name. Leave it out for AWS. |
| `S3_PREFIX` | Where in the bucket the backup goes. `lazar-library` by default. |
| `S3_PATH_STYLE` | `true` puts the bucket in the path on AWS. With an endpoint, it always is. |
| `LAZAR_LIBRARY_BACKUP_DIR` | Where Litestream and its config live. By default `~/.local/state/lazar-library/backup`, or the same under `XDG_STATE_HOME`, and on macOS `~/Library/Application Support/lazar-library/backup`. |
| `LAZAR_LIBRARY_BACKUP_LABEL` | The name of the macOS job. `lazar-library.backup` by default. |

A second store on one computer needs a backup folder of its own and, on macOS, a label of its own.

## Share it with other computers and people

One computer keeps the file and serves it over [MCP](https://modelcontextprotocol.io). Every other computer, person and agent uses it from there.

```sh
uv tool install "lazar-library[serve] @ git+https://github.com/mauricedesaxe/minerva@v0.5.0"
lazar-library access add ada
lazar-library access add research-bot --agent
lazar-library serve
```

`access add` prints a token once. Only a hash of it is kept, so nobody can look it up later.

The server listens at `http://127.0.0.1:8000/mcp`, which only this computer can reach.

**Everyone with a token can read everything and save to every collection.** There are no permissions yet, so give a token only to someone who may see it all.

[Sharing the library](docs/serving.md) shows how to reach it from another computer, remove someone, limit what it costs, read Git files and keep it running.

## Add your own kinds and collections

Register them in a small program that has the same commands:

```python
from pathlib import Path

from pydantic import BaseModel

from lazar_library.cli import main
from lazar_library.collections import Collection
from lazar_library.git_files import GitHome, GitPaths, GitProject
from lazar_library.library import Library
from lazar_library.metadata import GitKind, NoteFields, NoteKinds


class Recipe(BaseModel):
    minutes: int
    serves: int = 2


LIBRARY = Library(
    kinds=NoteKinds(names=("tasting", "supplier")),
    note_fields=NoteFields(
        projects=("teahouse", "shared"),
        required=frozenset({"project", "status", "effective_on"}),
    ),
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

The `git` setting is optional. With it, a search also covers Markdown files committed to your Git repositories, here each file under `decisions`. The library never copies them into your store. A `local` search keeps [an index of their words](#three-ways-to-search) beside it.

To use the library from your own code, open `LIBRARY.session(data_dir)`. Then use `saving.put_record`, `store_records.get`, `search.search`, `local_search.search_local` and `runs.index_all`. Every write runs inside `store.write(session)`. Save and delete notes through the library, or in a migration: a `local` search does not see an edit made to its tables any other way.

### Require a project, status and date

`note_fields` is optional. Here every note must give `data.project`, `data.status` and `data.effective_on`, the day it holds from, and its project must be `teahouse` or `shared`. A save that lacks one, or names another project in `data.project` or a `project:` tag, is refused with `invalid_data` or `refused`, and nothing is written. Leave out `projects` to take any project name, and name in `required` only the fields you want.

A [served](#share-it-with-other-computers-and-people) library names these rules in its `save` tool, so agents see them before they save. Notes saved before you required a field keep their versions, and their next edit needs it. A search for a registered project works before any note names it.

### Add your own tables

Your tables can share the file. Give `Library` a `Schema` that names your [Alembic](https://alembic.sqlalchemy.org/) folder and its newest revision:

- `env.py` imports `run_revisions` from `lazar_library.migrations.runner` and calls it.
- Your first revision runs `op.execute` on each statement in `lazar_library.library_tables.LIBRARY_TABLES`, then creates your tables.
- A later revision runs each statement in `CALLERS`, from the same module. It adds who made each save.

Before you move an app from 0.3 to 0.4.0, add that revision and name it as your newest. The key of `requests` is now `caller` and `request_key` together.

[`tests/host_migrations`](tests/host_migrations) is a working example. The library refuses a store whose schema it does not know, so it never changes another program's file.

If your app runs its migrations at one step of its own and must never have a store migrated anywhere else, open it there with `store.open_current_session(data_dir, schema=...)` instead. It opens only a store that already exists at your newest revision. It never creates or migrates one, and it refuses any other without changing a byte of it. Its `after_write` runs after a session that wrote, so you know when to back the store up.

## Back it up

Your records exist only in that one file, so copy it somewhere else as you work. `lazar-library backup` keeps a copy in any storage that speaks S3, and restores it. [Litestream](https://litestream.io) does the copying: it uploads each change within a second or two, and you can go back to any moment of the last 14 days. The first run downloads the pinned Litestream release and checks its hash.

### Name your storage

Make a private bucket, and a key that may list, read, write and delete in that bucket only. Then set:

```sh
export S3_BUCKET=my-library-backup
export S3_ENDPOINT=...
export S3_REGION=...
export S3_ACCESS_KEY_ID=...
export S3_SECRET_ACCESS_KEY=...
```

| Provider | `S3_ENDPOINT` | `S3_REGION` |
| --- | --- | --- |
| Cloudflare R2 | `https://ACCOUNT_ID.r2.cloudflarestorage.com` | `auto` |
| AWS S3 | Leave it out | The bucket's, such as `eu-central-1` |
| Backblaze B2 | The one its bucket page shows, such as `https://s3.us-west-004.backblazeb2.com` | The part after `s3.`, such as `us-west-004` |
| Garage, MinIO or another server you run | Its address, such as `https://s3.example.com` | The one the server is set to |

Give each store and each computer an `S3_PREFIX` of its own if they share a bucket. The [settings](#settings) list the rest.

### Keep it running

`lazar-library backup run` uploads until you stop it. It works on Linux and macOS, and any service manager can keep it running. With systemd, put the variables in `~/.config/lazar-library.env`, one `NAME=value` per line, and run `chmod 600` on it. `LAZAR_LIBRARY_DATA_DIR` belongs there too, as a full path. Then save this as `~/.config/systemd/user/lazar-library-backup.service`:

```ini
[Service]
EnvironmentFile=%h/.config/lazar-library.env
ExecStart=%h/.local/bin/lazar-library backup run
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```sh
systemctl --user enable --now lazar-library-backup
loginctl enable-linger
```

The second command keeps it running while you are logged out. The other `backup` commands need the same variables. Load them into a shell with `set -a; . ~/.config/lazar-library.env; set +a`.

**The background job is for macOS only.** There, `lazar-library backup install` sets up a launchd job that starts at login, so you need no service manager. Run it again after you change a key. `backup uninstall` stops the job and deletes the key it used. On Linux, `install` changes nothing and names `backup run`.

`lazar-library backup status` names the last upload. It exits with code 1 when nothing is running, when Litestream cannot copy new saves, for example because the disk is full, or when the last upload is more than five minutes old. A scheduled check can then warn you. A save made in the last few seconds may not be uploaded yet.

### Try a restore

Do this once now, before you need it. It writes to a new folder and leaves your store alone:

```sh
lazar-library backup restore --target ~/restore-drill/library.sqlite3
LAZAR_LIBRARY_DATA_DIR=~/restore-drill lazar-library list note
rm -r ~/restore-drill
```

Every restore checks the copy before it writes anything: the file must be whole, and its tables must be ones this version knows.

### Restore for real

Stop whatever writes to the store, and stop `backup run` if you use it. Then:

```sh
lazar-library backup restore --replace
```

`--replace` moves the store that stands there aside, under a name ending in `.before-restore-` and the time. It never deletes it. To go back to a moment, add `--at 2026-01-31T09:00:00Z`.

A restored store starts a new history in the bucket, at a new path, so it can never mix with the old one. macOS starts it by itself: it first writes the new path to the bucket, and if the storage refuses, it leaves your store and its backup as they were. So on macOS even a restore from a `--file` needs the storage. Elsewhere, start `backup run` again. Old paths stay in the bucket: `--path` restores one, and deleting one is up to you.

On a new computer that keeps the store in another folder, the command stops and names the bucket's current path. Pass that path with `--path`.

A restored store can be older than the search index, so a search would match text the store no longer holds. If you search by meaning, rebuild the index:

```sh
lazar-library index --rebuild
```

The rebuild removes every record from the index and sends the restored ones again. If it breaks off, run it again.

- **Records** cost Gemini nothing if they were embedded before, because their embeddings are in the store.
- **Git files** keep their embeddings only in the index. A rebuild leaves them alone. If the namespace itself is lost, they are embedded and paid for again, up to `--max-usd` in each run.

Neither index needs a backup: not this one, and not the word indexes of a `local` search.

### If you wrote your own `litestream.yml`

Version 0.2.0 showed how to run Litestream by hand. Stop that Litestream before you start `backup run` or `backup install`: only one may copy a store. The new backup starts at a path of its own, and the old copy stays in the bucket until you delete it.

### Back up from your own program

Build a `replica_domain.ReplicaSettings` with your own bucket, paths, folders and launchd label, and an `object_storage.StorageAccess` with the key. `backup_cli.run_backup` then runs an operation given as a `backup_input.BackupInput`, which reads from JSON.

To hear when uploads stop, give `Library` an `after_write` that calls `replica_health.check_after_write`. It runs after each write and warns. On macOS it also starts a job that is missing.

## Work on it

```sh
uv sync --locked --all-extras
tools/check.sh
```

GitHub Actions runs the same script and a secret scan on every push and pull request. The tests replace both services, so they need no keys.

## License

[MIT + No Claude (MITNC-1.0)](LICENSE). You may use, change, share and sell it, as with MIT, if you keep the notice and the exclusion. It grants no rights to Anthropic, PBC, its affiliates, anyone acting for them, or systems they run for their own benefit. Everyone else may use it with any tools they like. The LICENSE file is what counts; this is a summary.
