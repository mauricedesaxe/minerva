# Captures

A capture collection keeps the approved moments of screenshots and recordings, such as those Lucid makes, beside your notes. A search finds a moment by what was said in it, what was on screen, your notes about it, or what a model wrote about it.

It is off until your program turns it on:

```python
from minerva.captures import CAPTURES
from minerva.library import Library

LIBRARY = Library(extra=(CAPTURES,))
```

A library without it refuses a capture with `unknown_collection`. Turning it on adds no table and no migration: captures are records like notes.

## One record per approved moment

Save the moments someone approved, not every frame. Each is one record in the collection `capture`, keyed `<capture>/<moment>`, such as `rec-7f3a/export-csv`. Both names use lowercase letters, digits and hyphens, up to 64 characters each, and stay the same for the moment's life, so a retry or an edit reaches the same record.

Every save and delete of a capture names its workspace. One that names none is refused with `workspace_required`, never put in `shared`. Send a `--request-key`, or `request_key` to the server, so a retry changes nothing, and `--expected-version` for an edit, so it cannot overwrite a version you have not read.

```sh
minerva put --workspace lucid --request-key rec-7f3a-export-csv-rev-2 <<'JSON'
{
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
    "speech": [{"start_ms": 17000, "end_ms": 18400, "text": "It's still grey.", "speaker": "Alex"}],
    "visible_text": [{"text": "Export CSV", "box": {"x": 0.118, "y": 0.232, "width": 0.254, "height": 0.049}}],
    "notes": [{"text": "The button never enables.", "author": "Alex"}],
    "marks": [{"id": "5D1E3B7A-0000-4000-8000-000000000001", "kind": "circle",
               "box": {"x": 0.11, "y": 0.23, "width": 0.3, "height": 0.06},
               "span": {"start_ms": 16500, "end_ms": 19000}}],
    "machine": {
      "descriptions": ["A settings page with a disabled Export CSV button circled in red."],
      "summaries": ["The export stays disabled after the fix."],
      "highlights": [{"text": "Export still disabled", "span": {"start_ms": 17000, "end_ms": 18400}}]
    },
    "provenance": {"model": "gemini-3.5-flash-lite", "route": "a"}
  }
}
JSON
```

## What `data` holds

| Field | What it holds |
| --- | --- |
| `capture`, `moment` | The two names in the key. |
| `source` | `recording`, a camera-only clip included, or `screenshot`. |
| `revision` | The capture's revision the moment was approved on, 0 while it has no edits. |
| `span` | When the moment plays, in milliseconds of the recording's own clock. A recording needs one; a screenshot has none. |
| `media` | An opaque reference, `<scheme>:<path>`, that the place serving the media resolves after checking access. Never a URL or a token: it refuses `//` after the scheme, `?`, `=`, `&`, `%`, `@`, spaces and web schemes such as `https:`. A capture has no `url` either. |
| `speech` | What was said, word for word, each line with its start and end and, if known, its speaker, in the order it was said. |
| `visible_text` | Text shown on screen, with its box if known. |
| `notes` | What people wrote about the moment. |
| `marks` | The marks drawn on it, by their own ids, each with its kind, box and, in a recording, when it shows. An id appears once. |
| `machine` | What a model wrote: `descriptions`, `summaries` and `highlights`. |
| `provenance` | The `model` that made the speech, visible text and model text, and its `route`: `a` for your own API endpoint, `b` for a subscription run on your own computer. A moment with any of those needs it. |

A box is four fractions of the picture, from its top left corner: `x`, `y`, `width` and `height`, inside the picture.

## Its searchable text

Send `text` empty. The save writes it from `data`, so the text never says what the data does not. The command's answer carries it, and `get`, or `read` on the server, shows it:

```text
## Speech

[00:17.000-00:18.400] Alex: It's still grey.

## Visible text

Export CSV

## Notes

Alex: The button never enables.

## AI descriptions (gemini-3.5-flash-lite, route A)

A settings page with a disabled Export CSV button circled in red.
```

Summaries and highlights follow under headings of their own. What people said, saw and wrote comes before what a model wrote, and only the model's text sits under an `AI` heading. Each item is one line, and one that starts with `#` or is only `=` or `-` gets a `\` in front, so nothing said or seen can open a heading. A `text` other than empty or this exact text is refused.

A save also tags the record `capture:<capture>`, so `minerva list capture --tag capture:rec-7f3a` lists one capture's moments and `search --tag capture:rec-7f3a` searches them. `search --collection capture` searches only captures. Every mode finds them: `local` and `keyword` by the words, `semantic` also by meaning, once `index` has sent them.
