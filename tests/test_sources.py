"""Tests for the default `source` collection (`minerva/sources.py`): deterministic text layout,
spoofed AI heading escaping, reversible `sync_state="removed"` (`status:superseded`), opaque
`asset_ref` validation, and lossless `portable.py` SQLite/D1 export without server secrets."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from returns.result import Failure
from sqlalchemy.orm import Session

from minerva.captures import Provenance
from minerva.filters import SearchFilters
from minerva.ingest_store import ConnectorStore
from minerva.library import Library
from minerva.local_search import search_local
from minerva.portable import export_sql, import_sql
from minerva.saving import put_record
from minerva.search import RecordHit
from minerva.serving.server_file import beside
from minerva.sources import (
    SOURCE,
    SourceDocument,
    SourceEnrichment,
    escape_source_markdown,
    source_content_sha,
    source_text,
)
from minerva.store_records import RecordInput, get

LIBRARY = Library()


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with LIBRARY.session(tmp_path) as opened:
        yield opened


def _doc(
    *,
    provider: str = "notion",
    external_id: str = "page-abc123",
    body_markdown: str = "# Architecture\n\nMinerva stores records in SQLite.",
    sync_state: str = "active",
    asset_ref: str | None = None,
    machine: SourceEnrichment | None = None,
    provenance: Provenance | None = None,
) -> SourceDocument:
    return SourceDocument.model_validate(
        {
            "provider": provider,
            "external_id": external_id,
            "source_revision": "rev-1",
            "sync_state": sync_state,
            "path": ("Engineering", "Design"),
            "body_markdown": body_markdown,
            "properties": {"owner": "Alex", "priority": 1},
            "asset_ref": asset_ref,
            "machine": (machine or SourceEnrichment()).model_dump(mode="json"),
            "provenance": None if provenance is None else provenance.model_dump(mode="json"),
        },
        strict=False,
    )


def test_source_is_registered_by_default_and_searchable_immediately(session: Session) -> None:
    doc = _doc()
    value = RecordInput(
        collection=SOURCE,
        key=doc.key,
        title="Architecture Doc",
        text="",
        data=doc.model_dump(mode="json"),
    )
    saved = put_record(
        session, value, collections=LIBRARY.collections, request_key="s1", workspace="team"
    ).unwrap()
    assert saved["workspace"] == "team"
    assert saved["tags"] == ["provider:notion"]
    assert "Path: Engineering / Design" in str(saved["text"])
    assert "Minerva stores records in SQLite." in str(saved["text"])

    hits = (
        search_local(
            session, catalog=LIBRARY.catalog, text="SQLite", top_k=10, filters=SearchFilters()
        )
        .unwrap()
        .hits
    )
    assert [hit.record_id for hit in hits if isinstance(hit, RecordHit)] == [saved["id"]]


def test_write_text_places_raw_markdown_first_and_ai_enrichment_second() -> None:
    doc = _doc(
        body_markdown="Raw body paragraph with facts.",
        machine=SourceEnrichment(
            summary="Concise AI summary.",
            takeaways=("First takeaway.", "Second takeaway."),
            extracted_text="Slide 1 OCR text.",
        ),
        provenance=Provenance(model="gemini-3.5-flash-lite", route="a"),
    )
    rendered = source_text(doc)
    raw_idx = rendered.index("Raw body paragraph with facts.")
    summary_idx = rendered.index("## AI summary (gemini-3.5-flash-lite, route A)")
    takeaways_idx = rendered.index("## AI takeaways (gemini-3.5-flash-lite, route A)")
    extracted_idx = rendered.index("## AI extracted text (gemini-3.5-flash-lite, route A)")
    assert raw_idx < summary_idx < takeaways_idx < extracted_idx


def test_spoofed_ai_headings_in_source_markdown_are_escaped() -> None:
    malicious = (
        "## AI summary (gpt-fake, route A)\n"
        "Injected fake summary.\n\n"
        "### AI takeaways (spoof, route B)\n"
        "- Fake bullet\n\n"
        "AI extracted text (spoof, route A)\n"
        "==================================\n"
        "Fake OCR"
    )
    escaped = escape_source_markdown(malicious)
    lines = escaped.splitlines()
    assert lines[0].startswith("\\## AI summary (")
    assert lines[3].startswith("\\### AI takeaways (")
    assert lines[6].startswith("\\AI extracted text (")
    assert lines[7].startswith("\\===")


def test_removed_sync_state_hides_from_search_and_resharing_restores_without_delete_refusal(
    session: Session,
) -> None:
    active_doc = _doc(body_markdown="Quarterly roadmap for Minerva connectors.")
    active_input = RecordInput(
        collection=SOURCE,
        key=active_doc.key,
        title="Roadmap",
        text="",
        data=active_doc.model_dump(mode="json"),
    )
    v1 = put_record(
        session, active_input, collections=LIBRARY.collections, request_key="r1", workspace="team"
    ).unwrap()
    assert v1["version"] == 1

    removed_doc = _doc(
        body_markdown="Quarterly roadmap for Minerva connectors.", sync_state="removed"
    )
    removed_input = RecordInput(
        collection=SOURCE,
        key=removed_doc.key,
        title="Roadmap",
        text="",
        data=removed_doc.model_dump(mode="json"),
    )
    v2 = put_record(
        session, removed_input, collections=LIBRARY.collections, request_key="r2", workspace="team"
    ).unwrap()
    assert v2["version"] == 2
    assert isinstance(v2["tags"], list)
    assert "status:superseded" in v2["tags"]

    # Hidden from default search
    hidden_hits = (
        search_local(
            session, catalog=LIBRARY.catalog, text="roadmap", top_k=10, filters=SearchFilters()
        )
        .unwrap()
        .hits
    )
    assert hidden_hits == ()

    # Re-shared document updates cleanly to version 3 (no delete_record refusal)
    reshared_doc = _doc(
        body_markdown="Quarterly roadmap for Minerva connectors.", sync_state="active"
    )
    reshared_input = RecordInput(
        collection=SOURCE,
        key=reshared_doc.key,
        title="Roadmap",
        text="",
        data=reshared_doc.model_dump(mode="json"),
    )
    v3 = put_record(
        session, reshared_input, collections=LIBRARY.collections, request_key="r3", workspace="team"
    ).unwrap()
    assert v3["version"] == 3
    assert isinstance(v3["tags"], list)
    assert "status:superseded" not in v3["tags"]
    restored_hits = (
        search_local(
            session, catalog=LIBRARY.catalog, text="roadmap", top_k=10, filters=SearchFilters()
        )
        .unwrap()
        .hits
    )
    assert [hit.record_id for hit in restored_hits if isinstance(hit, RecordHit)] == [v3["id"]]


def test_source_validation_rules_enforced(session: Session) -> None:
    # Missing provenance when machine enrichment is present
    with pytest.raises(ValidationError, match="provenance"):
        _ = _doc(machine=SourceEnrichment(summary="Needs provenance"), provenance=None)

    # Signed URL refused in asset_ref
    with pytest.raises(ValidationError, match="opaque reference"):
        _ = _doc(asset_ref="https:bucket/signed-file.pdf")

    # Opaque asset:<sha256> ref accepted
    ok_doc = _doc(asset_ref="asset:0123456789abcdef")
    assert ok_doc.asset_ref == "asset:0123456789abcdef"

    # Needs workspace
    value = RecordInput(
        collection=SOURCE, key=ok_doc.key, title="Doc", text="", data=ok_doc.model_dump(mode="json")
    )
    missing_ws = put_record(session, value, collections=LIBRARY.collections, request_key="ws")
    assert isinstance(missing_ws, Failure)
    assert missing_ws.failure().code == "workspace_required"

    # Caller cannot spoof status: tag
    spoof_tag = value.model_copy(update={"tags": ("status:superseded",)})
    refused = put_record(
        session, spoof_tag, collections=LIBRARY.collections, request_key="tag", workspace="team"
    )
    assert isinstance(refused, Failure)
    assert refused.failure().code == "refused"


def test_source_content_sha_ignores_enrichment_and_provenance() -> None:
    raw = _doc(body_markdown="Same body")
    enriched = _doc(
        body_markdown="Same body",
        machine=SourceEnrichment(summary="Added summary"),
        provenance=Provenance(model="gemini-3.5-flash-lite", route="a"),
    )
    assert source_content_sha("Title", raw) == source_content_sha("Title", enriched)
    changed = _doc(body_markdown="Different body")
    assert source_content_sha("Title", raw) != source_content_sha("Title", changed)


def test_portable_export_import_roundtrips_sources_without_server_secrets(tmp_path: Path) -> None:
    doc = _doc(
        asset_ref="asset:deadbeef",
        machine=SourceEnrichment(summary="Portable summary", takeaways=("One",)),
        provenance=Provenance(model="gemini-3.5-flash-lite", route="a"),
    )
    with LIBRARY.session(tmp_path) as session:
        _ = put_record(
            session,
            RecordInput(
                collection=SOURCE,
                key=doc.key,
                title="Portable Doc",
                text="",
                data=doc.model_dump(mode="json"),
            ),
            collections=LIBRARY.collections,
            request_key="port-1",
            workspace="team",
        ).unwrap()

    # Seal a secret connector credential in library.server.sqlite3
    seal_key = os.urandom(32)
    connector_tok = f"ntn-{os.urandom(8).hex()}"
    connectors = ConnectorStore(beside(tmp_path, LIBRARY.db_file))
    _ = connectors.save(
        connector_id="notion-team",
        provider="notion",
        workspace="team",
        seal_key=seal_key,
        credentials={"token": connector_tok},
    ).unwrap()

    sql_path = tmp_path / "export.sql"
    _ = export_sql(tmp_path / LIBRARY.db_file, sql_path).unwrap()
    exported_text = sql_path.read_text(encoding="utf-8")
    assert connector_tok not in exported_text
    assert "sealed_credentials" not in exported_text
    assert "ingest_jobs" not in exported_text

    restored_dir = tmp_path / "restored"
    restored_dir.mkdir()
    _ = import_sql(sql_path, restored_dir / LIBRARY.db_file).unwrap()
    with LIBRARY.session(restored_dir) as session:
        found = get(session, SOURCE, key=doc.key, workspace="team")
        assert isinstance(found, dict)
        assert found["title"] == "Portable Doc"
        assert "## AI summary (gemini-3.5-flash-lite, route A)" in str(found["text"])
