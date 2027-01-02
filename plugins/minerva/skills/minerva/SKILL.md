---
name: minerva
description: Search Minerva's note and source collections before starting new research or making decisions, filter by project, kind, status, and workspaces, and read first with expected_version and request_key on every save or delete.
---

# Minerva

Use Minerva as your shared, versioned knowledge store for notes, ingested sources, and Git-backed project documents.

## Before starting new research or decisions

1. Always call `search` first before starting new research, repeating an investigation, or proposing a decision.
2. Search across both the `note` and `source` collections by default, or narrow with `collection: "note"` or `collection: "source"` when you know which one you need.
3. Combine filters to keep results focused:
   - `project`: narrow to one project slug (for example `"minerva"` or `"teahouse"`).
   - `kind`: narrow `note` records by kind (`idea`, `research`, `feedback`, `progress_log`, or a host-defined kind).
   - `status`: narrow by `draft`, `accepted`, `superseded`, or `retired`.
   - `workspaces`: list one or more workspace names when the library separates personal, team, or project spaces.
   - `tag`, `author`, `since`, `until`: narrow by labels, content author, or date window.
4. Default search excludes `progress_log` notes, `superseded` notes, and removed `source` records (`sync_state: "removed"`). Pass `kind: "progress_log"` or `status: "superseded"` explicitly when you want historical or superseded records.
5. Check `index_status` if you need to know whether semantic search is configured or whether local word search (`mode: "local"`) is the default.

## Reading, saving, and deleting safely

1. **Read first before editing or deleting.** Call `read` with `collection`, `key` (and `workspace` when ambiguous) to get the full current record and its `version`.
2. **Always pass `expected_version` on writes:**
   - Use `expected_version: 0` when creating a brand-new record so you do not overwrite an existing key by mistake.
   - Use the `version` returned by `read` when updating or deleting an existing record. If you receive `version_conflict`, `read` again, merge your change, and retry with the new `expected_version`.
3. **Always pass a deterministic `request_key`:**
   - Choose a unique, meaningful `request_key` per logical write (for example `"save-auth-research-v2"`). If a call times out or its reply is lost, retry the exact same write with the same `request_key` so it is never duplicated.
4. **Save the whole record text.** Every `save` creates a new version and keeps all earlier versions readable via `versions` and `read(version=...)`.
5. **Follow key and metadata conventions:**
   - `note` keys start with their kind: `<kind>:<slug>` (for example `research:agent-onboarding`, `idea:mint-tea`, `feedback:cli-flags`).
   - Include `data.kind`, and set `data.project`, `data.status`, and `data.effective_on` when known.
   - `source` records hold normalized external documents (`provider:<external_id>`) written via `ingest_save` (with raw Markdown searchable immediately and optional AI enrichment under provenance headings).
