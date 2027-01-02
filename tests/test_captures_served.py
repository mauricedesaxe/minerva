"""Captures over MCP: the served save and delete refuse a capture without its workspace, while a
note without one still lands in `shared`, and the save tool's guide names the rule."""

from pathlib import Path

from pydantic import BaseModel

from minerva.captures import CAPTURES
from minerva.library import Library
from tests.served import TEA, Json, serving, token_for

LIBRARY = Library(extra=(CAPTURES,))
MOMENT: Json = {
    "collection": "capture",
    "key": "rec-7f3a/export-csv",
    "title": "Export CSV stays grey",
    "text": "",
    "data": {
        "capture": "rec-7f3a",
        "moment": "export-csv",
        "source": "recording",
        "revision": 2,
        "span": {"start_ms": 16000, "end_ms": 19500},
        "media": "lucid:rec-7f3a/rev-2/at-17000",
        "speech": [{"start_ms": 17000, "end_ms": 18400, "text": "It's still grey."}],
        "provenance": {"model": "gemini-3.5-flash-lite", "route": "a"},
    },
}


class _Tool(BaseModel):
    name: str
    description: str


class _Tools(BaseModel):
    tools: list[_Tool]


class _Listed(BaseModel):
    result: _Tools


GONE: Json = {"collection": "capture", "key": "rec-7f3a/export-csv", "request_key": "gone"}


def test_a_served_capture_names_its_workspace_and_a_note_still_needs_none(tmp_path: Path) -> None:
    with serving(tmp_path, library=LIBRARY) as caller:
        token = token_for(tmp_path, "ada")
        unnamed = caller.call(token, "save", arguments=MOMENT | {"request_key": "nowhere"})
        assert unnamed.error == "workspace_required: This collection needs the workspace named."
        named = caller.call(
            token, "save", arguments=MOMENT | {"request_key": "a", "workspace": "lucid"}
        )
        assert (named.body["workspace"], named.body["version"]) == ("lucid", 1)
        note = caller.call(token, "save", arguments=TEA | {"request_key": "tea"})
        assert note.body["workspace"] == "shared"
        assert caller.call(token, "delete", arguments=GONE).error.startswith("workspace_required")
        deleted = caller.call(token, "delete", arguments=GONE | {"workspace": "lucid"})
        assert deleted.body["deleted_at"] is not None


def test_the_save_tool_guide_names_the_capture_rules(tmp_path: Path) -> None:
    with serving(tmp_path, library=LIBRARY) as caller:
        token = token_for(tmp_path, "ada")
        _, text = caller.post("tools/list", {}, headers={"Authorization": f"Bearer {token}"})
        [save] = [
            tool for tool in _Listed.model_validate_json(text).result.tools if tool.name == "save"
        ]
        guide = save.description
        assert "`capture`: One approved moment" in guide
        assert "Every save and delete names its workspace." in guide
        assert "Send `text` empty" in guide
