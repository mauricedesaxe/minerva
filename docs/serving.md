# Share the library with other computers and people

The [README](../README.md#share-it-with-other-computers-and-people) shows how to install and start the server. To run it for a company in a container, follow [the company guide](company.md). This page is about reaching it, who may call, what it costs and keeping it running.

## Reach it from another computer

A token travels with each call, so the connection has to be encrypted. Pick one:

- **Tailscale.** Leave the server on 127.0.0.1 and run `tailscale serve --bg --https=8443 8000` beside it, with a port that `tailscale serve status` does not list. Your tailnet then reaches it at `https://COMPUTER.TAILNET.ts.net:8443/mcp`. The certificate puts the name `COMPUTER.TAILNET.ts.net` into public logs for good, so rename the computer in Tailscale first if its name is private.
- **Another VPN that encrypts.** Listen on the computer's address in it, such as `minerva serve --host 10.0.0.5`.
- **A public server.** Leave the server on 127.0.0.1, and put a proxy with an HTTPS certificate in front.

`serve` refuses to listen on any address but this computer's own until someone has a token, or OAuth password sign-in is configured (`MINERVA_PUBLIC_URL` or `RAILWAY_PUBLIC_DOMAIN`, together with `MINERVA_OAUTH_PASSWORD`).

Then give the address and the token to your MCP client. Many read a file like this:

```json
{
  "mcpServers": {
    "library": {
      "type": "http",
      "url": "https://COMPUTER.TAILNET.ts.net:8443/mcp",
      "headers": { "Authorization": "Bearer TOKEN" }
    }
  }
}
```

The server has twelve tools: `save`, `delete`, `read`, `list`, `search`, `versions`, `index_status`, `ingest_save`, `ingest_pending`, `ingest_claim`, `ingest_submit` and `ingest_status`. `GET /health` answers `{"status": "ok"}` without a token, and says nothing else.

`save` and `delete` take a `workspace`, `shared` by default unless its collection needs one named, as [captures](captures.md) do. `read`, `versions` and `list` take one to say which workspace to read, and `search` takes a list of `workspaces`. Each result names its record's workspace, and each Git result the workspaces its project names, or none when every search reads it. [Workspaces](../README.md#workspaces) do not limit access yet: every token reaches every workspace.

A deleted record leaves `read`, `list`, `search` and the index, and its key cannot be saved again in that workspace. Its versions are kept, so `read` with a `version` still shows each. The delete's answer is the record one version later, with `deleted_at`. `delete` takes an `expected_version` as `save` does, and a collection that guards every save needs it.

A program on the same computer can start the server itself with `minerva serve --stdio`. That way needs no token, because whoever can start it can already read the file. Its saves are recorded under `local`, like the command's.

## Who may call

- **Each save and delete names who made it** in `saved_by`. Fixed `lzl_...` tokens and OAuth sign-ins made with a personal `lzl_...` token record that caller's name, and no one using one can save or delete under another name. OAuth sign-ins made with the shared `MINERVA_OAUTH_PASSWORD` all record `MINERVA_OAUTH_OWNER` (`owner` by default); for a team where each person needs their own `saved_by`, give each person a `lzl_...` token instead of sharing `MINERVA_OAUTH_PASSWORD`. `author` is still yours to fill in, for whoever wrote the content.
- **Request keys are your own.** The same key from two people is two saves, or two deletes.
- **`access remove NAME` takes hold at the next call.** The name is never given out again, so old saves keep meaning the same person. Both their fixed token and any OAuth tokens stop working immediately.
- **`access add NAME --new-token`** replaces the token of the same person or agent, and stops both the old fixed token and any OAuth access or refresh tokens minted from it.
- **OAuth settings** (optional): set `MINERVA_PUBLIC_URL` (or deploy on Railway, which provides `RAILWAY_PUBLIC_DOMAIN`) to enable OAuth 2.1 discovery, Dynamic Client Registration, PKCE, and `/oauth/login`. Set `MINERVA_OAUTH_PASSWORD` (at least 12 characters) to allow password sign-in under `MINERVA_OAUTH_OWNER` (`owner` by default). Rotating `MINERVA_OAUTH_PASSWORD` immediately invalidates every OAuth token minted under the old password.

Who may call is kept in `library.server.sqlite3`, beside the store and outside its backup. So restoring old notes never lets a removed person back in. Do not copy that file back from an old copy of the folder. If you lose it, nobody can call until you add them again: use `--new-token` for a name that has saved before, and do not add anyone you had removed.

## What it costs

Your keys stay on the server, and callers never see them. With both accounts [set up](../README.md#settings), the server indexes new saves by itself within seconds, and `search` matches meaning unless the caller picks another `mode`. Without them, `search` matches words. With only TurboPuffer set up, `keyword` searches an index that somebody else fills.

`--max-usd-per-day` holds what the server pays model APIs in one day (UTC), for indexing, semantic searches and Route A ingestion enrichment together. It is $1.00 by default. A tenth is kept for searches. Each request is counted just before it is sent, and taken off again if the API refuses it. When it is used up, new saves wait for the next day, Route A ingestion jobs pause as `over_cap` until budget is available, a search by meaning says so, and searches by word go on. TurboPuffer's charges and your own `index` runs are outside that limit.

## Git files on a server

If you [declare Git projects](../README.md#add-your-own-kinds-and-collections), the server reads them from its own clones, so clone each one into the `root` folder first. A bare clone is enough:

```sh
git clone --bare https://github.com/example/teahouse ~/projects/teahouse
```

- With a bare clone, set the project's `ref` to `refs/heads/main`. In a normal clone, use `refs/remotes/origin/main`.
- The server fetches that one branch every five minutes. `--fetch-minutes` changes it, and 0 turns it off. It never moves a branch you have checked out.
- A result from Git names the commit that was searched and when it was last fetched. If a fetch fails, the time stays at the last one that worked, and `fetch_failed_at` says so.

The server uses your own Git sign-in, and never asks for a password.

## Your own kinds, collections and apps

A program that [adds its own](../README.md#add-your-own-kinds-and-collections) has `serve` and `access` too, with its kinds and collections in the tools. To run the server inside your own web app, serve `minerva.serving.server.create_app`.

## Keep the server running

Any service manager can. With systemd, put your variables in `~/.config/minerva.env`, one `NAME=value` per line, and run `chmod 600` on it. Then save this as `~/.config/systemd/user/minerva.service`:

```ini
[Service]
EnvironmentFile=%h/.config/minerva.env
ExecStart=%h/.local/bin/minerva serve
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```sh
systemctl --user enable --now minerva
loginctl enable-linger
```

Run one server for each store. You can go on using the command on that computer while it runs. Stop the server before a restore.
