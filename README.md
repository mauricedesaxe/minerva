# Minerva

> The Minerva names below are available from release 0.7.2. The 0.7.1 release and earlier use Lazar Library names.

**Compatibility:** For at least one release, `lazar_library` imports, the `lazar-library` command and the `ghcr.io/mauricedesaxe/lazar-library` image remain available but are deprecated. Switch to `minerva`, `minerva` and `ghcr.io/mauricedesaxe/minerva`. The `LAZAR_LIBRARY_*` environment variables remain accepted; `MINERVA_*` takes precedence. Backup locations and prefixes stay unchanged.

Minerva is a very lightweight, very searchable data store for any content or information you want to keep. It is a command-line tool and Python package: add your notes, get them back and search through them.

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
uv tool install git+https://github.com/mauricedesaxe/minerva@v0.7.5
mkdir -p ~/library
export MINERVA_DATA_DIR=~/library
```

Save a note and find it by word, with no account:

```sh
minerva put --request-key mint-tea-1 <<'JSON'
{
  "collection": "note",
  "key": "idea:mint-tea",
  "title": "Mint tea",
  "text": "Offer mint tea after dinner.",
  "data": {"kind": "idea", "project": "teahouse", "status": "draft"}
}
JSON
minerva search "mint teas" --mode local
```

With both accounts, index it and find it by meaning:

```sh
export MINERVA_NAMESPACE=my-library
export GEMINI_API_KEY=...
export TURBOPUFFER_API_KEY=...
export TURBOPUFFER_REGION=gcp-us-central1

minerva index
minerva search "herbal drinks in the evening"
```

Give each store a namespace of its own. Rows are numbered from 1 in every store, so two stores in one namespace overwrite each other.

## How it works

### Saving a note

Each save carries a request key that you choose. If you never saw the reply, send the same save again: the library recognizes the key and changes nothing. An edit can also name the version it replaces, so a second person or agent cannot overwrite a change they have not read.

<img src="docs/figures/versions.svg" width="760" alt="Four saves of one note. The first makes version 1. The same request key again changes nothing. An edit that expects version 1 makes version 2 and keeps version 1. A later edit that still expects version 1 is refused with version_conflict, and version 2 stays.">

Read an earlier version with `minerva get note idea:mint-tea --version 1`.

### Workspaces

Every note is in one workspace, `shared` by default, and a key is unique inside it. `--workspace` narrows a read. Workspaces do not limit access yet ([more](docs/workspaces.md)).

### Searching by word or by meaning

A search by word finds a note that shares words with your question. A search by meaning also finds one that shares none. You pick with `--mode`: `local` and `keyword` match words, and `semantic` also matches meaning. [Three ways to search](#three-ways-to-search) compares them.

<img src="docs/figures/word-or-meaning.svg" width="760" alt="One note says: Offer mint tea after dinner. The question mint teas shares its words, so the local, keyword and semantic modes all find it. The question herbal drinks in the evening shares no word with it, so only the semantic mode finds it.">

### Indexing for search by meaning

An embedding is a list of numbers that stands for what a text means. Gemini makes one for each text, and TurboPuffer finds the ones closest to your question. Gemini charges for the text it reads, so `index` sends only what is new or changed.

<img src="docs/figures/index.svg" width="760" alt="Four items since the last index run. A note with no change is not sent anywhere. A note with a new status and the same text keeps its embedding, and only TurboPuffer is updated. A note with edited text is embedded again. A Git file with one edited section has only that section embedded again, and its other sections keep their embeddings.">

Embeddings of records are kept in your SQLite file. Those of Git files are kept only in the index. Long texts are split at their headings, so a result can name the section that matched. When a Git file changes, each section whose text is unchanged, even one that moved, keeps the embedding the index holds for it, and only new or edited sections are paid for. The spend cap counts only those. A new title changes every section, since each one starts with it.

### Answering a search

The index only suggests. The library merges its suggestions with whatever has not been indexed yet, then checks each result against your file and your repositories. So an edited note comes back as it is now, never as it was when it was indexed.

In `semantic` and `keyword` searches, a section of a Git file is a project's own settled text, so it comes before a note that matches about as well. When you select workspaces, only Git projects assigned to one of them get this boost. A search ranks the same whatever number of results you ask for, up to 50: ten results are the first ten of fifty.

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
| `put --request-key KEY` | Saves the JSON record on stdin, in `shared` or `--workspace`, which a collection such as `capture` requires. The same key and record again changes nothing. `--expected-version` refuses it if someone else edited first. |
| `get COLLECTION KEY` | Reads a record, or an earlier one with `--version`. `--workspace` picks one of several. |
| `delete COLLECTION KEY --request-key KEY` | Deletes a record in `shared` or `--workspace`, which a collection such as `capture` requires. `get --version` still reads its versions. The same key again changes nothing. `--expected-version` refuses it if someone else edited first. |
| `list COLLECTION` | Pages by key. Narrow with `--tag`, `--since`, `--until` and `--workspace`. |
| `search QUERY` | Finds records and Git files. Narrow with `--project`, `--kind`, `--status`, `--tag`, `--author`, `--since`, `--until` and `--workspace`. `--mode` picks the search, as below. |
| `index` | Sends what changed to the index. `--rebuild` sends every record again, as after a restore. `--workspace` narrows it. |
| `note move COLLECTION KEY --from W --to W` | Moves a record between workspaces. |
| `serve` | Shares the store over MCP. [More below](#share-it-with-other-computers-and-people). |
| `access add NAME`, `access list`, `access remove NAME` | Says who may call the server. |
| `backup run` | Copies the store to S3 storage until you stop it. On macOS, `backup install` does it in the background. |
| `backup status` | Names the last upload, and fails when it is late or new saves are not copied. |
| `backup restore` | Rebuilds the store or, with `--target`, another file. [More below](#back-it-up). |
| `ingest status` | Shows ingestion job counts by state, recent jobs and today's API spend. |
| `ingest process` | Processes pending ingestion jobs via `--subscription codex\|gemini\|claude` (Route B, $0 API spend) or `--route a` (DailyBudget-capped API). |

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
| `MINERVA_DATA_DIR` | The folder that holds `library.sqlite3`. Every command needs it. |
| `MINERVA_NAMESPACE` | The prefix of this store's TurboPuffer namespaces. |
| `GEMINI_API_KEY` | Embeds text for search by meaning. |
| `TURBOPUFFER_API_KEY`, `TURBOPUFFER_REGION` | The search index. |
| `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | The backup's storage. |
| `S3_ENDPOINT` | The storage provider's address, with its path if it has one but without the bucket's name. Leave it out for AWS. |
| `S3_PREFIX` | Where in the bucket the backup goes. `lazar-library` by default. |
| `S3_PATH_STYLE` | `true` puts the bucket in the path on AWS. With an endpoint, it always is. |
| `MINERVA_BACKUP_DIR` | Where Litestream and its config live. By default `~/.local/state/lazar-library/backup`, or the same under `XDG_STATE_HOME`, and on macOS `~/Library/Application Support/lazar-library/backup`. |
| `MINERVA_BACKUP_LABEL` | The name of the macOS job. `lazar-library.backup` by default. |
| `MINERVA_PUBLIC_URL` | Public HTTPS URL for OAuth 2.1 sign-in (on Railway, `RAILWAY_PUBLIC_DOMAIN` sets this automatically). |
| `MINERVA_OAUTH_PASSWORD` | Sign-in password for OAuth 2.1 browser sign-in (at least 12 characters). |
| `MINERVA_OAUTH_OWNER` | Caller name recorded in `saved_by` for OAuth password sign-ins (`owner` by default). |
| `MINERVA_INGEST_MODEL` | Model used by Route A ingestion enrichment (`gemini-3.5-flash-lite` by default). |
| `MINERVA_INGEST_API_URL` | Optional OpenAI-compatible base URL for Route A ingestion enrichment. |
| `MINERVA_INGEST_API_KEY` | API key for Route A when using `MINERVA_INGEST_API_URL` (falls back to `GEMINI_API_KEY` for Gemini). |
| `MINERVA_INGEST_INPUT_USD_PER_M`, `MINERVA_INGEST_OUTPUT_USD_PER_M` | Required per-million token USD prices when Route A uses a non-default model or OpenAI-compatible endpoint. |

A second store on one computer needs a backup folder of its own and, on macOS, a label of its own.

## Share it with other computers and people

One computer keeps the file and serves it over [MCP](https://modelcontextprotocol.io). Every other computer, person and agent uses it from there.

```sh
uv tool install "minerva[serve] @ git+https://github.com/mauricedesaxe/minerva@v0.7.5"
minerva access add ada
minerva access add research-bot --agent
minerva serve
```

`access add` prints a token once. Only a hash of it is kept, so nobody can look it up later.

The server listens at `http://127.0.0.1:8000/mcp`, which only this computer can reach.

**Everyone with a token can read everything, and save to and delete from every collection.** There are no permissions yet, so give a token only to someone who may see it all.

**One-click Railway deploy**, [this guide](docs/connect.md) deploys Minerva into your own Railway account with OAuth sign-in and connects ChatGPT, Gemini, Cursor, Claude, Codex and Executor.

**For a company**, [this guide](docs/company.md) goes from an empty server to a library the whole team uses. It has a container image, backups, adding and removing people, and a restore to practise.

**Done-for-you setup:** Minerva is source-available under [MITNC-1.0](LICENSE) and free to self-host. If you want a done-for-you deployment, assistant connection (ChatGPT, Gemini, Claude) and custom workflow skills, you can book the [$1,000 one-time setup](https://alexlazar.dev/minerva-setup/) ($0 ongoing fee from us).

[Sharing the library](docs/serving.md) shows how to reach it from another computer, remove someone, limit what it costs, read Git files and keep it running.

## Add your own kinds and collections

Register them in a small program that has the same commands:

```python
from pathlib import Path

from pydantic import BaseModel

from minerva.cli import main
from minerva.collections import Collection
from minerva.git_files import GitHome, GitPaths, GitProject
from minerva.library import Library
from minerva.metadata import GitKind, NoteFields, NoteKinds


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

To use the library from your own code, open `LIBRARY.session(data_dir)`. Then use `saving.put_record`, `saving.delete_record`, `store_records.get`, `search.search`, `local_search.search_local` and `runs.index_all`. Every write runs inside `store.write(session)`. Save and delete notes through the library, or in a migration: a `local` search does not see an edit made to its tables any other way.

### Require a project, status and date

`note_fields` is optional. Here every note must give `data.project`, `data.status` and `data.effective_on`, the day it holds from, and its project must be `teahouse` or `shared`. A save that lacks one, or names another project in `data.project` or a `project:` tag, is refused with `invalid_data` or `refused`, and nothing is written. Leave out `projects` to take any project name, and name in `required` only the fields you want.

A [served](#share-it-with-other-computers-and-people) library names these rules in its `save` tool, so agents see them before they save. Notes saved before you required a field keep their versions, and their next edit needs it. A search for a registered project works before any note names it.

### Keep captures of screenshots and recordings

`Library(extra=(CAPTURES,))`, from `minerva.captures`, turns on a `capture` collection for the approved moments of screenshots and recordings, with their speech, on-screen text, notes and AI descriptions searchable beside your notes. [Captures](docs/captures.md) shows what one holds.

### Add your own tables

Your tables can share the file, with migrations of your own. [Adding your own tables](docs/own-tables.md) shows how.

## Back it up

Your records exist only in that one file, so copy it somewhere else as you work. `minerva backup` keeps a copy in any storage that speaks S3, and restores it. [Litestream](https://litestream.io) does the copying: it uploads each change within a second or two, and you can go back to any moment of the last 14 days. The first run downloads the pinned Litestream release and checks its hash.

[Backing it up](docs/backup.md) shows how to name your storage, keep the backup running, try a restore, restore for real, and back up from your own program.

## Work on it

```sh
uv sync --locked --all-extras
tools/check.sh
```

GitHub Actions runs the same script and a secret scan on every push and pull request. The tests replace both services, so they need no keys.

It also builds the container image and runs the commands of the [company guide](docs/company.md) with it. That check runs on an Intel or AMD processor. To do it on your computer, with Docker, build the image under the name in the guide's `compose.yaml` and run `tools/follow_guide.py`.

A third check serves the image to invented people and kills it twice under load, as [the load test](docs/load-test.md) describes.

A tag such as `v0.7.0` runs the same check, then builds the image for ARM too and publishes both. The package is public. After each release, check that anyone can pull it, with an empty folder in place of your own Docker sign-in: `docker --config "$(mktemp -d)" pull` and the image with its new version.

## License

[MIT + No Claude (MITNC-1.0)](LICENSE). You may use, change, share and sell it, as with MIT, if you keep the notice and the exclusion. It grants no rights to Anthropic, PBC, its affiliates, anyone acting for them, or systems they run for their own benefit. Everyone else may use it with any tools they like. The LICENSE file is what counts; this is a summary.
