# Practise a restore

A backup counts only once you have restored it. Do both drills before anyone relies on the library, and the first one again every month.

## Look at the backup beside the live library

This changes nothing in the library and needs no stop:

```sh drill
docker compose exec library lazar-library backup restore --target /data/drill/library.sqlite3
docker compose exec --env LAZAR_LIBRARY_DATA_DIR=/data/drill library lazar-library list note
docker compose exec library rm -r /data/drill
```

The middle command lists the notes in the backup.

## Lose the server and bring it back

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

## Finish a restore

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

## Go back to an earlier moment

This is for a mistake in the notes, on a server that still works. Everyone keeps their token, and a removed person stays out. Give the moment in UTC:

```sh
docker compose stop library
docker compose run --rm library lazar-library backup restore --replace --at 2026-01-31T09:00:00Z
```

Then [finish the restore](#finish-a-restore). The library that stood there is moved aside in `/data`, under a name with `.before-restore-` in it. Delete it once you are sure.

## If a new backup was started too early

Then `backup restore` finds the new, empty library. The old backup is still in the bucket, in a folder named `replica-` and the time it began. Look the name up in your storage provider's console, under `lazar-library/`, and give it with `--path`:

```sh
docker compose stop library
docker compose run --rm library lazar-library backup restore --replace --path lazar-library/replica-20260131T090000Z
```

Then [finish the restore](#finish-a-restore).
