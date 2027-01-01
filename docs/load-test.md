# Load test a served library

`tools/loadtest` measures how much a served library takes: how many people, how many notes, how fast and with what processor, memory, disk and network. It also kills the server twice under load, each time after a test save reports holding the store's write, and counts what was lost. The results page is written from a run's measurements alone, so a number that was not measured says so.

## What one run does

1. Starts the server. `run` and `ci` start the image from this repository in Docker, with an S3 server in a container beside it for the backup, as the [company guide](company.md) sets it up, and give the server's container the processors and memory you name. `remote` uses a server someone deployed, such as on Railway, and reaches its disk through a command you name.
2. Saves invented notes straight into the store: 10,000, 100,000 or 1,000,000. Their words are made up, with a few common and most rare, as in real text. Each has a kind, project, status and up to three tags, and 80 to 400 words.
3. Before any token is made for a server the run did not start, it checks that the address is the one the server's deployment gives itself, read beside the server: Railway's own public domain, or else `LOADTEST_ORIGIN` set on the server by whoever deployed it. Another address is refused before any token is made or anything written. It gives each invented person a token of their own, under names made for this run alone; a name someone already holds stops the run, so no one else's token is replaced. It then saves a note under a random word beside the server and reads it back over the server's address with one of the tokens: only an address that reaches that same store, and accepts that token, can answer with it, and the run stops before anything else when it does not. It waits for the first backup upload; for a search by meaning it waits until the library has indexed every note. Then it makes one search in the mode the run uses, which builds the word index, and checks that the answer came in that mode: a search answered in another mode than asked fails, in the warm-up and in the load.
4. Deletes, through the library, every note an earlier load saved, by the keys it saved or tried to save, so each load starts on the invented notes alone; a note anyone else saved stays, and the count then shows it. It then counts the notes in the store, and how many of them are invented ones. It drives the people over the server's MCP endpoint, as an agent would: about 60% searches of one to three words, 30% reads of a seeded note, and 10% saves of a new note. At a normal pace each person starts one call every 10 seconds; a person whose call runs past their next turn skips it rather than catching up in a burst, and the page counts the skipped turns. Nonstop, each starts the next call as soon as the last is answered. After a failed call a person waits half a second before the next, as an agent does before it tries again.
5. Starts reading the server container's own counters before the people start calling, and reads them every second: processor time, memory in use, disk read and written, network in and out, and the store's size. A counter it cannot read is shown as not measured, never as 0. Only samples received within the load's own time count, by the callers' clock, and when they cover less than 90% of it, or the sampler fails, none is shown.

A call fails when the server answers with an error, with an HTTP status other than 200, with an answer that is not what the tool promises (a search without its list of hits, a read or save of another note than the one asked for), or not at all within 60 seconds. Calls per second counts the calls that ended within the load's time; those that ended after it are counted as late.

## Durability

Both tests kill the server while 20 or 50 people save nonstop, making no other calls: every process at once, with no chance to finish a write or an upload. Before the kill the run leaves a mark of its own on the server's disk and reads when the server's first process started. A kill counts only when:

- the server stops answering its health check within 30 seconds of it, and afterwards its first process is a new one: a kill command that did nothing is caught;
- it was sent while a test save reported holding, after at least one save was confirmed: beside the server, a real test save through the library holds the store's write open for 30 seconds, so the people's saves wait for its lock. The kill is sent only while that save says it holds and its command still runs; otherwise no kill is sent, nothing is restarted or moved, and the run records why the test was not measured, which bars publishing. The kill is not sent once the hold could have ended or the save said it committed, however late that news arrives. The save holds in a session of its own and ignores hangups and terminations, so whatever ends the command it was started by, such as a remote session's cleanup, leaves it holding until it commits, which does not count. The kill counts only when the server was seen down before the hold could have ended, the save left no commit marker, and it is not found in the store checked afterwards, which in B is the restored copy, not the old disk. These are observations, not proof that the save never committed. How its command ended is no evidence. One case is not ruled out: the save alone being killed outright, say by the system running out of memory, in the moment between the kill being sent and the server dying. The page therefore names each durability result only as a recovery after a kill under load, and says beside it that the kill was sent after the save reported holding and that the test cannot establish what stopped that save;
- the server came back on the right disk: in A the one with the mark, in B a new one without it. A mark that cannot be read stops the run;
- in B, the new disk was seen made cleanly: the old server did not start again on its old disk between the kill and the move, so it sent the backup nothing after the kill; after the move, the server reached to run programs still gives itself the run's address; nothing is restored unless both are known, and before anything was restored onto the disk, it held no store and no mark but the disposable one, carried that mark on a server the run did not start, and its server was waiting, nobody having a token and nothing serving or backing up. Only then is the backup restored onto it, and the restore must succeed. Docker shows the old server held off by its container's start time, unchanged since the kill. On another host, `--held-off-command` must answer it; without that command it is not known, and B does not count. On a refused disk nothing is restored and no store is opened afterwards: the run records the refusal only, as a reason the page may not be published.

A save answered after the kill began is counted apart. A save that never got its answer is looked up too and shown, but only the held test save decides whether the kill counts.

A runs right after the loads over 100,000 notes when the run has that size, so it can count toward the target, and otherwise after the loads over the largest; B runs last.

**A. Killed and restarted on the same disk.** The server starts again on the same disk, and the time from the kill until it is healthy is measured; the people go on calling for 10 seconds after that. Then every save the server confirmed, before, during and after the kill, is read as the library reads it: at its version or later, with its title, and not deleted. SQLite's `integrity_check` reads every page, and the library opens the store. None may be missing.

**B. Killed and restored onto an empty disk.** Halfway to the kill, the run restores the backup beside the live store, into a new folder of its own, as the guide's drill does, and looks up every save confirmed so far: those it finds are in the backup. The people go on saving through it however long it takes, and the restore stops after 5 minutes. After the kill the disk is treated as lost: the server starts on a new, empty one, where it waits without serving or backing up until someone has a token, and the run restores the backup there, as the guide's recovery does. The restored store is checked as in A. The backup uploads a second or two behind, so the last saves before a kill can be missing: the page gives how many, from how long before the kill those answered before it were, how many are older than a save the restore kept, and apart from those, how many were answered after the kill began. A save the earlier restore found must be there.

A run may be published only when it finished every part it was asked for, and each durability test that ran had a kill that counts, a whole store, and every confirmed save looked up; A lost none, and B's earlier restore found at least one confirmed save, none of which is missing after the kill. Otherwise the run exits with 1, and `report` writes its page only with `--diagnostic`, under a heading that says it may not be published. With `run` or `ci`, `--lose-one` deletes one confirmed save before A looks, to show that a loss is caught; `remote` has no such option.

## Run it

You need Docker, and this repository with `uv sync --locked --all-extras`. Build the image, then run:

```sh
docker build --tag lazar-library-loadtest:local .
uv run python -m tools.loadtest run --notes 10000,100000 --callers 10,50,200,1000 \
  --pace normal,nonstop --seconds 120 --processors 8 --memory 8g --durability --out results.json \
  && uv run python -m tools.loadtest report results.json --out results.md
```

Every name it gives Docker starts with `loadtest-`, and it deletes those at the end, then exits with 2 if any is left, naming it. `--keep` leaves them, to look inside. `--mode semantic` searches by meaning, which needs Gemini and TurboPuffer keys in the server's container and costs money, so run it small and on its own; `--server-env-file` hands the keys to the container from a file, so they appear on no command line and in no result.

### Against a deployed server

The run seeds, kills and deletes on that server, so it must be one set up for the test alone, with a backup of its own. Before the run, leave a mark of your choosing on its disk, at least 8 letters, digits, `-` or `_`, and give the same with `--disposable-id`; the run refuses a server without it before it writes anything. On a host other than Railway, also set `LOADTEST_ORIGIN` on the server to the host and port of its address, such as `library.example.com` or `127.0.0.1:8123`:

```sh
railway ssh -- sh -c 'echo MARK > /data/.loadtest-disposable'
uv run python -m tools.loadtest remote --url https://library.example.com --exec "railway ssh --" \
  --disposable-id MARK --image ghcr.io/OWNER/lazar-library@sha256:DIGEST --notes 10000,100000 \
  --durability --new-disk-command "./move-to-new-volume.sh" \
  --held-off-command "./old-server-stayed-down.sh" --cost-usd 1.20 \
  --out results.json && uv run python -m tools.loadtest report results.json --out results.md
```

`--exec` is the start of a command that runs a program in the server's container; the run adds the program after it. The kill is `kill -KILL -1` through it unless `--kill-command` names another, and the host's own restart brings the server back unless `--restart-command` does. B runs only with `--new-disk-command`, which must move the server onto a new, empty disk, leave the same disposable mark there, and start the server there, restoring nothing: the run restores the backup itself, through `--exec`, and checks the disk as above. `--held-off-command` runs after it, and must exit with 0 only when the old server did not start again on its old disk after the kill, for example because the host's restart after a crash was turned off for the run, when A then needs `--restart-command`. Without `--new-disk-command` B does not run, and the run is not complete. The address must be `https`, except for a server on the same computer, since tokens go to it. `--image` names what the host runs, best by digest, since the run cannot read it there. `--cost-usd` is what the host billed for the run; without it the page says the cost was not measured. The page names the platform the server's surroundings showed, `railway` or else `remote`, and shows the command with its address, host commands and mark replaced by placeholders and files by their names alone.

Seeding is the slow part: about 500 notes a second on one processor, so half an hour for 1,000,000. The first search after it builds the word index, which takes minutes at that size.

## Read the page

- **Typical** is the median of the calls that succeeded, and **p95** the time 95 of 100 of them finished within.
- **Processors mean / peak** is how many of the container's processors were busy, from the growth of its processor time between two samples a second apart.
- **Callers' processor time** is what the callers themselves used. When it nears the run's length times the callers' processors, the callers and not the server may have set the pace.
- **Memory peak** is the highest memory in use at any sample of that load. **Store** is the size of the store and its write-ahead log at the end.
- When the callers and the server share one computer, they also share its processors, and no real network is crossed. The page says so, and says when the run could not tell.
- The page names the image the server ran, the commit of this repository that drove the run, the limits the server's container read for itself, and the cost.

The target is 200 people at a normal pace over 100,000 notes, on Railway with 8 processors and 8 GB: 95 of 100 searches within 0.5 s, 95 of 100 saves within 1 s, no failed call, and no confirmed save missing after A. It is judged only for a run on Railway whose server read those limits for itself, over a store that held exactly the 100,000 invented notes when the load began. A counts toward it only when it too began over exactly those notes; otherwise the page shows A apart, with the notes it ran over. The page then shows each as met, missed with its number, or not measured; for any other run it says why the target was not judged.

## On every pull request

The Load test workflow builds the image and runs `python -m tools.loadtest ci`: 2,000 notes, 10 and then 50 people at a normal pace and then nonstop, for 30 seconds each, on 2 processors, then A and B with 20 people. It fails on anything that would stop publishing, and on any failed call. Its page goes into the run's summary as a diagnostic, never as results: its times are from a shared GitHub runner, so they say nothing about speed.

## Not covered yet

- **A run on Railway.** `remote` is built for it, but no run on Railway has been made yet, so no target is judged.
- **Workspaces.** Every note the run seeds and saves is in the shared workspace, and every caller can reach it. The run does not yet check that a token reaches only its own workspaces, so it cannot show that a person never sees a note outside their own.
- **Search by meaning** runs only when asked for with `--mode`.
