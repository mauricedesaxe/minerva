"""Sources: ingested external documents (Notion, Google Docs, vaults, files, web, calls, repos)
stored in the existing `library_0003` `records` table with zero baseline migrations.

`SOURCES.write_text` deterministically writes normalized source Markdown and properties first
(immediately word-searchable at $0 model cost), followed by optional model-generated summary,
takeaways and extracted text under `## AI ... (<model>, route A|B)` provenance headings. Any line
in raw source text that tries to spoof those AI headings is escaped. Unshared or trashed upstream
documents save `sync_state="removed"`, deriving `status:superseded` so default search hides them
while restored documents can re-sync without hitting permanent delete refusal.
"""

import hashlib
import json
import re
from collections.abc import Iterator, Sequence
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from returns.result import Failure, Result, Success

from minerva.captures import MediaRef, Name, Provenance, Text
from minerva.collections import Collection, Data
from minerva.metadata import STATUS_TAG, Status
from minerva.store_records import RecordInput

SOURCE = "source"
PROVIDER_TAG = "provider:"

SourceProvider = Literal["notion", "gdocs", "obsidian", "file", "web"]
SyncState = Literal["active", "removed"]

_PROVIDERS = "notion|gdocs|obsidian|file|web"
_EXTERNAL_ID = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}"
ExternalId = Annotated[str, StringConstraints(pattern=rf"^{_EXTERNAL_ID}$")]
SourceRevision = Annotated[str, StringConstraints(min_length=1, max_length=200)]
SourceBody = Annotated[str, StringConstraints(max_length=2_000_000)]
PropertyValue = str | int | float | bool | None

_REFUSED_SCHEMES = frozenset({"http", "https", "ftp", "file", "data", "blob", "s3", "r2"})
_UNDERLINE = re.compile(r"^\s*[=-]+\s*$")
_SPOOFED_AI_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+)?AI\s+(?:summary|takeaways|extracted\s+text)\s*\(",
    re.IGNORECASE,
)


class _Model(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourceEnrichment(_Model):
    """Model-generated enrichment kept strictly separate from raw source text."""

    summary: Text | None = None
    takeaways: tuple[Text, ...] = ()
    extracted_text: Text | None = None

    @property
    def empty(self) -> bool:
        return self.summary is None and not self.takeaways and self.extracted_text is None


class SourceDocument(_Model):
    """Typed payload for a record in the `source` collection."""

    provider: SourceProvider
    external_id: ExternalId
    source_revision: SourceRevision
    sync_state: SyncState = "active"
    path: tuple[Name, ...] = ()
    body_markdown: SourceBody = ""
    properties: dict[str, PropertyValue] = Field(default_factory=dict)
    asset_ref: MediaRef | None = None
    machine: SourceEnrichment = SourceEnrichment()
    provenance: Provenance | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not self.machine.empty and self.provenance is None:
            raise ValueError("model enrichment needs its provenance")
        if self.asset_ref is not None and self.asset_ref.split(":", 1)[0] in _REFUSED_SCHEMES:
            raise ValueError("asset_ref is an opaque reference, never a URL")
        return self

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.external_id}"


def source_content_sha(title: str, doc: SourceDocument) -> str:
    """Deterministic SHA-256 of raw source content (excluding AI enrichment and provenance)."""
    payload = {
        "title": title,
        "body_markdown": doc.body_markdown,
        "path": list(doc.path),
        "properties": doc.properties,
        "asset_ref": doc.asset_ref,
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def source_text(doc: SourceDocument) -> str:
    """Render searchable text: normalized source Markdown and properties first, then model
    enrichment under provenance headings."""
    parts: list[str] = []
    header_lines = list(_metadata_lines(doc))
    if header_lines:
        parts.append("\n".join(header_lines))
    escaped_body = escape_source_markdown(doc.body_markdown).strip()
    if escaped_body:
        parts.append(escaped_body)
    parts.extend(_enrichment_sections(doc))
    return "\n\n".join(parts)


def escape_source_markdown(markdown: str) -> str:
    """Escape any line in source Markdown that attempts to spoof an AI provenance heading,
    whether as an ATX heading (`## AI summary (...)`) or a setext heading followed by `===`/`---`."""
    if not markdown:
        return ""
    raw_lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    prev_spoofed = False
    for line in raw_lines:
        if _SPOOFED_AI_HEADING.match(line):
            out.append(f"\\{line.lstrip()}")
            prev_spoofed = True
            continue
        if prev_spoofed and _UNDERLINE.match(line):
            out.append(f"\\{line.lstrip()}")
            prev_spoofed = False
            continue
        out.append(line)
        prev_spoofed = False
    return "\n".join(out)


def _metadata_lines(doc: SourceDocument) -> Iterator[str]:
    if doc.path:
        yield f"Path: {' / '.join(_safe_inline(segment) for segment in doc.path)}"
    for key in sorted(doc.properties):
        value = doc.properties[key]
        if value is not None:
            yield f"{_safe_inline(key)}: {_safe_inline(str(value))}"


def _enrichment_sections(doc: SourceDocument) -> Iterator[str]:
    if doc.machine.empty or doc.provenance is None:
        return
    by = f" ({doc.provenance.model}, route {doc.provenance.route.upper()})"
    if doc.machine.summary is not None:
        yield f"## AI summary{by}\n\n{escape_source_markdown(doc.machine.summary).strip()}"
    if doc.machine.takeaways:
        items = "\n".join(f"- {_safe_inline(item)}" for item in doc.machine.takeaways)
        yield f"## AI takeaways{by}\n\n{items}"
    if doc.machine.extracted_text is not None:
        extracted = escape_source_markdown(doc.machine.extracted_text).strip()
        yield f"## AI extracted text{by}\n\n{extracted}"


def _safe_inline(text: str) -> str:
    flat = " ".join(text.split())
    if flat.startswith("#") or _UNDERLINE.fullmatch(flat) or _SPOOFED_AI_HEADING.match(flat):
        return f"\\{flat}"
    return flat


def _write_text(value: RecordInput, data: Data) -> Result[str, str]:
    text = source_text(SourceDocument.model_validate_json(json.dumps(data)))
    if value.text not in ("", text):
        return Failure("A source's text is written from its data. Send it empty.")
    return Success(text)


def _key_fits(value: RecordInput, data: Data) -> bool:
    return value.key == f"{data['provider']}:{data['external_id']}"


def _refuse_tags(tags: Sequence[str], data: Data) -> str | None:
    expected_provider = f"{PROVIDER_TAG}{data['provider']}"
    for tag in tags:
        if tag.startswith(STATUS_TAG):
            return "A source's status tag is derived from data.sync_state."
        if tag.startswith(PROVIDER_TAG) and tag != expected_provider:
            return f"The tag {tag} names another provider."
    return None


def _derive_tags(_value: RecordInput, data: Data) -> tuple[tuple[str, ...], list[str]]:
    derived = [f"{PROVIDER_TAG}{data['provider']}"]
    if data.get("sync_state") == "removed":
        derived.append(f"{STATUS_TAG}{Status.SUPERSEDED}")
    return (PROVIDER_TAG, STATUS_TAG), derived


SOURCES = Collection(
    name=SOURCE,
    key_pattern=rf"^(?:{_PROVIDERS}):{_EXTERNAL_ID}$",
    description="An external document ingested from Notion, Google Docs, vaults, files, web or repos",
    model=SourceDocument,
    searchable=True,
    needs_workspace=True,
    tags=(f"{PROVIDER_TAG}<provider>", f"{STATUS_TAG}superseded (when removed)"),
    rules=(
        "The key is `<data.provider>:<data.external_id>`.",
        "Send `text` empty: the save writes raw source Markdown and properties first, then "
        + "optional AI summary, takeaways and extracted text under `## AI ... (<model>, route A|B)` "
        + "headings.",
        "Unshared or trashed documents save `sync_state='removed'`, which derives "
        + "`status:superseded` to hide them from default search while keeping the key reusable.",
        "`data.asset_ref`, when set, is an opaque reference (never an expiring signed URL).",
    ),
    key_fits=_key_fits,
    refuse_tags=_refuse_tags,
    derive_tags=_derive_tags,
    write_text=_write_text,
)
"""Default searchable collection for ingested external sources."""
