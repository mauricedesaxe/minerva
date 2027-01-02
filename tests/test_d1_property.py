"""Fixed-seed property checks under Cloudflare `workerd`'s `sqlite-policy.h` authorizer rules:

1. Atomic `expected_version` (`version_conflict`) and `(caller, request_key)` idempotent replay /
   `request_conflict` across random sequences of saves, updates, replays, and deletes.
2. Exact BM25 and RRF word-search parity between `minerva.d1_words.search_words` and
   `minerva.local_search.search_local` across random corpora, edits, deletes, unicode/diacritics,
   apostrophes, possessives, multi-word phrases, and `SearchFilters`.
"""

import asyncio
import random
from datetime import date, datetime
from pathlib import Path

from pydantic import JsonValue
from returns.result import Failure, Success

from minerva.collections import note_collection
from minerva.d1_protocol import D1_MAX_BIND_PARAMS
from minerva.d1_store import delete_record, get, put_record
from minerva.d1_words import D1Catalog, search_words
from minerva.filters import SearchFilters
from minerva.git_files import GitHome
from minerva.local_search import search_local
from minerva.metadata import Status
from minerva.record_domain import RecordInput, receipt_digest
from minerva.saving import delete_record as delete_local_record
from minerva.saving import put_record as put_local_record
from minerva.search import Catalog, RecordHit
from minerva.store import open_session
from tests.d1_harness import LocalD1Database

ATOMIC_SEED = "minerva-d1-atomic-v1"
ATOMIC_CASES = 40
PARITY_SEED = "minerva-d1-bm25-parity-v1"
PARITY_CASES = 30

COLLECTIONS = (note_collection(),)
D1_CATALOG = D1Catalog(searchable=("note",))
LOCAL_CATALOG = Catalog(searchable=("note",), git=GitHome())

_WORKSPACES = ("shared", "personal", "team_alpha")
_CALLERS = ("local", "alice", "agent.sync")
_KEYS = ("idea:alpha", "idea:beta", "feedback:gamma", "research:delta")
_VOCAB = (
    "mint",
    "oolong",
    "café",
    "O'Brien",
    "visitor's",
    "brewing",
    "teahouse",
    "matcha",
    "ceramic",
    "kettle",
    "jasmine",
    "roast",
    "steeping",
    "notes",
)
_DAYS = (date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1))


def _make_note(
    key: str,
    *,
    title: str,
    text: str,
    status: str | None = None,
    project: str | None = None,
    day: date = date(2026, 11, 1),
    author: str | None = None,
    own: bool = False,
) -> RecordInput:
    kind = key.split(":", maxsplit=1)[0]
    data: dict[str, JsonValue] = {
        "kind": kind,
        "effective_on": day.isoformat(),
        **({} if status is None else {"status": status}),
        **({} if project is None else {"project": project}),
    }
    return RecordInput(
        collection="note",
        key=key,
        title=title,
        text=text,
        data=data,
        author=author,
        own=own,
        occurred_at=datetime.fromisoformat("2026-12-24T12:00:00Z"),
    )


async def _run_atomic_case(db: LocalD1Database, *, rng: random.Random, case: int) -> None:
    # Independent oracle state:
    # records[(ws, key)] -> (version, deleted, title, text)
    oracle_records: dict[tuple[str, str], tuple[int, bool, str, str]] = {}
    # receipts[(caller, req_key)] -> (digest, ws, key, op, version_at_write, title, text)
    oracle_receipts: dict[tuple[str, str], tuple[str, str, str, str, int, str, str]] = {}
    history_keys: list[tuple[str, str, str, str, int | None, RecordInput | None]] = []

    steps = rng.randint(15, 30)
    for step in range(steps):
        op = rng.choice(("put", "put", "put", "replay", "conflict_replay", "delete"))
        if op in ("replay", "conflict_replay") and history_keys:
            caller, req_key, ws, key, exp_ver, orig_note = rng.choice(history_keys)
            if op == "replay" and orig_note is not None:
                res = await put_record(
                    db,
                    orig_note,
                    collections=COLLECTIONS,
                    request_key=req_key,
                    expected_version=exp_ver,
                    caller=caller,
                    workspace=ws,
                )
                assert isinstance(res, Success), f"case {case} step {step}: {res}"
                got = res.unwrap()
                _, _, _, _, ver_saved, _, _ = oracle_receipts[(caller, req_key)]
                cur_ver, cur_del, _, _ = oracle_records[(ws, key)]
                if cur_del:
                    assert got["deleted_at"] is not None
                    assert got["version"] == cur_ver
                else:
                    assert got["version"] == ver_saved
                continue
            if op == "conflict_replay" and orig_note is not None:
                mutated = orig_note.model_copy(update={"text": f"{orig_note.text} mutated-{step}"})
                res = await put_record(
                    db,
                    mutated,
                    collections=COLLECTIONS,
                    request_key=req_key,
                    expected_version=exp_ver,
                    caller=caller,
                    workspace=ws,
                )
                assert isinstance(res, Failure), f"case {case} step {step}: expected conflict"
                assert res.failure().code == "request_conflict"
                continue

        ws = rng.choice(_WORKSPACES)
        key = rng.choice(_KEYS)
        caller = rng.choice(_CALLERS)
        req_key = f"c{case}-s{step}"
        state = oracle_records.get((ws, key))
        cur_ver = 0 if state is None else state[0]
        is_deleted = False if state is None else state[1]

        if op == "delete":
            exp_ver = rng.choice((None, cur_ver, cur_ver + 1, max(0, cur_ver - 1)))
            res = await delete_record(
                db,
                "note",
                key=key,
                collections=COLLECTIONS,
                request_key=req_key,
                expected_version=exp_ver,
                caller=caller,
                workspace=ws,
            )
            if state is None or is_deleted:
                assert isinstance(res, Failure)
                assert res.failure().code == "missing"
            elif exp_ver is not None and exp_ver != cur_ver:
                assert isinstance(res, Failure)
                assert res.failure().code == "version_conflict"
            else:
                assert isinstance(res, Success), f"case {case} step {step}: {res}"
                got = res.unwrap()
                new_ver = cur_ver + 1
                assert got["version"] == new_ver
                assert got["deleted_at"] is not None
                oracle_records[(ws, key)] = (new_ver, True, state[2], state[3])
                del_args: dict[str, object] = {
                    "operation": "delete",
                    "collection": "note",
                    "key": key,
                    **({} if exp_ver is None else {"expected_version": exp_ver}),
                }
                oracle_receipts[(caller, req_key)] = (
                    receipt_digest(del_args, workspace=ws),
                    ws,
                    key,
                    "delete",
                    new_ver,
                    state[2],
                    state[3],
                )
            continue

        # Put / update
        exp_ver = rng.choice((None, cur_ver, cur_ver + 1, max(0, cur_ver - 1)))
        title = f"T-{case}-{step}"
        text = f"Body {case}-{step} {rng.choice(_VOCAB)}"
        note = _make_note(key, title=title, text=text)
        res = await put_record(
            db,
            note,
            collections=COLLECTIONS,
            request_key=req_key,
            expected_version=exp_ver,
            caller=caller,
            workspace=ws,
        )
        if exp_ver is not None and exp_ver != cur_ver:
            assert isinstance(res, Failure)
            assert res.failure().code == "version_conflict"
        elif is_deleted:
            assert isinstance(res, Failure)
            assert res.failure().code == "deleted"
        else:
            assert isinstance(res, Success), f"case {case} step {step}: {res}"
            got = res.unwrap()
            new_ver = cur_ver + 1
            assert got["version"] == new_ver
            assert got["title"] == title
            assert got["text"] == text
            oracle_records[(ws, key)] = (new_ver, False, title, text)
            put_args = {
                "operation": "put",
                "record": note.model_dump(mode="json"),
                "expected_version": exp_ver,
            }
            oracle_receipts[(caller, req_key)] = (
                receipt_digest(put_args, workspace=ws),
                ws,
                key,
                "put",
                new_ver,
                title,
                text,
            )
            history_keys.append((caller, req_key, ws, key, exp_ver, note))

    # End-of-case state check: every oracle record matches D1 state.
    for (ws, key), (ver, deleted, title, text) in oracle_records.items():
        current = await get(db, "note", key=key, workspace=ws)
        if deleted:
            assert current is None
        else:
            assert isinstance(current, dict)
            assert (current["version"], current["title"], current["text"]) == (
                ver,
                title,
                text,
            )


def test_property_d1_atomic_version_conflict_and_idempotent_replay(tmp_path: Path) -> None:
    """Fixed-seed property test: across random sequences of puts, updates, stale `expected_version`
    writes, idempotent replays, conflicting-argument retries, and deletes across multiple callers
    and workspaces, `d1_store` matches an independent state-machine oracle while every SQL
    statement obeys `workerd`'s `sqlite-policy.h` authorizer and 100-bind-parameter cap."""
    rng = random.Random(ATOMIC_SEED)  # noqa: S311  # Fixed-seed deterministic property check.

    for case in range(ATOMIC_CASES):
        db = LocalD1Database(tmp_path / f"atomic_{case}.sqlite3")
        _ = db.apply_migrations("store")
        try:
            asyncio.run(_run_atomic_case(db, rng=rng, case=case))
            assert db.max_params_seen <= D1_MAX_BIND_PARAMS
        finally:
            db.close()


def test_property_d1_words_bm25_parity_with_local_search(tmp_path: Path) -> None:
    """Fixed-seed property test: across random corpora of notes (with edits, deletes, unicode,
    diacritics, apostrophes, possessives, multi-word phrases, and filters), `d1_words.search_words`
    returns the exact same ordered record IDs, versions, workspaces, and BM25/RRF scores as
    `local_search.search_local`, while every SQL statement obeys `workerd` D1 policy."""
    rng = random.Random(PARITY_SEED)  # noqa: S311  # Fixed-seed deterministic property check.

    for case in range(PARITY_CASES):
        case_dir = tmp_path / f"parity_{case}"
        case_dir.mkdir()
        d1_db = LocalD1Database(case_dir / "d1.sqlite3")
        _ = d1_db.apply_migrations("store")
        present_workspaces: set[str] = {"shared"}

        try:
            local_dir = case_dir / "local"
            local_dir.mkdir()
            with open_session(local_dir) as local_store:
                live_keys: list[tuple[str, str]] = []
                note_count = rng.randint(4, 18)
                for idx in range(note_count):
                    kind = rng.choice(("idea", "feedback", "research", "progress_log"))
                    ws = rng.choice(_WORKSPACES)
                    present_workspaces.add(ws)
                    key = f"{kind}:doc-{idx}"
                    words_title = " ".join(rng.choices(_VOCAB, k=rng.randint(1, 3)))
                    words_text = " ".join(rng.choices(_VOCAB, k=rng.randint(2, 12)))
                    note = _make_note(
                        key,
                        title=words_title,
                        text=words_text,
                        status=rng.choice((None, "draft", "accepted", "superseded")),
                        project=rng.choice((None, "teahouse", "minerva")),
                        day=rng.choice(_DAYS),
                        author=rng.choice((None, "Ada", "@Ada", "Ben")),
                        own=rng.choice((False, True)),
                    )
                    _ = put_local_record(
                        local_store.session,
                        note,
                        collections=COLLECTIONS,
                        request_key=f"init-{idx}",
                        workspace=ws,
                    ).unwrap()
                    _ = asyncio.run(
                        put_record(
                            d1_db,
                            note,
                            collections=COLLECTIONS,
                            request_key=f"init-{idx}",
                            workspace=ws,
                        )
                    ).unwrap()
                    live_keys.append((ws, key))

                # Apply random edits and deletes to both stores identically.
                for mut in range(rng.randint(1, 4)):
                    if not live_keys:
                        break
                    ws, key = rng.choice(live_keys)
                    if rng.random() < 0.4:
                        _ = delete_local_record(
                            local_store.session,
                            "note",
                            key=key,
                            collections=COLLECTIONS,
                            request_key=f"mut-{mut}",
                            workspace=ws,
                        ).unwrap()
                        _ = asyncio.run(
                            delete_record(
                                d1_db,
                                "note",
                                key=key,
                                collections=COLLECTIONS,
                                request_key=f"mut-{mut}",
                                workspace=ws,
                            )
                        ).unwrap()
                        live_keys.remove((ws, key))
                    else:
                        edited = _make_note(
                            key,
                            title=" ".join(rng.choices(_VOCAB, k=2)),
                            text=" ".join(rng.choices(_VOCAB, k=rng.randint(3, 8))),
                            day=rng.choice(_DAYS),
                        )
                        _ = put_local_record(
                            local_store.session,
                            edited,
                            collections=COLLECTIONS,
                            request_key=f"mut-{mut}",
                            workspace=ws,
                        ).unwrap()
                        _ = asyncio.run(
                            put_record(
                                d1_db,
                                edited,
                                collections=COLLECTIONS,
                                request_key=f"mut-{mut}",
                                workspace=ws,
                            )
                        ).unwrap()

                # Compare 6 random queries + filter mixes per case.
                ws_choices: list[tuple[str, ...] | None] = [None]
                for ws in sorted(present_workspaces):
                    ws_choices.append((ws,))
                for _q in range(6):
                    query_text = " ".join(rng.choices(_VOCAB, k=rng.randint(1, 4)))
                    asked = SearchFilters(
                        kind=rng.choice((None, "idea", "feedback", "progress_log")),
                        status=rng.choice((None, Status.ACCEPTED, Status.SUPERSEDED)),
                        author=rng.choice((None, "ada", "ben")),
                        own=rng.choice((None, True, False)),
                        since=rng.choice((None, *_DAYS)),
                        until=rng.choice((None, *_DAYS)),
                        workspaces=rng.choice(ws_choices),
                    )
                    local_ans = search_local(
                        local_store.session,
                        catalog=LOCAL_CATALOG,
                        text=query_text,
                        top_k=20,
                        filters=asked,
                    ).unwrap()
                    d1_ans = asyncio.run(
                        search_words(
                            d1_db,
                            catalog=D1_CATALOG,
                            text=query_text,
                            top_k=20,
                            filters=asked,
                        )
                    ).unwrap()

                    local_hits = [
                        (h.record_id, h.version, h.score, h.workspace)
                        for h in local_ans.hits
                        if isinstance(h, RecordHit)
                    ]
                    d1_hits = [(h.record_id, h.version, h.score, h.workspace) for h in d1_ans.hits]
                    assert d1_hits == local_hits, (
                        f"case {case} query={query_text!r} filters={asked}: "
                        f"d1={d1_hits} local={local_hits}"
                    )
            assert d1_db.max_params_seen <= D1_MAX_BIND_PARAMS
        finally:
            d1_db.close()
