"""What a collection is, and the library's own one: notes."""

import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, JsonValue, ValidationError
from returns.result import Failure, Result, Success

from minerva.metadata import (
    NOTE_FIELDS,
    NOTE_KINDS,
    NoteFields,
    NoteKinds,
    note_model,
    note_tags,
)
from minerva.record_domain import RecordFailure, RecordInput, workspace_problem
from minerva.workspaces import SHARED

NOTE = "note"

type Data = dict[str, JsonValue]


@dataclass(frozen=True)
class Collection:
    name: str
    key_pattern: str
    description: str
    model: type[BaseModel]
    """What `data` holds."""
    searchable: bool = True
    guarded: bool = False
    """Every write must name the version it replaces."""
    needs_workspace: bool = False
    """Every write must name its workspace, rather than fall into `shared`."""
    tags: tuple[str, ...] = ()
    """The tag forms its records carry, for a guide."""
    rules: tuple[str, ...] = ()
    """What a save enforces or derives beyond the key pattern and schema, for a guide."""
    key_fits: Callable[[RecordInput, Data], bool] | None = None
    """Whether the key repeats what the record says of itself."""
    refuse_tags: Callable[[Sequence[str], Data], str | None] | None = None
    """Why the caller's own tags are refused, or None."""
    derive_tags: Callable[[RecordInput, Data], tuple[tuple[str, ...], list[str]]] | None = None
    """The tag prefixes the typed data owns, and the tags it sets for them."""
    write_text: Callable[[RecordInput, Data], Result[str, str]] | None = None
    """The text a save writes from the typed data, or why it refuses the record."""

    def validate(self, data: Data) -> Result[Data, str]:
        try:
            record = self.model.model_validate_json(json.dumps(data))
        except ValidationError as error:
            return Failure(str(error))
        return Success(record.model_dump(mode="json", by_alias=True))


def note_collection(kinds: NoteKinds = NOTE_KINDS, fields: NoteFields | None = None) -> Collection:
    fields = fields or NoteFields()
    return Collection(
        name=NOTE,
        key_pattern=kinds.key_pattern,
        description="Stored note or report",
        model=note_model(kinds, fields),
        tags=("kind:<kind>", "project:<project>", "status:<status>"),
        rules=(
            f"`data.kind` is one of {', '.join(f'`{name}`' for name in kinds.names)}. Decisions, "
            + "specs and stories stay in their project's Git files; a save refuses them.",
            "The key starts with the kind.",
            *(
                f"A `{prefix}:` key may also hold `{kind}`, so a note keeps its key when its kind "
                + "is corrected."
                for kind, prefix in kinds.also_under.items()
            ),
            *_field_rules(fields),
            "A save writes the `kind:`, `project:` and `status:` tags from the typed fields, and "
            + "refuses a `status:` tag without `data.status`.",
            "`data.effective_on` is the day the content holds from, which listing and search use."
            if "effective_on" in fields.required
            else "`data.effective_on` is the day the content holds from. Without it, listing and "
            + "search use `occurred_at`, then the day the note was saved.",
            "Search leaves out hidden kinds and `superseded` notes unless `kind` or `status` asks "
            + "for them.",
        ),
        key_fits=kinds.key_fits,
        refuse_tags=fields.tag_refusal,
        derive_tags=note_tags,
    )


def _field_rules(fields: NoteFields) -> Iterator[str]:
    required = [f"`data.{name}`" for name in NOTE_FIELDS if name in fields.required]
    if required:
        listed = ", ".join(required[:-1]) + " or " if len(required) > 1 else ""
        yield f"A save refuses a note without {listed}{required[-1]}."
    if fields.projects is not None:
        names = ", ".join(f"`{name}`" for name in fields.projects)
        yield f"`data.project` and a `project:` tag name one of {names}."


def validate_put(
    value: RecordInput,
    *,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    workspace: str | None = None,
) -> Result[tuple[RecordInput, str], RecordFailure]:
    """Pure-Python collection validation and shaping for a record save; returns `(shaped, workspace)`."""
    definition = _collection_definition(collections, value.collection)
    if isinstance(definition, RecordFailure):
        return Failure(definition)
    place = _admitted_workspace(
        definition, value, expected_version=expected_version, workspace=workspace
    )
    if isinstance(place, RecordFailure):
        return Failure(place)
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    shaped = _shaped_record(definition, value)
    if isinstance(shaped, RecordFailure):
        return Failure(shaped)
    return Success((shaped, place))


def validate_delete(
    collection: str,
    *,
    collections: Sequence[Collection],
    request_key: str,
    expected_version: int | None = None,
    workspace: str | None = None,
) -> Result[str, RecordFailure]:
    """Pure-Python collection validation for a record delete; returns the resolved workspace."""
    definition = _collection_definition(collections, collection)
    if isinstance(definition, RecordFailure):
        return Failure(definition)
    if definition.guarded and expected_version is None:
        return Failure(
            RecordFailure(
                code="guarded", message="This collection needs the version the delete replaces."
            )
        )
    place = _resolved_workspace(definition, workspace)
    if isinstance(place, RecordFailure):
        return Failure(place)
    if not request_key:
        return Failure(RecordFailure(code="invalid_request", message="A request key is required."))
    return Success(place)


def _collection_definition(
    collections: Sequence[Collection], name: str
) -> Collection | RecordFailure:
    definition = next((item for item in collections if item.name == name), None)
    if definition is None:
        return RecordFailure(code="unknown_collection", message=f"There is no collection {name!r}.")
    return definition


def _admitted_workspace(
    definition: Collection,
    value: RecordInput,
    *,
    expected_version: int | None,
    workspace: str | None,
) -> str | RecordFailure:
    if re.fullmatch(definition.key_pattern, value.key) is None:
        return RecordFailure(
            code="invalid_key", message=f"The key does not match {definition.key_pattern}"
        )
    if definition.guarded and expected_version is None:
        return RecordFailure(
            code="guarded", message="This collection needs the version the write replaces."
        )
    place = _resolved_workspace(definition, workspace)
    if isinstance(place, RecordFailure):
        return place
    refused = workspace_problem(place)
    return place if refused is None else refused


def _shaped_record(definition: Collection, value: RecordInput) -> RecordInput | RecordFailure:
    parsed = definition.validate(value.data)
    if isinstance(parsed, Failure):
        return RecordFailure(code="invalid_data", message=parsed.failure())
    data = parsed.unwrap()
    if definition.key_fits is not None and not definition.key_fits(value, data):
        return RecordFailure(
            code="invalid_key", message="The key does not match the record's identity."
        )
    reason = None if definition.refuse_tags is None else definition.refuse_tags(value.tags, data)
    if reason is not None:
        return RecordFailure(code="refused", message=reason)
    text = (
        Success(value.text) if definition.write_text is None else definition.write_text(value, data)
    )
    if isinstance(text, Failure):
        return RecordFailure(code="refused", message=text.failure())
    tags = _derived_tags(definition, value, data=data)
    return value.model_copy(update={"data": data, "tags": tags, "text": text.unwrap()})


def _resolved_workspace(definition: Collection, workspace: str | None) -> str | RecordFailure:
    if workspace is not None:
        return workspace
    if definition.needs_workspace:
        return RecordFailure(
            code="workspace_required", message="This collection needs the workspace named."
        )
    return SHARED


def _derived_tags(
    definition: Collection, value: RecordInput, *, data: dict[str, JsonValue]
) -> tuple[str, ...]:
    if definition.derive_tags is None:
        return value.tags
    owned, derived = definition.derive_tags(value, data)
    kept = [tag for tag in value.tags if not tag.startswith(owned)]
    return tuple(sorted({*kept, *derived}))
