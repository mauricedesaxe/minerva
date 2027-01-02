# Deploy Minerva on Railway and connect any assistant

Run your own private Minerva library in your own Railway account, then connect whichever AI assistant you already use. Your notes stay in a single SQLite file on your volume, word search works immediately with no extra accounts, and you pay Railway directly (we charge nothing monthly).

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

**Claude on the web, desktop, or mobile:**

1. Open **Settings → Connectors** and click **Add custom connector**.
2. Enter `Minerva` and paste `https://YOUR-APP.up.railway.app/mcp`.
3. Click **Connect**. When Minerva's sign-in page opens, enter your `MINERVA_OAUTH_PASSWORD` and click **Approve and connect**.

**Claude Code (terminal):**

```sh
claude mcp add --scope user --transport http minerva https://YOUR-APP.up.railway.app/mcp
```

Or pass `--header 'Authorization: Bearer lzl_...'` if you prefer a fixed token.

### Codex

With a fixed Bearer token (`railway ssh -- minerva access add YOUR_NAME`, exported as `MINERVA_TOKEN`):

```sh
codex mcp add minerva --url https://YOUR-APP.up.railway.app/mcp --bearer-token-env-var MINERVA_TOKEN
```

## 3. Rotating your password or adding teammates

- **Rotate the sign-in password:** Change `MINERVA_OAUTH_PASSWORD` in Railway **Variables**. Every OAuth token issued under the old password stops working immediately.
- **Give each teammate their own identity:** Run `railway ssh -- minerva access add ada` to mint a personal `lzl_...` token. Teammates can either paste that token into Minerva's OAuth sign-in page or use it as a `Bearer` header. Removing them with `railway ssh -- minerva access remove ada` revokes both their fixed token and any OAuth tokens immediately.
