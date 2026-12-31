# Run Lazar Library for your company

One server keeps one library, and everyone's coding agents save to it and search it. This guide takes you from an empty server to a library your team uses, with a backup you have restored once.

You need a server with [Docker](https://docs.docker.com/engine/install/) and its Compose plugin, a private bucket in any storage that speaks S3, and about half an hour. To run it on Railway instead, read [the limits](#know-the-limits) and then go to [Railway](#railway).

## Know the limits

- **Everyone with a token reads everything**, and can save to every collection. There are no permissions. A group with private notes, such as HR, [runs a server of its own](#a-group-with-private-notes).
- **If the disk is lost, the last few seconds of saves can be lost with it.** The backup uploads each save a second or two after it is made. A restart on the same disk loses nothing. An ordinary stop also uploads what is left, if the storage answers. Only [looking in the backup](#lose-the-server-and-bring-it-back) proves that it did, so look before you delete a disk.
- **There is one server, and no other takes over if it fails.** You bring the library back from the backup, by hand. Never run two servers on one library.
- **A backup goes back 14 days**, and holds the notes only. Tokens are never in it, so after losing the disk you give everyone a new one.
- **Claude in a browser or on a phone cannot connect yet.** Agents on people's computers can.

## Set up the server

Make a folder for the server's files:

```sh setup
mkdir -p ~/company-library
cd ~/company-library
```

Run every later command in that folder. Save this in it as `compose.yaml`:

```yaml compose.yaml
services:
  library:
    image: ghcr.io/mauricedesaxe/lazar-library:0.6.0
    restart: unless-stopped
    stop_grace_period: 1m
    env_file: library.env
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - data:/data

volumes:
  data:
```

Make a private bucket, and a key that may list, read, write and delete in that bucket only. Save its details as `library.env`, with your own values. [This table](backup.md#name-your-storage) has the address and region for Cloudflare R2, AWS, Backblaze and others. For AWS, leave `S3_ENDPOINT` out.

```sh library.env
S3_BUCKET=company-library
S3_ENDPOINT=https://ACCOUNT_ID.r2.cloudflarestorage.com
S3_REGION=auto
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
```

That file holds keys, so let nobody else read it. Then add the first person and start:

```sh setup
chmod 600 library.env
docker compose run --rm library lazar-library access add ada
docker compose up --detach --wait
```

The second command prints Ada's token once. Send it to Ada the way you send passwords.

Check that the server answers and that the backup runs:

```sh setup
curl http://127.0.0.1:8000/health
docker compose exec library wait-for-backup
```

The first says `{"status":"ok"}`. The second waits for the first upload, for up to two minutes, and names it. If it fails, it says why. The library works meanwhile, but has no backup.

Save the list of who has a token. It holds names and no tokens, and you need it to give out new tokens if the disk is lost. This replaces an earlier list only if the new one is complete:

```sh setup
docker compose exec -T library lazar-library access list > people.new && mv people.new people.json
```

Only this server can reach the library so far. [Let your team reach it](#let-your-team-reach-it) next.

### Where the data lives

Everything is in the Docker volume `data`, which the container sees as `/data`:

| Path | What it is | In the backup |
| --- | --- | --- |
| `/data/library.sqlite3` | The notes, with every earlier version | Yes |
| `/data/library.server.sqlite3` | Who may call, as hashes of their tokens, and what was spent today | No. If you lose it, give out new tokens |
| `/data/library.sqlite3.words`, `/data/library.sqlite3.git-words` | Word indexes | No. The next search builds them again |
| `/data/backup` | Litestream, and a config that holds the storage key | No. It is made at each start |
| `/data/git` | Clones of your repositories, if you [search Git files](#search-your-teams-git-files) | No. Clone them again |

Updating or removing the container keeps the volume. `docker compose down --volumes` deletes it, and all of this with it.

Keep a copy of `compose.yaml`, `library.env` and `people.json` away from this server, where your company keeps its secrets, and `library.py` too if you [search Git files](#search-your-teams-git-files). With those files and the bucket, you can bring the library back on any server.

### Search by meaning

Search by word works with no account. To search by meaning too, add a [Gemini key and a TurboPuffer account](../README.md#what-you-need) to `library.env`, then run `docker compose up --detach --wait`:

```sh
LAZAR_LIBRARY_NAMESPACE=company-library
GEMINI_API_KEY=...
TURBOPUFFER_API_KEY=...
TURBOPUFFER_REGION=gcp-us-central1
```

The server then sends the text of notes, Git files and searches to both services. It spends at most $1.00 a day on Gemini. To change that, add `command: lazar-library-server --max-usd-per-day 5` under `library:` in `compose.yaml`. TurboPuffer's charges are outside that limit.

## Let your team reach it

A token travels with every call, so the way in has to be encrypted. Pick one.

### Tailscale

[Install Tailscale](https://tailscale.com/download) on the server and on each person's computer. On the server, look at what it serves already:

```sh
tailscale serve status
```

The next command gets an HTTPS certificate, and its name, `SERVER.TAILNET.ts.net`, goes into public logs that nothing is ever removed from. The library itself stays private. If the server's name says something you want kept private, rename the server in Tailscale first.

Then serve the library on a port that is not in that list, such as 8443:

```sh tailscale
sudo tailscale serve --bg --https=8443 8000
```

It prints the library's address, such as `https://SERVER.TAILNET.ts.net:8443`. The first time, it may print a link to turn on HTTPS for your tailnet. Everyone in your tailnet can reach that address, and only a token lets them in. This turns off that port and nothing else:

```sh tailscale-off
sudo tailscale serve --https=8443 off
```

### Another VPN

This suits a VPN that encrypts, such as WireGuard. In `compose.yaml`, put the server's own address in the VPN in place of `127.0.0.1`:

```yaml
    ports:
      - "10.0.0.5:8000:8000"
```

After a restart, Docker may start before the VPN has that address, and the library then stays down. This lets it start anyway:

```sh
echo 'net.ipv4.ip_nonlocal_bind = 1' | sudo tee /etc/sysctl.d/90-library.conf
sudo sysctl --system
docker compose up --detach --wait
```

The library's address is then `http://10.0.0.5:8000`. Leave out the address and Docker opens the port to the whole internet, past most firewalls.

### A rented server with HTTPS

This puts the library on the public internet, where only tokens keep people out. Point a domain name at the server, and open ports 80 and 443 in its firewall. Save this beside `compose.yaml` as `compose.override.yaml`, with your own domain:

```yaml compose.override.yaml
services:
  caddy:
    image: caddy:2.11.9
    restart: unless-stopped
    command: caddy reverse-proxy --from library.example.com --to library:8000
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - caddy:/data

volumes:
  caddy:
```

```sh
docker compose up --detach --wait
```

[Caddy](https://caddyserver.com) gets a certificate and renews it by itself. The library's address is `https://library.example.com`.

## Connect an agent

Each person needs the library's address, with `/mcp` at its end, and their own token. Keep the token in an environment variable, for example by adding this line to `~/.zshrc` or `~/.bashrc`:

```sh
export LIBRARY_TOKEN=lzl_...
```

**Claude Code.** Run this once, in a new terminal:

```sh
claude mcp add --scope user --transport http library https://SERVER.TAILNET.ts.net:8443/mcp \
  --header 'Authorization: Bearer ${LIBRARY_TOKEN}'
```

**Codex.** Run this once:

```sh
codex mcp add library --url https://SERVER.TAILNET.ts.net:8443/mcp --bearer-token-env-var LIBRARY_TOKEN
```

**Cursor.** Put this in `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "library": {
      "url": "https://SERVER.TAILNET.ts.net:8443/mcp",
      "headers": { "Authorization": "Bearer ${env:LIBRARY_TOKEN}" }
    }
  }
}
```

If Cursor was opened from the dock or a menu, it may not see the variable. Then put the token itself in the file.

Ask the agent: "Save a note in the library that the kitchen now stocks mint tea, then search for it." An agent uses the library more if its instructions, such as `AGENTS.md`, say when to search it and what to save.

## Add and remove people

Give each person, and each agent that works alone, a name and token of its own. Every save records the name.

```sh people
docker compose exec library lazar-library access add grace
docker compose exec library lazar-library access add research-bot --agent
```

If someone loses a token, replace it. The old one stops at once:

```sh people
docker compose exec library lazar-library access add grace --new-token
```

When someone leaves, remove them. Their next call is refused, and what they saved stays:

```sh people
docker compose exec library lazar-library access remove grace
```

A removed name is never given out again. After each change, save the list of everyone again, and replace the copy you keep away from this server:

```sh people
docker compose exec -T library lazar-library access list > people.new && mv people.new people.json
```

### A group with private notes

Give the group a server that shares nothing with the first. On the same machine, make a second folder, such as `~/hr-library`, and follow [the setup](#set-up-the-server) again there, with:

- another port on the left in `compose.yaml`, such as `"127.0.0.1:8001:8000"`
- a bucket and a key of its own in `library.env`, so that neither group's key reads the other's backup
- a `LAZAR_LIBRARY_NAMESPACE` of its own, if you search by meaning
- tokens only for the people in that group

The second folder's name gives it a data volume of its own. With Tailscale, serve it on a port of its own: `sudo tailscale serve --bg --https=8444 8001`. Whoever administers the machine can read both.

## Search your team's Git files

A search can also cover Markdown files in your repositories, such as decisions or handbooks. The server keeps clones that only it reads, and fetches your branch into them every five minutes. It never writes to your repositories.

Name the repositories and folders in a small program. Save it as `library.py`, with your own names:

```python library.py
#!/usr/bin/env python3
from pathlib import Path

from lazar_library.cli import main
from lazar_library.git_files import GitHome, GitPaths, GitProject
from lazar_library.library import Library
from lazar_library.metadata import GitKind

LIBRARY = Library(
    git=GitHome(
        root=Path("/data/git"),
        projects=(
            GitProject(
                name="handbook",
                folder="handbook",
                ref="refs/heads/main",
                paths=(GitPaths(GitKind.DECISION, "decisions"),),
            ),
        ),
    ),
)

if __name__ == "__main__":
    raise SystemExit(main(library=LIBRARY))
```

It takes the place of the `lazar-library` command in the container. Add it to the volumes in `compose.yaml`:

```yaml
    volumes:
      - data:/data
      - ./library.py:/usr/local/bin/lazar-library:ro
```

For private repositories, make a token that can only read them. On GitHub, that is a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with access to those repositories and the permission **Contents: read-only**. Add it to `library.env`:

```sh
LAZAR_LIBRARY_GIT_TOKEN=...
```

It is sent to `github.com` only. For another host, set `LAZAR_LIBRARY_GIT_HOST` too, such as `gitlab.com`. A token expires, so note the date.

Clone each repository into the folder its program entry names, and start:

```sh git
chmod 755 library.py
docker compose run --rm library git clone --bare https://github.com/example/handbook /data/git/handbook
docker compose up --detach --wait
```

A result names the commit it was found in and when it was last fetched. If a fetch fails, for example because the token expired, the result also carries `fetch_failed_at`. To fetch more or less often, start the server with `--fetch-minutes`, in the same way as [the daily limit](#search-by-meaning).

### Fetch on a schedule of your own

To have the server never fetch, add this under `library:` in `compose.yaml`, and run `docker compose up --detach --wait`:

```yaml fetch-off
    command: lazar-library-server --fetch-minutes 0
```

Then run this for each repository from any scheduler on the server. It moves the branch that the library reads, which a plain `git fetch` does not do in these clones:

```sh fetch
cd ~/company-library && docker compose exec -T library git -C /data/git/handbook fetch --quiet --no-tags origin +refs/heads/main:refs/heads/main
```

With cron, run `crontab -e` as someone who may use Docker, and put `*/15 * * * *` and that command on one line. The next search reads the new commit. Results still name the commit they were found in. The fetch time beside it is that of the server's own last fetch.

## Practise a restore

A backup counts only once you have restored it. Do both drills before anyone relies on the library, and the first one again every month.

### Look at the backup beside the live library

This changes nothing in the library and needs no stop:

```sh drill
docker compose exec library lazar-library backup restore --target /data/drill/library.sqlite3
docker compose exec --env LAZAR_LIBRARY_DATA_DIR=/data/drill library lazar-library list note
docker compose exec library rm -r /data/drill
```

The middle command lists the notes in the backup.

### Lose the server and bring it back

**This deletes the library on this server.** Do it before your team uses it, with a few invented notes saved, and let nobody save meanwhile. This saves one last note under a random name, stops the library, and reads that note from the backup, not from this disk. It breaks off at the first step that fails:

```sh lose
drill="drill-$(docker compose exec -T library python3 -c 'import uuid; print(uuid.uuid4())')" &&
echo '{"collection":"note","key":"idea:'$drill'","title":"Drill","text":"Saved last, in '$drill'.","data":{"kind":"idea"}}' |
  docker compose exec -T library lazar-library put --request-key "$drill" &&
docker compose stop &&
docker compose run --rm library lazar-library backup restore --target "/data/$drill/library.sqlite3" &&
docker compose run --rm --env LAZAR_LIBRARY_DATA_DIR="/data/$drill" library lazar-library get note "idea:$drill" &&
docker compose run --rm library rm -r "/data/$drill"
```

It prints the note twice: as it was saved, and as the backup has it. **Go on only if the second one is there, with the same `text`.** The backup uploads saves in order, so every earlier note is then there too. If that second one is missing, the disk may hold the only copy. Run `docker compose up --detach --wait`, find out why with `docker compose exec library wait-for-backup`, and begin again. Otherwise, delete everything:

```sh delete
docker compose down --volumes
```

From here on, the steps are the same as after a real loss. On a new server, first put `compose.yaml`, `library.env` and `people.json` in place, and `library.py` if you use it.

**Restore before you add anyone or start.** A server that starts with an empty library begins a new backup, and a restore then finds that one.

```sh recover
docker compose run --rm library lazar-library backup restore
```

The tokens were lost with the disk. Your copy of `people.json` says who had one. Give each person a new one, with `--new-token` because their names are already in the notes. For each one whose `kind` is `agent`, add `--agent`:

```sh recover
docker compose run --rm library lazar-library access add ada --new-token
docker compose run --rm library lazar-library access add research-bot --agent --new-token
```

Then add each one that has a `removed_at`, and remove them again at once. That way nobody else is ever given the name:

```sh recover
docker compose run --rm library sh -c 'lazar-library access add grace --new-token > /dev/null && lazar-library access remove grace'
```

Clone your Git repositories again, if you search them. Then [finish the restore](#finish-a-restore), and save the list of people again.

### Finish a restore

Do this after every restore. It starts the server, waits until it answers, and waits for an upload to the new backup:

```sh finish
docker compose up --detach --wait
docker compose exec library wait-for-backup
```

If you search by meaning, also build the index again. It can hold text that the restored notes do not. If this breaks off, run it again:

```sh
docker compose exec library lazar-library index --rebuild
```

Then ask an agent to search for a note you know.

### Go back to an earlier moment

This is for a mistake in the notes, on a server that still works. Everyone keeps their token, and a removed person stays out. Give the moment in UTC:

```sh
docker compose stop library
docker compose run --rm library lazar-library backup restore --replace --at 2026-01-31T09:00:00Z
```

Then [finish the restore](#finish-a-restore). The library that stood there is moved aside in `/data`, under a name with `.before-restore-` in it. Delete it once you are sure.

### If a new backup was started too early

Then `backup restore` finds the new, empty library. The old backup is still in the bucket, in a folder named `replica-` and the time it began. Look the name up in your storage provider's console, under `lazar-library/`, and give it with `--path`:

```sh
docker compose stop library
docker compose run --rm library lazar-library backup restore --replace --path lazar-library/replica-20260131T090000Z
```

Then [finish the restore](#finish-a-restore).

## Keep it healthy

Have something ask these two every few minutes, and tell you when one fails:

- `curl --fail http://127.0.0.1:8000/health` says whether the library opens.
- `docker compose exec -T library lazar-library backup status` exits with 1 when the last upload is more than five minutes old or new saves are not copied.

A backup that cannot reach your storage is tried again every ten seconds, and never stops the server. `docker compose logs library` says why.

## Upgrade

Read [what changed](https://github.com/mauricedesaxe/minerva/commits/main), and check that the backup is healthy. Then put the new version's number in `compose.yaml` and start:

```sh upgrade
docker compose exec library lazar-library backup status
docker compose up --detach --wait
```

The library is away for a few seconds. An upgrade may change the format of the notes file, and an older version refuses a newer format. To go back after that, put the old number back and [restore the moment](#go-back-to-an-earlier-moment) before the upgrade, up to and including its last step.

## Railway

[Railway](https://railway.com) runs the container for you, at a public HTTPS address. Two limits come with it:

- **One copy only.** A Railway service with a disk cannot have a second one.
- **A short stop at each deploy.** Railway stops the old container before it starts the new one, so a new version or a changed setting takes the library away for a moment.

Install the [Railway command line](https://docs.railway.com/cli), and [add an SSH key](https://docs.railway.com/cli/ssh) to your account. Then make the service and its disk:

```sh railway
railway login
railway init --name company-library
railway add --service library
railway volume add --mount-path /data
```

Give it its settings, with your own values. Railway's disks belong to root, so the container has to run as root there:

```sh railway
railway variable set --skip-deploys RAILWAY_RUN_UID=0 RAILWAY_DEPLOYMENT_DRAINING_SECONDS=60 PORT=8000
railway variable set --skip-deploys S3_BUCKET=company-library S3_REGION=auto \
  S3_ENDPOINT=https://ACCOUNT_ID.r2.cloudflarestorage.com
printf %s "$S3_ACCESS_KEY_ID" | railway variable set --skip-deploys --stdin S3_ACCESS_KEY_ID
printf %s "$S3_SECRET_ACCESS_KEY" | railway variable set --skip-deploys --stdin S3_SECRET_ACCESS_KEY
```

Start it, and give it an address. `railway environment edit` asks whether to apply the change now, so answer yes:

```sh railway
railway environment edit --service-config library source.image ghcr.io/mauricedesaxe/lazar-library:0.6.0
railway domain --port 8000
```

The server waits until someone has a token. Add the first person inside the container:

```sh railway
railway ssh -- lazar-library access add ada
railway ssh -- wait-for-backup
railway ssh -- lazar-library access list > people.new && mv people.new people.json
```

Keep `people.json` as [any other server's](#where-the-data-lives). The rest of this guide holds, with `railway ssh -- lazar-library ...` in place of `docker compose exec library lazar-library ...`. Three things differ:

**To upgrade**, run the `railway environment edit` line above with the new version's number.

**To restore after losing the disk**, attach a new volume at `/data`. The server then waits, as it did at first. Restore before you add anyone. Then add everyone in `people.json` again, agents and removed names too, [as on any server](#lose-the-server-and-bring-it-back):

```sh railway-recover
railway ssh -- lazar-library backup restore
railway ssh -- lazar-library access add ada --new-token
railway ssh -- wait-for-backup
```

**To go back to an earlier moment**, the server has to stop while its container stays up. Start the container with nothing in it, restore, and start the server again. Answer yes when it asks to apply a change, and wait for each deploy to finish before the next line:

```sh railway-back
railway environment edit --service-config library deploy.startCommand "sleep infinity"
railway ssh -- lazar-library backup restore --replace --at 2026-01-31T09:00:00Z
railway environment edit --service-config library deploy.startCommand "tini -- lazar-library-server"
railway ssh -- wait-for-backup
```

After either restore, open the library's address with `/health` at its end. If you search by meaning, run `railway ssh -- lazar-library index --rebuild` too.

To search Git files on Railway, deploy an image of your own. Put this `Dockerfile` beside `library.py` and run `railway up` in that folder in place of naming the image:

```dockerfile
FROM ghcr.io/mauricedesaxe/lazar-library:0.6.0
COPY --chmod=755 library.py /usr/local/bin/lazar-library
```

Then clone each repository with `railway ssh -- git clone --bare ...`.
