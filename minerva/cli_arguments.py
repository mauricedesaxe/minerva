"""The `minerva` command line: each verb and the flags it takes. `cli` checks and runs them."""

import argparse


def parser() -> argparse.ArgumentParser:
    """Names the flags only. A flag that was not given stays out, so each verb's model holds the
    defaults and the checks."""
    command = argparse.ArgumentParser(
        prog="minerva",
        description="Keep versioned records and search them by word or by meaning.",
    )
    verbs = command.add_subparsers(dest="command", required=True)

    def verb(name: str, about: str) -> argparse.ArgumentParser:
        return verbs.add_parser(name, help=about, argument_default=argparse.SUPPRESS)

    put = verb("put", "save the JSON record on stdin")
    _ = put.add_argument(
        "--request-key", required=True, help="a repeat with the same key and record changes nothing"
    )
    _ = put.add_argument("--expected-version", help="the version this replaces; 0 for a new record")
    _ = put.add_argument(
        "--workspace",
        help="where it lives; shared by default, unless its collection needs one named",
    )

    read = verb("get", "read one record")
    _ = read.add_argument("collection")
    _ = read.add_argument("key")
    _ = read.add_argument("--version", help="an earlier version")
    _ = read.add_argument("--workspace", help="by default whichever one holds the key")

    removing = verb("delete", "delete one record; its versions are kept")
    _ = removing.add_argument("collection")
    _ = removing.add_argument("key")
    _ = removing.add_argument(
        "--request-key", required=True, help="a repeat with the same key changes nothing"
    )
    _ = removing.add_argument("--expected-version", help="the version you read")
    _ = removing.add_argument(
        "--workspace",
        help="where it lives; shared by default, unless its collection needs one named",
    )

    listing = verb("list", "page through a collection by key")
    _ = listing.add_argument("collection")
    _ = listing.add_argument("--tag", action="append", help="repeat it to need every tag")
    _ = listing.add_argument("--after", help="the `next` key of the page before")
    _ = listing.add_argument("--after-workspace", help="the `next_workspace` of the page before")
    _ = listing.add_argument("--limit")
    _ = listing.add_argument("--descending", action="store_true")
    _ = listing.add_argument("--workspace", help="only this one; every workspace by default")
    _add_days(listing)

    find = verb("search", "find records and Git files")
    _ = find.add_argument("query")
    _ = find.add_argument(
        "--mode", help="semantic (the default, paid), keyword, or local, which needs no account"
    )
    _ = find.add_argument("--top-k")
    _ = find.add_argument("--max-usd", help="refuse a query that would cost more")
    for name in ("collection", "project", "kind", "status", "tag", "author"):
        _ = find.add_argument(f"--{name}")
    _add_workspaces(find, "search only these; every one by default")
    _add_days(find)

    index = verb("index", "send what changed to the search index")
    _ = index.add_argument("--max-usd", help="stop before the run would cost more")
    _ = index.add_argument(
        "--rebuild", action="store_true", help="send every record again, as after a restore"
    )
    _add_workspaces(index, "only their records, and the Git projects declared for them")
    _add_backup(verbs.add_parser("backup", help="copy the store to S3 storage, and restore it"))
    _add_export(verb("export", "export the store as D1-safe portable SQL"))
    _add_import(verb("import", "import portable SQL into a SQLite store"))
    _add_serve(verb("serve", "share the store over MCP with other computers, people and agents"))
    _add_access(verbs.add_parser("access", help="say who may call the server"))
    _add_note(verbs.add_parser("note", help="move a record to another workspace"))
    _add_ingest(verbs.add_parser("ingest", help="manage source ingestion jobs and processing"))
    return command


def _add_export(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument(
        "--to-d1-sql",
        required=True,
        help="file to write; ends with .gz or pass --gzip for gzip compression",
    )
    _ = parser.add_argument("--gzip", action="store_true", help="compress the SQL with gzip")
    _ = parser.add_argument(
        "--replace", action="store_true", help="overwrite an existing output file"
    )


def _add_import(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument(
        "--from-sql", required=True, help="plain or gzipped portable SQL file to import"
    )
    _ = parser.add_argument(
        "--target", help="the SQLite file to write; the store itself by default"
    )
    _ = parser.add_argument(
        "--replace", action="store_true", help="move what stands at the target aside"
    )


def _add_workspaces(parser: argparse.ArgumentParser, about: str) -> None:
    _ = parser.add_argument(
        "--workspace", dest="workspaces", action="append", help=f"repeat it for more; {about}"
    )


def _add_note(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)
    moving = operations.add_parser(
        "move",
        help="move a record and its versions to another workspace",
        argument_default=argparse.SUPPRESS,
    )
    moving.set_defaults(command="note move")
    _ = moving.add_argument("collection")
    _ = moving.add_argument("key")
    _ = moving.add_argument("--from", dest="source", required=True, help="the workspace it is in")
    _ = moving.add_argument("--to", dest="target", required=True, help="the workspace it goes to")
    _ = moving.add_argument(
        "--request-key", help="a repeat with the same key changes nothing; one is made by default"
    )


def _add_serve(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--host", help="the address to listen on; 127.0.0.1 by default")
    _ = parser.add_argument("--port", help="8000 by default")
    _ = parser.add_argument(
        "--stdio", action="store_true", help="talk to the one program that started it"
    )
    _ = parser.add_argument(
        "--init",
        action="store_true",
        help="create MINERVA_DATA_DIR (mode 0700) if missing, or use the OS default folder when unset",
    )
    _ = parser.add_argument(
        "--max-usd-per-day", help="the most it may pay Gemini in a day (UTC); 1.00 by default"
    )
    _ = parser.add_argument(
        "--fetch-minutes", help="how often it fetches the Git clones; 5 by default, 0 for never"
    )


def _add_access(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)

    def operation(name: str, about: str) -> argparse.ArgumentParser:
        added = operations.add_parser(name, help=about, argument_default=argparse.SUPPRESS)
        added.set_defaults(command=f"access {name}")
        return added

    adding = operation("add", "give a person or an agent a token, shown once")
    _ = adding.add_argument("name", help="lowercase, such as ada or ada.laptop")
    _ = adding.add_argument("--agent", action="store_true", help="it is an agent, not a person")
    _ = adding.add_argument(
        "--new-token", action="store_true", help="replace the token of the same person or agent"
    )
    _ = operation("list", "show everyone who was given a token")
    removing = operation("remove", "refuse someone from their next call on, for good")
    _ = removing.add_argument("name")


def _add_backup(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)

    def operation(name: str, about: str) -> argparse.ArgumentParser:
        added = operations.add_parser(name, help=about, argument_default=argparse.SUPPRESS)
        added.set_defaults(operation=name)
        return added

    running = operations.add_parser("run", help="replicate in the foreground until stopped")
    running.set_defaults(command="backup run")
    _ = operation("status", "report the last upload; exit 1 when it is late")
    _ = operation("install", "keep replicating in the background, on macOS only")
    _ = operation("uninstall", "stop the background job and delete the storage key it used")
    restoring = operation("restore", "rebuild the store, or another file, from its backup")
    _ = restoring.add_argument("--target", help="the file to write; the store itself by default")
    _ = restoring.add_argument("--at", help="a moment to go back to, as 2026-01-31T09:00:00Z")
    _ = restoring.add_argument("--path", help="an earlier replica path in the bucket")
    _ = restoring.add_argument("--key", help="a gzip copy of a store in the bucket")
    _ = restoring.add_argument("--file", help="a gzip copy of a store on this computer")
    _ = restoring.add_argument(
        "--replace", action="store_true", help="move what stands at the target aside"
    )


def _add_days(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--since", help="from this day on, as 2026-01-31")
    _ = parser.add_argument("--until", help="up to the day before this one")


def _add_ingest(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(metavar="operation", required=True)

    def operation(name: str, about: str) -> argparse.ArgumentParser:
        added = operations.add_parser(name, help=about, argument_default=argparse.SUPPRESS)
        added.set_defaults(command=f"ingest {name}")
        return added

    status = operation("status", "show ingestion job counts, recent jobs and API spend")
    _ = status.add_argument("--workspace", help="only jobs in this workspace")

    proc = operation(
        "process",
        "process pending ingestion jobs via a subscription CLI (Route B) or API (Route A)",
    )
    _ = proc.add_argument(
        "--subscription",
        choices=("codex", "gemini", "claude"),
        help="Route B subscription CLI to use at $0 API LLM spend (never a local model)",
    )
    _ = proc.add_argument(
        "--route",
        choices=("a", "b"),
        help="processing route: `a` for metered API or `b` for subscription CLI",
    )
    _ = proc.add_argument("--workspace", help="only jobs in this workspace")
    _ = proc.add_argument("--limit", help="maximum number of jobs to process in one run")
    _ = proc.add_argument(
        "--max-usd-per-day", help="daily API spending cap in USD for Route A; 1.00 by default"
    )
    _ = proc.add_argument("--model", help="override the Route A model name")
    _ = proc.add_argument("--api-url", help="override the OpenAI-compatible Route A base URL")
