# Minerva Local (SQLite stdio MCP)

Run a private local [Minerva](https://github.com/mauricedesaxe/minerva) SQLite library directly inside Claude Code over stdio MCP using `uvx` and `minerva serve --stdio --init`, plus the `minerva` agent skill.

## Requirements

- [uv](https://docs.astral.sh/uv/) (which manages Python 3.12 and dependencies automatically)

## Install

```sh
claude plugin install minerva-local --marketplace mauricedesaxe/minerva
```

Your notes are stored in `${CLAUDE_PLUGIN_DATA}/library/library.sqlite3` and persist across plugin updates. Word search works immediately with no external accounts.

## License

Source-available under [MITNC-1.0](../../LICENSE).
