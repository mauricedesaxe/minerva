"""Unit and integration tests for `minerva/d1_words.py`: index-on-save read-only search,
SQL-side `_word_fts` + `_word_places` aggregation, filter parity with `local_search`, refusals,
phrases, diacritics, interleaved concurrent sync races, and rebuilds."""

import asyncio
from datetime import date, datetime
from itertools import product
from pathlib import Path

from pydantic import JsonValue
from returns.result import Failure

from minerva.collections import note_collection
from minerva.d1_store import delete_record, put_record
from minerva.d1_words import D1Catalog, D1SearchProblem, search_words, sync_words
from minerva.filters import SearchFilters
from minerva.git_files import GitHome
from minerva.local_search import search_local
from minerva.metadata import Status
from minerva.record_domain import RecordInput
from minerva.saving import put_record as put_local_record
from minerva.search import Catalog, RecordHit
from minerva.store import open_session
from tests.d1_harness import LocalD1Database

COLLECTIONS = (note_collection(),)
D1_CATALOG = D1Catalog(searchable=("note",))
LOCAL_CATALOG = Catalog(searchable=("note",), git=GitHome())


def _make_note(
    key: str,
    *,
    title: str,
    text: str,
    kind: str = "feedback",
    status: str | None = None,
    project: str | None = None,
    day: date = date(2026, 11, 1),
    author: str | None = None,
    own: bool = False,
) -> RecordInput:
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


def test_every_filter_combination_matches_local_search(tmp_path: Path) -> None:
    """Every combination of kind, status, project, since, until, author, own, and workspace
    produces the exact same hit order and scores as `local_search.search_local`, with zero
    search-time writes or `records` scans."""
    d1_db = LocalD1Database(tmp_path / "d1.sqlite3")
    _ = d1_db.apply_migrations("store")
    second = date(2026, 11, 2)

    notes = [
        (
            idx,
            ws,
            _make_note(
                f"{kind}:n-{idx}",
                title=f"Note {idx}",
                text="Mint tea infusion." if idx % 2 == 0 else "Mint tea.",
                kind=kind,
                status=status,
                project=project,
                day=day,
                author=author,
                own=own,
            ),
        )
        for idx, (kind, status, project, day, (author, own), ws) in enumerate(
            product(
                ("feedback", "progress_log"),
                (None, "accepted", "superseded"),
                (None, "teahouse"),
                (date(2026, 11, 1), second),
                ((None, False), ("@AdaExample", True)),
                ("shared", "client"),
            )
        )
    ]

    try:
        local_dir = tmp_path / "local"
        local_dir.mkdir()
        with open_session(local_dir) as local_store:
            for idx, ws, note in notes:
                _ = put_local_record(
                    local_store.session,
                    note,
                    collections=COLLECTIONS,
                    request_key=f"r-{idx}",
                    workspace=ws,
                ).unwrap()
                _ = asyncio.run(
                    put_record(
                        d1_db,
                        note,
                        collections=COLLECTIONS,
                        request_key=f"r-{idx}",
                        workspace=ws,
                    )
                ).unwrap()

            # Index-on-save keeps _word_* up to date already; sync_words finds 0 stale rows.
            assert asyncio.run(sync_words(d1_db, searchable=("note",))) == 0

            for kind, status, project, since, until, author, own, workspaces in product(
                (None, "feedback", "progress_log"),
                (None, Status.ACCEPTED, Status.SUPERSEDED),
                (None, "teahouse"),
                (None, second),
                (None, second),
                (None, "adaexample"),
                (None, True, False),
                (None, ("shared",), ("client",)),
            ):
                asked = SearchFilters(
                    kind=kind,
                    status=status,
                    project=project,
                    since=since,
                    until=until,
                    author=author,
                    own=own,
                    workspaces=workspaces,
                )
                local_ans = search_local(
                    local_store.session,
                    catalog=LOCAL_CATALOG,
                    text="mint tea",
                    top_k=50,
                    filters=asked,
                ).unwrap()
                d1_ans = asyncio.run(
                    search_words(
                        d1_db,
                        catalog=D1_CATALOG,
                        text="mint tea",
                        top_k=50,
                        filters=asked,
                    )
                ).unwrap()

                local_pairs = [
                    (hit.record_id, hit.version, hit.score, hit.workspace)
                    for hit in local_ans.hits
                    if isinstance(hit, RecordHit)
                ]
                d1_pairs = [
                    (hit.record_id, hit.version, hit.score, hit.workspace) for hit in d1_ans.hits
                ]
                assert d1_pairs == local_pairs, f"mismatch for {asked}"
    finally:
        d1_db.close()


def test_phrases_diacritics_possessives_edits_deletes_and_refusals(tmp_path: Path) -> None:
    """Multi-word phrases (`O'Brien`), possessives (`visitor's`), diacritics (`café`), edits,
    deletes, empty queries, and filter refusals all match `local_search` immediately without
    calling `sync_words`."""
    db = LocalD1Database(tmp_path / "phrases.sqlite3")
    try:
        _ = db.apply_migrations("store")

        async def scenario() -> None:
            _ = (
                await put_record(
                    db,
                    _make_note(
                        "idea:obrien",
                        kind="idea",
                        title="O'Brien's Café",
                        text="The visitor's guide to brewing café oolong.",
                    ),
                    collections=COLLECTIONS,
                    request_key="k1",
                )
            ).unwrap()
            _ = (
                await put_record(
                    db,
                    _make_note(
                        "idea:separate",
                        kind="idea",
                        title="Separate words",
                        text="O appears here and Brien appears much later.",
                    ),
                    collections=COLLECTIONS,
                    request_key="k2",
                )
            ).unwrap()

            ans = (await search_words(db, catalog=D1_CATALOG, text="O'Brien", top_k=10)).unwrap()
            assert [h.record_id for h in ans.hits] == [1]

            ans_cafe = (
                await search_words(db, catalog=D1_CATALOG, text="cafe visitor's", top_k=10)
            ).unwrap()
            assert [h.record_id for h in ans_cafe.hits] == [1]

            empty = (await search_words(db, catalog=D1_CATALOG, text="!!!", top_k=10)).unwrap()
            assert empty.hits == ()

            # Edit updates _word_* atomically in the same batch; read-only search sees it immediately.
            _ = (
                await put_record(
                    db,
                    _make_note(
                        "idea:obrien",
                        kind="idea",
                        title="Changed",
                        text="Matcha powder only.",
                    ),
                    collections=COLLECTIONS,
                    request_key="k3",
                    expected_version=1,
                )
            ).unwrap()
            batches_before = db.batches_run
            after_edit = (
                await search_words(db, catalog=D1_CATALOG, text="O'Brien", top_k=10)
            ).unwrap()
            assert db.batches_run == batches_before + 1
            assert after_edit.hits == ()
            after_matcha = (
                await search_words(db, catalog=D1_CATALOG, text="matcha", top_k=10)
            ).unwrap()
            assert [(h.record_id, h.version) for h in after_matcha.hits] == [(1, 2)]

            # Delete removes record from _word_notes atomically in the same batch.
            _ = (
                await delete_record(
                    db,
                    "note",
                    key="idea:obrien",
                    collections=COLLECTIONS,
                    request_key="k4",
                    expected_version=2,
                )
            ).unwrap()
            after_del = (
                await search_words(db, catalog=D1_CATALOG, text="matcha", top_k=10)
            ).unwrap()
            assert after_del.hits == ()

            bad_ws = await search_words(
                db,
                catalog=D1_CATALOG,
                text="tea",
                top_k=10,
                filters=SearchFilters(workspaces=("missing_ws",)),
            )
            assert isinstance(bad_ws, Failure)
            assert bad_ws.failure().code == D1SearchProblem.UNKNOWN_WORKSPACE

            bad_col = await search_words(
                db,
                catalog=D1_CATALOG,
                text="tea",
                top_k=10,
                filters=SearchFilters(collection="other"),
            )
            assert isinstance(bad_col, Failure)
            assert bad_col.failure().code == D1SearchProblem.NOT_SEARCHABLE

            bad_kind = await search_words(
                db,
                catalog=D1_CATALOG,
                text="tea",
                top_k=10,
                filters=SearchFilters(kind="bogus_kind"),
            )
            assert isinstance(bad_kind, Failure)
            assert bad_kind.failure().code == D1SearchProblem.UNKNOWN_KIND

            bad_proj = await search_words(
                db,
                catalog=D1_CATALOG,
                text="tea",
                top_k=10,
                filters=SearchFilters(project="missing-project"),
            )
            assert isinstance(bad_proj, Failure)
            assert bad_proj.failure().code == D1SearchProblem.UNKNOWN_PROJECT

        asyncio.run(scenario())
    finally:
        db.close()


def test_interleaved_concurrent_sync_never_duplicates_fts5_rowids(tmp_path: Path) -> None:
    """When a concurrent sync or save advances `_word_meta.last_doc` between `sync_words`'s read
    and its write batch, the CAS guard rejects the stale batch and retries cleanly without writing
    duplicate FTS5 rowids or skewing BM25."""
    db = LocalD1Database(tmp_path / "sync_race.sqlite3")
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    try:
        _ = db.apply_migrations("store")
        n1 = _make_note("idea:one", kind="idea", title="First", text="Oolong tea steep.")
        n2 = _make_note("idea:two", kind="idea", title="Second", text="Oolong mint blend.")

        with open_session(local_dir) as local_store:
            _ = put_local_record(
                local_store.session, n1, collections=COLLECTIONS, request_key="l1"
            ).unwrap()
            _ = put_local_record(
                local_store.session, n2, collections=COLLECTIONS, request_key="l2"
            ).unwrap()

            async def scenario() -> None:
                _ = (await put_record(db, n1, collections=COLLECTIONS, request_key="r1")).unwrap()
                _ = (await put_record(db, n2, collections=COLLECTIONS, request_key="r2")).unwrap()
                # Simulate an imported store where _word_notes is empty while records exist.
                _ = db.connection.execute("DELETE FROM _word_notes")
                _ = db.connection.execute("INSERT INTO _word_fts (_word_fts) VALUES ('delete-all')")
                _ = db.connection.execute("UPDATE _word_meta SET last_doc = 0 WHERE id = 1")

                # Interleave a concurrent sync finishing right before sync_words's write batch.
                def concurrent_sync(target: LocalD1Database) -> None:
                    _ = target.connection.execute("UPDATE _word_meta SET last_doc = 1 WHERE id = 1")
                    _ = target.connection.execute(
                        "INSERT INTO _word_fts (rowid, text) VALUES (1, ?)",
                        ("First\n\nOolong tea steep.",),
                    )
                    _ = target.connection.execute(
                        'INSERT INTO _word_notes (id, doc, version, workspace, collection, "key", '
                        + "author, own, day, length) "
                        + "VALUES (1, 1, 1, 'shared', 'note', 'idea:one', '', 0, '2026-11-01', 4)"
                    )

                db.before_batch_at = (db.batches_run + 2, concurrent_sync)
                synced = await sync_words(db, searchable=("note",))
                assert synced == 1

                # Verify doc 1 was NOT written twice into _word_fts (tf of 'oolong' for doc 1 == 1).
                tf_row = db.connection.execute(
                    "SELECT count(*) FROM _word_places WHERE doc = 1 AND term = 'oolong'"
                ).fetchone()
                assert tf_row == (1,)

                # Verify exact BM25 parity with local_search after the interleaved sync.
                local_ans = search_local(
                    local_store.session, catalog=LOCAL_CATALOG, text="oolong", top_k=10
                ).unwrap()
                d1_ans = (
                    await search_words(db, catalog=D1_CATALOG, text="oolong", top_k=10)
                ).unwrap()
                local_pairs = [
                    (h.record_id, h.version, h.score, h.workspace)
                    for h in local_ans.hits
                    if isinstance(h, RecordHit)
                ]
                d1_pairs = [(h.record_id, h.version, h.score, h.workspace) for h in d1_ans.hits]
                assert d1_pairs == local_pairs

            asyncio.run(scenario())
    finally:
        db.close()


def test_sync_words_rebuilds_cleanly_when_spare_docs_exceeded(tmp_path: Path) -> None:
    """When `_word_meta.last_doc` exceeds `2 * kept + SPARE_DOCS`, `sync_words` rebuilds `_word_fts`
    with `delete-all` and resets `last_doc` cleanly."""
    db = LocalD1Database(tmp_path / "rebuild.sqlite3")
    try:
        _ = db.apply_migrations("store")

        async def scenario() -> None:
            _ = (
                await put_record(
                    db,
                    _make_note("idea:keep", kind="idea", title="Keep", text="Jasmine blossom."),
                    collections=COLLECTIONS,
                    request_key="r1",
                )
            ).unwrap()
            _ = (
                await put_record(
                    db,
                    _make_note(
                        "idea:keep", kind="idea", title="Keep", text="Jasmine blossom updated."
                    ),
                    collections=COLLECTIONS,
                    request_key="r2",
                    expected_version=1,
                )
            ).unwrap()
            # Simulate high stale doc churn past SPARE_DOCS and an unindexed edit.
            _ = db.connection.execute("UPDATE _word_meta SET last_doc = 5000 WHERE id = 1")
            _ = db.connection.execute("UPDATE _word_notes SET version = 1 WHERE id = 1")

            rebuilt = await sync_words(db, searchable=("note",))
            assert rebuilt == 1
            meta_row = db.connection.execute(
                "SELECT last_doc FROM _word_meta WHERE id = 1"
            ).fetchone()
            assert meta_row == (1,)
            ans = (await search_words(db, catalog=D1_CATALOG, text="jasmine", top_k=10)).unwrap()
            assert [(h.record_id, h.version) for h in ans.hits] == [(1, 2)]

        asyncio.run(scenario())
    finally:
        db.close()


def test_interleaved_saves_and_rebuild_preserve_parity(tmp_path: Path) -> None:
    """Interleaving (a) two concurrent saves of one note and (b) a real concurrent save between a
    rebuild's read and write never drops the newly saved note, never duplicates FTS5 rowids, and
    preserves exact BM25 parity with `local_search` (a read-only one-batch search has nothing to
    interleave)."""
    db = LocalD1Database(tmp_path / "interleave.sqlite3")
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    try:
        _ = db.apply_migrations("store")
        v1 = _make_note("idea:tea", kind="idea", title="Tea", text="Green sencha leaf.")
        v2_win = _make_note("idea:tea", kind="idea", title="Tea", text="Roasted hojicha tea.")
        v2_lose = _make_note("idea:tea", kind="idea", title="Tea", text="Stale loser matcha.")
        other = _make_note("idea:mint", kind="idea", title="Mint", text="Fresh garden mint tea.")

        with open_session(local_dir) as local_store:
            _ = put_local_record(
                local_store.session, v1, collections=COLLECTIONS, request_key="l1"
            ).unwrap()
            _ = put_local_record(
                local_store.session,
                v2_win,
                collections=COLLECTIONS,
                request_key="l2",
                expected_version=1,
            ).unwrap()
            _ = put_local_record(
                local_store.session, other, collections=COLLECTIONS, request_key="l3"
            ).unwrap()

            async def scenario() -> None:
                _ = (await put_record(db, v1, collections=COLLECTIONS, request_key="d1")).unwrap()

                # (a) Interleave two concurrent saves of idea:tea; loser must not pollute _word_fts.
                def winner_save(target: LocalD1Database) -> None:
                    _ = target.connection.execute(
                        "UPDATE records SET version = 2, text = ? WHERE id = 1", (v2_win.text,)
                    )
                    _ = target.connection.execute(
                        "UPDATE _word_meta SET last_doc = last_doc + 1 WHERE id = 1"
                    )
                    _ = target.connection.execute(
                        "INSERT INTO _word_fts (rowid, text) SELECT last_doc, ? FROM _word_meta WHERE id = 1",
                        (f"{v2_win.title}\n\n{v2_win.text}",),
                    )
                    _ = target.connection.execute(
                        """
                        UPDATE _word_notes
                        SET doc = (SELECT last_doc FROM _word_meta WHERE id = 1),
                            version = 2, length = 4
                        WHERE id = 1
                        """
                    )

                db.before_batch_at = (db.batches_run + 2, winner_save)
                loser = await put_record(
                    db, v2_lose, collections=COLLECTIONS, request_key="d-lose", expected_version=1
                )
                assert isinstance(loser, Failure)
                assert loser.failure().code == "version_conflict"
                assert (
                    await search_words(db, catalog=D1_CATALOG, text="matcha", top_k=10)
                ).unwrap().hits == ()

                # (b) Interleave a real save of idea:mint between rebuild's live read and write.
                # Without the CAS guard on _word_meta.last_doc, the stale rebuild overwrites the
                # index with only record 1 and drops idea:mint from search.
                _ = db.connection.execute("UPDATE _word_meta SET last_doc = 5000 WHERE id = 1")
                _ = db.connection.execute("UPDATE _word_notes SET version = 0 WHERE id = 1")

                def concurrent_save_during_rebuild(target: LocalD1Database) -> None:
                    _ = target.connection.execute(
                        """
                        INSERT INTO records (
                            workspace, collection, "key", title, text, data, own, content_sha,
                            version, indexed_version, created_at, updated_at, saved_by
                        ) VALUES (
                            'shared', 'note', 'idea:mint', 'Mint', 'Fresh garden mint tea.',
                            '{"effective_on":"2026-11-01","kind":"idea"}', 0, 'sha', 1, 0,
                            '2026-12-24T12:00:00+00:00', '2026-12-24T12:00:00+00:00', 'local'
                        )
                        """
                    )
                    _ = target.connection.execute(
                        "INSERT INTO record_tags (record_id, tag) VALUES (2, 'kind:idea')"
                    )
                    _ = target.connection.execute(
                        "UPDATE _word_meta SET last_doc = last_doc + 1 WHERE id = 1"
                    )
                    _ = target.connection.execute(
                        "INSERT INTO _word_fts (rowid, text) SELECT last_doc, ? FROM _word_meta WHERE id = 1",
                        ("Mint\n\nFresh garden mint tea.",),
                    )
                    _ = target.connection.execute(
                        """
                        INSERT INTO _word_notes (
                            id, doc, version, workspace, collection, "key", author, own, day, length
                        ) SELECT 2, last_doc, 1, 'shared', 'note', 'idea:mint', '', 0, '2026-11-01', 5
                        FROM _word_meta WHERE id = 1
                        """
                    )

                # Batch +1 is sync_words read, +2 is _rebuild_words live read, +3 is rebuild write.
                db.before_batch_at = (db.batches_run + 3, concurrent_save_during_rebuild)
                rebuilt = await sync_words(db, searchable=("note",))
                assert rebuilt == 2

                # Newly saved idea:mint MUST still be found after rebuild retries and completes.
                mint_ans = (
                    await search_words(db, catalog=D1_CATALOG, text="mint", top_k=10)
                ).unwrap()
                assert [h.record_id for h in mint_ans.hits] == [2]

                # Final parity check against local_search across both notes.
                local_ans = search_local(
                    local_store.session, catalog=LOCAL_CATALOG, text="tea", top_k=10
                ).unwrap()
                d1_ans = (await search_words(db, catalog=D1_CATALOG, text="tea", top_k=10)).unwrap()
                local_pairs = [
                    (h.record_id, h.version, h.score, h.workspace)
                    for h in local_ans.hits
                    if isinstance(h, RecordHit)
                ]
                d1_pairs = [(h.record_id, h.version, h.score, h.workspace) for h in d1_ans.hits]
                assert d1_pairs == local_pairs

            asyncio.run(scenario())
    finally:
        db.close()


def test_rebuild_after_import_plus_new_save_avoids_doc_unique_conflict(tmp_path: Path) -> None:
    """When an imported record (id=1) is unindexed and a later save (id=2) already holds `doc=1`,
    a rebuild clears `_word_notes` inside the CAS chain before inserting `doc=1..N` so it never
    fails with `UNIQUE constraint failed: _word_notes.doc`."""
    db = LocalD1Database(tmp_path / "post_import_rebuild.sqlite3")
    try:
        _ = db.apply_migrations("store")
        # Imported record id=1 has no _word_notes row yet and _word_meta.last_doc is still 0.
        _ = db.connection.execute(
            """
            INSERT INTO records (
                id, workspace, collection, "key", title, text, data, own, content_sha,
                version, indexed_version, created_at, updated_at, saved_by
            ) VALUES (
                1, 'shared', 'note', 'idea:imported', 'Imported', 'Bergamot earl grey.',
                '{"effective_on":"2026-11-01","kind":"idea"}', 0, 'sha', 1, 0,
                '2026-12-24T12:00:00+00:00', '2026-12-24T12:00:00+00:00', 'local'
            )
            """
        )
        _ = db.connection.execute(
            "INSERT INTO record_tags (record_id, tag) VALUES (1, 'kind:idea')"
        )

        # Save a new note (id=2) which gets doc=1 via index-on-save.
        saved = asyncio.run(
            put_record(
                db,
                _make_note("idea:after", kind="idea", title="After", text="Chamomile blossom."),
                collections=COLLECTIONS,
                request_key="after-import",
            )
        ).unwrap()
        assert saved["id"] == 2
        assert db.connection.execute("SELECT doc FROM _word_notes WHERE id = 2").fetchone() == (1,)

        # Force rebuild path: imported record id=1 will be assigned doc=1 while id=2 held doc=1.
        _ = db.connection.execute("UPDATE _word_meta SET last_doc = 5000 WHERE id = 1")
        rebuilt = asyncio.run(sync_words(db, searchable=("note",)))
        assert rebuilt == 2
        ans = asyncio.run(search_words(db, catalog=D1_CATALOG, text="bergamot", top_k=10)).unwrap()
        assert [h.record_id for h in ans.hits] == [1]
        ans2 = asyncio.run(
            search_words(db, catalog=D1_CATALOG, text="chamomile", top_k=10)
        ).unwrap()
        assert [h.record_id for h in ans2.hits] == [2]
    finally:
        db.close()


def test_sync_words_catches_up_more_than_300_stale_rows_without_false_race_error(
    tmp_path: Path,
) -> None:
    """Catching up 350 stale rows (> 6 chunks of 50, below `SPARE_DOCS` rebuild threshold) must
    succeed without counting won chunks as lost CAS races."""
    db = LocalD1Database(tmp_path / "many_stale.sqlite3")
    try:
        _ = db.apply_migrations("store")
        for idx in range(1, 351):
            _ = db.connection.execute(
                """
                INSERT INTO records (
                    id, workspace, collection, "key", title, text, data, own, content_sha,
                    version, indexed_version, created_at, updated_at, saved_by
                ) VALUES (
                    ?, 'shared', 'note', ?, ?, ?, '{"effective_on":"2026-11-01","kind":"idea"}',
                    0, 'sha', 1, 0, '2026-12-24T12:00:00+00:00', '2026-12-24T12:00:00+00:00', 'local'
                )
                """,
                (idx, f"idea:bulk-{idx:03d}", f"Note {idx}", f"Oolong blend {idx}"),
            )
            _ = db.connection.execute(
                "INSERT INTO record_tags (record_id, tag) VALUES (?, 'kind:idea')", (idx,)
            )

        synced = asyncio.run(sync_words(db, searchable=("note",)))
        assert synced == 350
        ans = asyncio.run(search_words(db, catalog=D1_CATALOG, text="oolong", top_k=10)).unwrap()
        assert len(ans.hits) == 10
    finally:
        db.close()
