"""Notes the workspace index tests save into one workspace or another."""

from returns.result import Success
from sqlalchemy.orm import Session

from lazar_library.saving import put_record
from lazar_library.store_records import RecordInput
from tests.host import LIBRARY

TEA = RecordInput(
    collection="note",
    key="idea:mint-tea",
    title="Mint tea",
    text="Offer mint tea after dinner.",
    data={"kind": "idea"},
)
ROSES = TEA.model_copy(update={"key": "idea:roses", "title": "Roses", "text": "Water the roses."})
DECISION = "# Search\n\nStatus: accepted\n\n## Choice\n\nMint tea stays on the menu.\n"


def save(session: Session, note: RecordInput, *, workspace: str) -> None:
    saved = put_record(
        session, note, collections=LIBRARY.collections, request_key=note.key, workspace=workspace
    )
    assert isinstance(saved, Success), saved
