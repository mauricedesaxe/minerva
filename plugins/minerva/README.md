# Minerva (Hosted HTTP MCP)

Connect Claude Code to your self-hosted [Minerva](https://github.com/mauricedesaxe/minerva) library over Streamable HTTP MCP with OAuth 2.1 sign-in, plus the `minerva` skill for searching notes and sources before new research and saving safely with `expected_version` and `request_key`.

## Install

```sh
claude plugin install minerva --marketplace mauricedesaxe/minerva
```

When prompted for **Minerva MCP URL**, enter your server's `/mcp` endpoint (for example `https://your-app.up.railway.app/mcp`), then sign in through Minerva's OAuth 2.1 browser flow.

For a zero-account local SQLite library instead, install `minerva-local` from the same marketplace.

## License

Source-available under [MITNC-1.0](../../LICENSE).
