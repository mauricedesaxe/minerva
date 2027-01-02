# Minerva

Minerva keeps versioned notes in a SQLite file you control. Save a note from your terminal, find it from your AI assistant, and read the original even after someone edits it.

[Start locally](#start) · [Connect an assistant](docs/connect.md) · [Deploy on Railway](https://railway.com/deploy/minerva) · [Upgrade from Lazar Library](#upgrading-from-lazar-library)

<img src="docs/figures/overview.svg" width="760" alt="A terminal saves the note ‘Offer mint tea after dinner.’ Minerva keeps each version in library.sqlite3. An assistant searching for ‘mint teas’ over MCP finds the same note.">

- **Search locally** from the command line or Python without an account. Scripts can send and receive JSON.
- **Share one library** with [teammates and assistants over MCP](#share-it-with-other-computers-and-people). Optionally include [committed Markdown](#add-your-own-kinds-and-collections) and [approved moments from recordings](docs/captures.md) in search.
- **[Search by meaning](#what-you-need)** with Gemini and TurboPuffer to find “mint tea” even when you ask for “herbal drinks”.

The install commands pin **v0.7.6**, which includes [source ingestion](#bring-in-source-documents), the [Cloudflare D1 adapters](#move-a-library-between-stores), and one-step Claude setup.

## Start

On Linux or macOS, use [uv](https://docs.astral.sh/uv/) to install Minerva with Python 3.12:

```sh
uv tool install --python 3.12 git+https://github.com/mauricedesaxe/minerva@v0.7.6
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

Look for `idea:mint-tea`, version `1`, in the JSON results. Run the same save again with the same request key and you still have one version.

## What you need

That’s all you need for local word search. To search by meaning, add:

- A [Gemini API key](https://ai.google.dev/gemini-api/docs/api-key). Embedding costs $0.15 per million tokens. On the free tier, Google may use what you send to improve its products.
- A [TurboPuffer account](https://turbopuffer.com/pricing). Its smallest plan has a monthly minimum of $16.

Prices are as of December 2026. `index` sends changed content to the search services. A semantic search sends your question to Gemini and queries TurboPuffer. `search --mode local` contacts neither.

With both accounts, index the note and search by meaning:

```sh
export MINERVA_NAMESPACE=my-library
export GEMINI_API_KEY=...
export TURBOPUFFER_API_KEY=...
export TURBOPUFFER_REGION=gcp-us-central1

minerva index
minerva search "herbal drinks in the evening"
```

Give each store its own namespace prefix. Minerva makes a namespace for each workspace and Git project under it. Sharing a prefix between stores can overwrite another store's index.

## How it works

### Saving a note

Each save carries a request key that you choose. If you never saw the reply, send the same save again: the library recognizes the key and changes nothing. An edit can also name the version it replaces, so a second person or agent cannot overwrite a change they have not read.

<img src="docs/figures/versions.svg" width="760" alt="Four saves of one note. The first makes version 1. The same request key again changes nothing. An edit that expects version 1 makes version 2 and keeps version 1. A later edit that still expects version 1 is refused with version_conflict, and version 2 stays.">

Read an earlier version with `minerva get note idea:mint-tea --version 1`.

### Workspaces

New notes go to `shared` unless you name a workspace. Two workspaces can each have an `idea:mint-tea`. If both do, `get` returns `ambiguous` unless you specify which one you mean:

```sh
minerva get note idea:mint-tea --workspace shared
minerva search "mint teas" --mode local --workspace shared
```

Repeat `--workspace` to search several existing [workspaces](docs/workspaces.md). They filter results, not access. Moving a note moves its history too. Deleting it hides it from ordinary reads and searches but keeps its versions and reserves the key in that workspace.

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

For `put` and `delete`, notes default to `shared`. Captures and sources require an explicit `--workspace`.

| Command | What it does |
| --- | --- |
| `put --request-key KEY` | Saves the JSON record on stdin. The same key and record again changes nothing. Use `--expected-version` to guard an edit. |
| `get COLLECTION KEY` | Reads a record, or an earlier one with `--version`. `--workspace` picks one of several. |
| `delete COLLECTION KEY --request-key KEY` | Deletes a record. Retries are safe. `--expected-version` refuses a delete after a newer edit. `get --version` still reads earlier versions. |
| `list COLLECTION` | Pages by key. Narrow with `--tag`, `--since`, `--until` and `--workspace`. |
| `search QUERY` | Finds records and Git files. Narrow with `--collection`, `--project`, `--kind`, `--status`, `--tag`, `--author`, `--since`, `--until` and `--workspace`. `--mode` picks the search, as below. |
| `index` | Sends what changed to the index. `--rebuild` sends every record again, as after a restore. `--workspace` narrows it. |
| `note move COLLECTION KEY --from W --to W` | Moves a record between workspaces. |
| `serve` | Shares the store over MCP. Pass `--init` to create `MINERVA_DATA_DIR` (mode `0700`) or use the OS default folder when unset. [More below](#share-it-with-other-computers-and-people). |
| `access add NAME`, `access list`, `access remove NAME` | Says who may call the server. |
| `backup run` | Copies the store to S3 storage until you stop it. On macOS, `backup install` does it in the background. |
| `backup status` | Names the last upload, and fails when it is late or new saves are not copied. |
| `backup restore` | Rebuilds the store or, with `--target`, another file. [More below](#back-it-up). |
| `export --to-d1-sql FILE` | Writes the store as [portable SQL](#move-a-library-between-stores). Use a `.gz` suffix or `--gzip` to compress it. |
| `import --from-sql FILE` | Reads plain or gzipped SQL into SQLite. Use `--target` to write a separate file. |
| `ingest status` | Shows recent [source jobs](#bring-in-source-documents), counts by state and today's API spend. |
| `ingest process` | Runs queued jobs with a subscription CLI or an API. Use `--workspace` and `--limit` to narrow a run. |

### Three ways to search

| `--mode` | Matches | Needs | Reads |
| --- | --- | --- | --- |
| `semantic`, the CLI default | Meaning and words | Gemini and TurboPuffer | The index, plus what waits for it |
| `keyword` | Words | TurboPuffer | The index, plus what waits for it |
| `local` | Words | No account | Your notes and Git files, as they are now |

The MCP server defaults to `semantic` when both services are configured and `local` otherwise. All three modes take the same filters and dates, and refuse an unknown project, kind or collection. The answer's `mode` says which one ran. A search never switches to another mode by itself.

`local` keeps a word index beside your store, in `library.sqlite3.words`. Each search first reads what was saved or deleted since the last one, by any program, so it finds every note saved before it began. A typical search takes about 20 ms over 10,000 notes of 300 words, and a tenth of a second over 100,000. Very common words can take ten times as long. The first search builds the index, which takes about one second for 10,000 notes and 12 for 100,000.

The words of your Git files are kept in a second file, `library.sqlite3.git-words`. Each search asks Git for your branch's commit and its list of files, so it never misses a commit, and reads only files with new content. Over 160 real files a typical search takes about 20 ms, and over 1,700 about 40 ms. The first one reads them all, in about half a second and 4 seconds. After each commit, the first search with `--since` or `--until` also asks Git when each file last changed, unless the file says so. That takes about 2 seconds for 160 files with 8,000 commits behind them.

You never have to look after these files. They are made from your notes and your Git repositories, so leave them out of your backups and delete them whenever you like: the next search builds them again. A search does the same after an update and when a file is damaged, and for your notes after a restore. If a file cannot be used, because the disk is full for example, the search builds the index in memory instead. They hold the words of your notes and Git files, and the files' titles and headings, so they get the store's permissions: whoever can read the store can read them.

Ask in plain English. Small words such as "in" and "the" are left out when a search matches words, but they stay in the text Gemini embeds, so they can still change the match by meaning. A `keyword` or `local` search made only of small words uses them.

`index` and `search` take `--max-usd` and refuse to spend more on embeddings. It defaults to $0.10 for `index` and $0.01 for `search`. TurboPuffer's charges are outside that cap.

Results are JSON. A failure is one line on stderr, with exit code 1.

A note's key starts with its kind: `research`, `feedback`, `idea` or `progress_log`. Its `status` is `draft`, `accepted`, `superseded` or `retired`. A note needs only its kind, unless your own program [requires more](#require-a-project-status-and-date). A search leaves out progress logs and superseded notes unless you ask for that kind or status.

### Settings

The command reads its settings from environment variables. For local word search, set only `MINERVA_DATA_DIR`. The `MINERVA_INGEST_*` settings configure [source processing](#bring-in-source-documents).

| Variable | What it sets |
| --- | --- |
| `MINERVA_DATA_DIR` | The folder that holds `library.sqlite3`. Every command needs it, except `minerva serve --init`, which defaults to `~/Library/Application Support/minerva` on macOS or `${XDG_DATA_HOME:-~/.local/share}/minerva` on Linux and creates the folder with mode `0700`. |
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

One computer keeps the file and serves it over the [Model Context Protocol (MCP)](https://modelcontextprotocol.io). A note you save in one assistant is then searchable in another.

**On Railway**, [deploy the template](https://railway.com/deploy/minerva) to your own account. The [template](railway-template.json) tracks `main` and keeps SQLite on a persistent volume. [Connect ChatGPT, Gemini CLI, Cursor, Claude, Codex or Executor](docs/connect.md) to the same HTTPS `/mcp` address using OAuth 2.1 or a personal token. For Claude Code, `claude plugin install minerva --marketplace mauricedesaxe/minerva` (or `minerva-local` for a local SQLite library) installs the MCP server and shared `skills/minerva/SKILL.md` in one step; `claude mcp add --web minerva https://YOUR-APP/mcp` connects Claude on the web or Desktop to your hosted server. To try a separate local SQLite library in Claude Desktop with no server, open `minerva.mcpb` from the latest GitHub Release.

**On your own computer**, set `MINERVA_DATA_DIR` as in [Start](#start) and install the `serve` extra:

```sh
uv tool install --python 3.12 "minerva[serve] @ git+https://github.com/mauricedesaxe/minerva@v0.7.6"
minerva access add ada
minerva access add research-bot --agent
minerva serve
```

Only this computer can reach `http://127.0.0.1:8000/mcp`. A local client can also start `minerva serve --stdio` without a token. For other computers, use [an encrypted connection](docs/serving.md).

**Every caller can read, save and delete across all workspaces.** `access add` prints a personal token once. Use one per person or agent to distinguish saves by `saved_by`. Shared password sign-ins all use the same name. `access remove NAME` revokes the personal token and OAuth sessions issued through it.

Version 0.7.6 exposes twelve tools: `save`, `read`, `list`, `search`, `versions`, `delete`, `index_status`, and five [ingestion tools](#bring-in-source-documents) (`ingest_save`, `ingest_pending`, `ingest_claim`, `ingest_submit`, `ingest_status`). See the [MCP Registry manifest](server.json) for the container, endpoint and settings, and [Glama metadata](glama.json) for maintainers.

**For a company**, follow the [container guide](docs/company.md) to add teammates and backups, then [practise a restore](docs/company-restore.md).

**Done-for-you setup:** Minerva is source-available under [MITNC-1.0](LICENSE) and free to self-host. If you want a done-for-you deployment, assistant connection (ChatGPT, Gemini, Claude) and custom workflow skills, you can book the [$1,000 one-time setup](https://alexlazar.dev/minerva-setup/) ($0 ongoing fee from us).

## Bring in source documents

A `source` record keeps the document you supply separate from what a model writes about it. Search its Markdown and properties by word as soon as it is saved, without waiting for a model.

<img src="docs/figures/source.svg" width="760" alt="A file says to steep fresh mint for five minutes. Its words are searchable immediately. Optional processing keeps that text first and adds a summary labelled with the model and route.">

In a [checkout of main](#work-on-it), have your MCP client start `uv run --extra serve minerva serve --stdio` with `MINERVA_DATA_DIR` set. Call `ingest_save` with:

```json
{
  "workspace": "teahouse",
  "request_key": "menu-1",
  "title": "Tea menu",
  "data": {
    "provider": "file",
    "external_id": "menu.md",
    "source_revision": "1",
    "body_markdown": "Steep fresh mint for five minutes."
  }
}
```

The key is `file:menu.md`. The provider (`file`, `web`, `notion`, `gdocs` or `obsidian`) identifies the origin. Your client supplies the text; a provider name alone does not fetch it. To save without queuing a job, pass `"enqueue": false` alongside `workspace`.

From the same checkout and data directory:

```sh
uv run minerva search "steep" --collection source --workspace teahouse --mode local
uv run minerva ingest status --workspace teahouse
```

If you want a summary, takeaways or extracted text, choose a route when you save. Processing sends source content to the chosen provider.

- **Subscription (route `b`, default).** Run `uv run minerva ingest process --subscription codex` with a signed-in CLI. `gemini` and `claude` also work. This uses the subscription rather than a metered API.
- **API (route `a`).** Set `"route": "a"` on `ingest_save`. A configured server processes these jobs in the background, or run `uv run minerva ingest process --route a`. The server shares its [daily API budget](docs/serving.md#what-it-costs) with indexing and search.

An MCP client can also check `ingest_status`, list jobs with `ingest_pending`, claim one with `ingest_claim` and return its result with `ingest_submit`. Minerva refuses results for an older version of the source.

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

## Move a library between stores

Export your SQLite library as SQL that Cloudflare D1 can load. To try the round trip without contacting Cloudflare or replacing your library, import it into a new SQLite file:

```sh
minerva export --to-d1-sql library.sql
minerva import --from-sql library.sql --target copy.sqlite3
```

The export includes records, versions, tags and request history. It leaves out the server's credentials, spending and job queue. Protect the SQL like the original file.

Python apps can use the [D1 store](minerva/d1_store.py) with [FTS5 word search](minerva/d1_words.py). The [migrations](deploy/cloudflare/migrations) keep records in `MINERVA_DB` and [caller tokens and spending](minerva/d1_server.py) in a separate `MINERVA_SERVER_DB`. Run `sync_words` after importing records. These are adapters for applications, not a switch that points the CLI or Railway template at D1.

## Back it up

For continuous protection of a SQLite library, copy it somewhere else as you work. `minerva backup` keeps a copy in any storage that speaks S3, and restores it. [Litestream](https://litestream.io) does the copying: it uploads each change within a second or two, and you can go back to any moment of the last 14 days. The first run downloads the pinned Litestream release and checks its hash.

[Backing it up](docs/backup.md) shows how to name your storage, keep the backup running, try a restore, restore for real, and back up from your own program.

## Upgrading from Lazar Library

Starting with 0.7.2, use `minerva` for both the Python import and the command, and `ghcr.io/mauricedesaxe/minerva` for the image. The `lazar_library` import, `lazar-library` command and `ghcr.io/mauricedesaxe/lazar-library` image remain available but are deprecated. `MINERVA_*` settings take precedence over their `LAZAR_LIBRARY_*` equivalents. Backup locations and prefixes are unchanged.

## Work on it

From the root of a checkout, install the locked dependencies and run the checks:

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
