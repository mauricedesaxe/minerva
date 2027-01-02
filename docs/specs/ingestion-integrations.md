# Minerva Data Ingestion Integrations Specification

Status: Accepted  
License: MITNC-1.0  
Date: 2027-01-02

## 1. Summary

Minerva stores versioned records in SQLite (`library_0003`) with portable SQL export/import for
Cloudflare D1 and serves them over MCP and CLI. This specification defines external knowledge-base
ingestion into a default searchable `source` collection (`minerva/sources.py`) with dual-route AI
enrichment:

- **Route B (Subscription AI, $0.00 API LLM spend):** Users process ingested documents through
  their own AI subscriptions over MCP (`ingest_save`, `ingest_pending`, `ingest_claim`,
  `ingest_submit`, `ingest_status`) or the local subscription CLI hook
  (`minerva ingest process --subscription codex|gemini|claude`, using zero local models).
- **Route A (API-based pricing):** Unattended background or CLI processing using Gemini
  (`gemini-3.5-flash-lite` default, $0.30/1M input and $2.50/1M output) or any OpenAI-compatible
  REST endpoint, strictly bounded by `DailyBudget` ($1.00/day default cap) and pausing cleanly in
  state `over_cap` when the daily cap is reached.

## 2. Accepted Design Selections

| Decision | Accepted choice | Rationale |
| --- | --- | --- |
| Connection surface | `/ingest` web setup page + CLI + MCP | Gives users browser setup and file drop beside CLI/MCP without hosting a central OAuth relay. |
| Sources scope | Notion, Google Docs, and Tier 1 (Obsidian/Markdown folders, PDF/Office/CSV files, web/YouTube URLs) | Covers primary team wikis, docs, vaults, PDFs and web captures across 5 incremental pull requests. |
| Binary originals & Notion images | Archive PDFs and 1-hour Notion images in S3/R2 (`asset:<sha256>`) | Preserves originals for future re-OCR while stripping expiring signed URLs from stored records. |
| License | MITNC-1.0 | Unchanged from Minerva baseline. |

## 3. Storage & Portability (`library_0003`)

- **Default `source` collection (`minerva/sources.py`):** Registered on `Library` with
  `searchable=True`, `needs_workspace=True`, and key format `<provider>:<external_id>` inside the
  existing 9 canonical baseline tables at Alembic revision `library_0003`. Zero baseline store
  migrations are required, so `minerva export` and `minerva import` remain lossless between local
  SQLite, Railway, and Cloudflare D1.
- **Deterministic `write_text`:** Places normalized source path, properties, and raw Markdown
  first (immediately word-searchable via `--mode local` at $0 model cost), followed by optional
  model-generated `summary`, `takeaways`, and `extracted_text` under provenance headings:
  `## AI summary (<model>, route A|B)`, `## AI takeaways (<model>, route A|B)`, and
  `## AI extracted text (<model>, route A|B)`. Any ATX or setext heading in raw source Markdown
  attempting to spoof those headings is escaped.
- **Reversible removal:** Unshared or trashed upstream documents update to `sync_state="removed"`,
  deriving tag `status:superseded`. Default search excludes `status:superseded` across local,
  keyword, and semantic modes without calling `delete_record`, so restored or re-shared documents
  re-sync cleanly without hitting permanent deleted-key refusal.
- **Server-side secret & queue isolation (`library.server.sqlite3`; `MINERVA_SERVER_DB` planned for Part 5 on Cloudflare Workers):**
  Connector credentials (sealed with AES-256-GCM under `MINERVA_SEAL_KEY` with AAD bound to
  `connector_id:provider:workspace`, with any webhook signing secret stored inside the sealed
  credentials), sync cursors, `ingest_jobs`, and `ingest_receipts` live exclusively in
  `library.server.sqlite3` outside `library.sqlite3` exports and backups.

## 4. Testable Requirements

1. `Library` registers default searchable collection `source` keyed `<provider>:<external_id>`
   with `needs_workspace=True` in the existing `library_0003` `records` table.
2. `SOURCES.write_text` writes raw source Markdown first, appends AI enrichment second under
   `## AI ... (<model>, route A|B)` headings, and escapes spoofed AI headings in source text.
3. Saving raw Markdown makes new documents immediately word-searchable (`--mode local`) before
   AI enrichment runs.
4. Trashed or unshared documents save `sync_state="removed"` and derive `status:superseded`;
   restored documents save `sync_state="active"` and return to default search.
5. Connector credentials are sealed with AES-256-GCM under `MINERVA_SEAL_KEY` in
   `library.server.sqlite3` and never appear in portable SQL exports.
6. Route A supports Gemini (`gemini-3.5-flash-lite` default) and OpenAI-compatible REST endpoints,
   reserves conservative cost atomically in `DailyBudget` before each call, and pauses jobs in
   state `over_cap` when the daily limit is reached.
7. Route B exposes `ingest_save`, `ingest_pending`, `ingest_claim`, `ingest_submit`, and
   `ingest_status` over MCP with 5-minute leases and `record_version` guards, plus
   `minerva ingest process --subscription codex|gemini|claude` using zero local models.
8. A committed bounded formal state-machine check verifies: at most one active lease per job,
   expired-lease reclaim, stale `record_version` rejection, and idempotent `request_key` replay.
9. Unchanged raw source content SHA-256 skips re-enrichment and preserves existing AI fields.
10. Notion connector (Part 2) uses API `2026-12-01` `GET /v1/pages/{id}/markdown` (with
    `include_transcript=true`), `POST /v1/data_sources/{id}/query`, internal tokens, OAuth 2.0,
    ZIP backfills, `Retry-After` pacing, and HMAC-SHA256 webhook verification.
11. Google Docs connector (Part 3) uses Service Account sharing, `drive.file` Picker, public
    `.md` export links, `files.export?mimeType=text/markdown`, `documents.get?includeTabsContent=true`
    for multi-tab docs, and `changes.list` delta sync.
12. Tier 1 local/web ingestion (Part 4) imports Obsidian/Markdown folders, PDF/DOCX/PPTX/CSV
    files (with 10,000-entry and 100 MB archive limits), and web/YouTube URLs (blocking private,
    loopback, and tailnet addresses).
13. Strict Pydantic v2 models validate every external API response, webhook, file boundary, and
    MCP submission.

## 5. Incremental Delivery Plan

1. **Part 1 (`source-and-dual-processing`):** `minerva/sources.py`, `connectors` and
   `ingest_jobs` in `library.server.sqlite3`, Route A API processing, Route B MCP tools and
   subscription CLI hook, bounded state-machine check, and this specification.
2. **Part 2 (`notion-connector`):** Notion API `2026-12-01` sync, ZIP import, webhooks, and
   S3/R2 archiving for expiring Notion media.
3. **Part 3 (`google-docs-connector`):** Google Docs/Drive Service Account & `drive.file` sync,
   multi-tab rendering, and `changes.list` delta sync.
4. **Part 4 (`files-obsidian-web`):** Obsidian vaults, PDF/Office/CSV extraction with S3/R2
   archiving, and web/YouTube ingestion with SSRF guards.
5. **Part 5 (`cloudflare-and-setup-ui`):** `/ingest` browser setup & file-drop page and
   Cloudflare Workers/Workflows integration.
