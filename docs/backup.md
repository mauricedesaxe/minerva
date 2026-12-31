# Back up the library

The [README](../README.md#back-it-up) says what the backup is for. This page is about naming your storage, keeping it running, trying and doing a restore, and backing up from your own program.

## Name your storage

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

Give each store and each computer an `S3_PREFIX` of its own if they share a bucket. The [settings](../README.md#settings) list the rest.

## Keep it running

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

**The background job is for macOS only.** There, `lazar-library backup install` sets up a launchd job that starts at login, so you need no service manager. Run it again after you change a key. `backup uninstall` stops the job and deletes the key it used. Each command that stops the job, a reinstall and a restore over the store too, waits until launchd has ended it, and fails if launchd still lists it 30 seconds later. On Linux, `install` changes nothing and names `backup run`.

`lazar-library backup status` names the last upload. It exits with code 1 when nothing is running, when Litestream cannot copy new saves, for example because the disk is full, or when the last upload is more than five minutes old. A scheduled check can then warn you. A save made in the last few seconds may not be uploaded yet.

## Try a restore

Do this once now, before you need it. It writes to a new folder and leaves your store alone:

```sh
lazar-library backup restore --target ~/restore-drill/library.sqlite3
LAZAR_LIBRARY_DATA_DIR=~/restore-drill lazar-library list note
rm -r ~/restore-drill
```

Every restore checks the copy before it writes anything: the file must be whole, and its tables must be ones this version knows.

## Restore for real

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

## If you wrote your own `litestream.yml`

Version 0.2.0 showed how to run Litestream by hand. Stop that Litestream before you start `backup run` or `backup install`: only one may copy a store. The new backup starts at a path of its own, and the old copy stays in the bucket until you delete it.

## Back up from your own program

Build a `replica_domain.ReplicaSettings` with your own bucket, paths, folders and launchd label, and an `object_storage.StorageAccess` with the key. `backup_cli.run_backup` then runs an operation given as a `backup_input.BackupInput`, which reads from JSON.

To hear when uploads stop, give `Library` an `after_write` that calls `replica_health.check_after_write`. It runs after each write and warns. On macOS it also starts a job that is missing.
