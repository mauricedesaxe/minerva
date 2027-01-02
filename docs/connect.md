# Deploy Minerva on Railway and connect any assistant

Run your own private Minerva library in your own Railway account, then connect whichever AI assistant you already use. Your notes stay in a single SQLite file on your volume, word search works immediately with no extra accounts, and you pay Railway directly (we charge nothing monthly).

Minerva is source-available under [MITNC-1.0](../LICENSE) and free to self-host. If you want a done-for-you deployment, assistant connection (ChatGPT, Gemini, Claude) and custom workflow skills instead, you can book the [$1,000 one-time setup](https://alexlazar.dev/minerva-setup/) ($0 ongoing fee from us).

## 1. Deploy Minerva to Railway

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/deploy/minerva)

Click **Deploy on Railway** above (configured from [`railway-template.json`](../railway-template.json)) to deploy Minerva in your own Railway account. The template configures:

- A persistent volume mounted at `/data` for `library.sqlite3`
- `RAILWAY_RUN_UID=0` (required because Railway mounts persistent volumes owned by root)
- `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=60` and `PORT=8000`
- An automatic public HTTPS address (`RAILWAY_PUBLIC_DOMAIN`)
- An auto-generated sign-in password (`MINERVA_OAUTH_PASSWORD=${{secret(32)}}`, at least 12 characters) and optional `MINERVA_OAUTH_OWNER` (`owner` by default)

Nothing else is required. Word search works out of the box.

Optional variables you can add now or later:

- **Search by meaning:** `MINERVA_NAMESPACE`, `GEMINI_API_KEY`, `TURBOPUFFER_API_KEY`, `TURBOPUFFER_REGION` (e.g. `gcp-us-central1`)
- **Automatic Litestream backups to S3 or Cloudflare R2:** `S3_BUCKET`, `S3_ENDPOINT`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`

Once the deploy is healthy, open your Railway service and copy two values:

1. Your public URL with `/mcp` at the end, such as `https://YOUR-APP.up.railway.app/mcp`
2. Your `MINERVA_OAUTH_PASSWORD` from the **Variables** tab

## 2. Connect your assistant

Pick whichever assistant you use. Every assistant connects to the same `/mcp` URL and shares the same library.

### ChatGPT

1. In ChatGPT on the web, open **Settings → Connectors → Advanced** and turn on **Developer Mode**.
2. Go to **Settings → Connectors** and click **Create**.
3. Give the connector a name (for example `Minerva`) and paste your URL: `https://YOUR-APP.up.railway.app/mcp`.
4. Leave authentication on **OAuth**, acknowledge the prompt, and click **Create**.
5. When Minerva's sign-in page opens, enter your `MINERVA_OAUTH_PASSWORD` and click **Approve and connect**.
6. In a new chat, enable the Minerva connector and ask: *"Save a note in Minerva that the kitchen now stocks mint tea, then search for it."*

### Gemini (Gemini CLI)

Add Minerva to `~/.gemini/settings.json` (use `httpUrl` for Streamable HTTP):

```json
{
  "mcpServers": {
    "minerva": {
      "httpUrl": "https://YOUR-APP.up.railway.app/mcp",
      "oauth": {
        "enabled": true
      }
    }
  }
}
```

Start `gemini`, run `/mcp auth minerva`, sign in with your `MINERVA_OAUTH_PASSWORD`, and run `/mcp` to confirm it is connected. Then ask Gemini to save a note and search for it.

### Cursor

Add Minerva to `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "minerva": {
      "url": "https://YOUR-APP.up.railway.app/mcp"
    }
  }
}
```

Restart Cursor (or reload MCP servers in **Settings → MCP**). Cursor opens the Minerva sign-in page in your browser; enter `MINERVA_OAUTH_PASSWORD` and click **Approve and connect**.

To connect with a fixed Bearer token instead of OAuth, create one with `railway ssh -- minerva access add YOUR_NAME` and pass `"headers": { "Authorization": "Bearer lzl_..." }`.

### Claude

**Claude Code (one-step plugin + skill):**

```sh
claude plugin install minerva --marketplace mauricedesaxe/minerva
```

Claude Code prompts for your hosted `/mcp` URL (`https://YOUR-APP.up.railway.app/mcp`), installs the `minerva` skill alongside the MCP server, and signs in over OAuth 2.1. To try a private local SQLite library with no server or account, install `minerva-local` from the same marketplace (`claude plugin install minerva-local --marketplace mauricedesaxe/minerva`).

**Claude on the web, desktop, or mobile (hosted OAuth):**

1. Open **Settings → Connectors** and click **Add custom connector**.
2. Enter `Minerva` and paste `https://YOUR-APP.up.railway.app/mcp`.
3. Click **Connect**. When Minerva's sign-in page opens, enter your `MINERVA_OAUTH_PASSWORD` and click **Approve and connect**.

Or register the same connector from your terminal (syncs to claude.ai and Claude Desktop on paid plans):

```sh
claude mcp add --web minerva https://YOUR-APP.up.railway.app/mcp
```

**Claude Desktop (one-click local SQLite bundle):**

Download `minerva.mcpb` from the latest [GitHub Release](https://github.com/mauricedesaxe/minerva/releases) and open it in Claude Desktop. Leave the library folder blank to use the OS default (`~/Library/Application Support/minerva` on macOS, `~/.local/share/minerva` on Linux, created automatically with owner-only permissions) or pick a folder of your own, and optionally add Gemini/TurboPuffer keys stored in your OS keychain for semantic search.

**Claude Code (MCP server only, without the plugin):**

```sh
claude mcp add --scope user --transport http minerva https://YOUR-APP.up.railway.app/mcp
```

Or pass `--header 'Authorization: Bearer lzl_...'` if you prefer a fixed token.

### Codex

With a fixed Bearer token (`railway ssh -- minerva access add YOUR_NAME`, exported as `MINERVA_TOKEN`):

```sh
codex mcp add minerva --url https://YOUR-APP.up.railway.app/mcp --bearer-token-env-var MINERVA_TOKEN
```

### Executor

[Executor](https://executor.sh) makes Minerva an app that every agent connected to your Executor can use, with no token file on each computer.

1. In Executor, click **Add app → From an MCP server**.
2. Enter `Minerva` as the app name and `https://YOUR-APP.up.railway.app/mcp` as the MCP server URL, then click **Add app**.
3. On the app's **Accounts** tab, click **Connect new account**, then **Connect Minerva**.
4. When Minerva's sign-in page opens, enter your `MINERVA_OAUTH_PASSWORD`, or a personal `lzl_...` token so saves carry your own name, and click **Approve and connect**. The account shows **Working**, and the app lists Minerva's twelve tools: `save`, `read`, `list`, `search`, `versions`, `delete`, `index_status`, and the five ingestion tools `ingest_save`, `ingest_pending`, `ingest_claim`, `ingest_submit` and `ingest_status`.

Agents then call Minerva from `executor execute`. Each call names the Executor account it goes through; `executor search minerva` prints each tool's input with your account's `accountId`:

```js
const accountId = "ACCOUNT_ID" // acc_..., as executor search minerva prints it
await tools.minerva.save({ accountId, input: { collection: "note", key: "idea:mint-tea", title: "Mint tea", text: "The kitchen now stocks mint tea.", data: { kind: "idea" }, request_key: "mint-tea-1" } })
return await tools.minerva.search({ accountId, input: { query: "mint tea" } })
```

Executor asks you before every `delete`, and runs `save`, `search`, the ingestion tools and the rest without asking. The rule it writes into the app asks only before tools the server marks as destructive (`destructiveHint`), and in Minerva only `delete` is. Every save is a new version, so nothing an agent saves is lost. To change the rule, edit it in the app's `index.ts`.

Executor does not yet carry a server's own icon into an app made this way, so the tile starts blank. To show Minerva's icon, add it to the app once:

```sh
executor apps list                      # note the id of the Minerva app
executor apps source --app APP_ID --out minerva-app
```

In `minerva-app/index.ts`, add this `icons` line as the first field inside `defineApp({`, before `user:`:

```ts
defineApp({
  icons: [{ src: "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoPSI2NCIgaGVpZ2h0PSI2NCIgdmlld0JveD0iMCAwIDY0IDY0Ij4KICA8cmVjdCB3aWR0aD0iNjQiIGhlaWdodD0iNjQiIHJ4PSIxNCIgZmlsbD0iI0ZDRjdFRSIvPgogIDxwYXRoIGZpbGw9IiMxRDFFMjAiIGZpbGwtcnVsZT0iZXZlbm9kZCIgZD0iCiAgICBNMTIuNSAxMiBMMjggMTguMjUgMzIgMjUuNSAzNiAxOC4yNSA1MS41IDEyCiAgICBMNDkuNSAxOC4yNSA1MS4yNSAyNy41IFY1MS43NSBIMzkuNzUgVjM5IEwzMiA0Ni41CiAgICBMMjQuMjUgMzkgVjUxLjc1IEgxMi43NSBWMjcuNSBMMTQuNSAxOC4yNSBaCiAgICBNMTkuMTI1IDI5LjI1IGE0LjM3NSA0LjM3NSAwIDEgMCA4Ljc1IDAgYTQuMzc1IDQuMzc1IDAgMSAwIC04Ljc1IDAgWgogICAgTTM2LjEyNSAyOS4yNSBhNC4zNzUgNC4zNzUgMCAxIDAgOC43NSAwIGE0LjM3NSA0LjM3NSAwIDEgMCAtOC43NSAwIFoiLz4KPC9zdmc+Cg==", mimeType: "image/svg+xml" }],
  user: // ...everything from here on stays as it was
```

Then deploy it:

```sh
executor apps deploy --app APP_ID --files minerva-app --message "Show Minerva's icon"
```

Which addresses Executor reaches:

- **Plain `http://` works only for `127.0.0.1`**, a Minerva on the computer that runs Executor. Every other address needs HTTPS, because Executor sends tokens over nothing else.
- **Minerva's sign-in needs HTTPS too**, for any address but localhost: it refuses a plain `http://` `MINERVA_PUBLIC_URL` elsewhere.
- **A private-network or tailnet address**, such as `https://COMPUTER.TAILNET.ts.net:8443`, is refused by an Executor on your own computer until its origin is in both `EXECUTOR_APPS_ALLOW_PRIVATE_ORIGINS` and `EXECUTOR_URL_ALLOW_HTTP_ORIGINS`. Each takes a JSON array of exact origins, with no path or trailing slash:

  ```sh
  executor service set env EXECUTOR_APPS_ALLOW_PRIVATE_ORIGINS '["https://COMPUTER.TAILNET.ts.net:8443"]'
  executor service set env EXECUTOR_URL_ALLOW_HTTP_ORIGINS '["https://COMPUTER.TAILNET.ts.net:8443"]'
  ```

  Each command stops Executor; `executor service start` starts it again with both settings.

## 3. Rotating your password or adding teammates

- **Rotate the sign-in password:** Change `MINERVA_OAUTH_PASSWORD` in Railway **Variables**. Every OAuth token issued under the old password stops working immediately.
- **Give each teammate their own identity:** Run `railway ssh -- minerva access add ada` to mint a personal `lzl_...` token. Teammates can either paste that token into Minerva's OAuth sign-in page or use it as a `Bearer` header. Removing them with `railway ssh -- minerva access remove ada` revokes both their fixed token and any OAuth tokens immediately.
