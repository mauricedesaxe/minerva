"""Split a stored document into chunks that each fit one Gemini embedding call.

gemini-embedding-001 embeds only the first 2,048 tokens of an input and silently ignores the rest.
A long document is cut on its own structure: headings, then paragraphs, lines, sentences, and words
only as a last resort. Every chunk repeats the title and heading path, so it says where it came from.
"""

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass

CHUNK_TOKENS = 1500
SECTION_SEPARATOR = " \u203a "

_BYTES_PER_TOKEN = 4
_OVERLAP_SENTENCES = 2
_PARAGRAPH_GAP = "\n\n"
_SENTENCE_GAP = " "
_WORD_PART_GAP = ""

_SECTION_LIST = "; "
_PREFIX_SHARE = 4
_OVERLAP_SHARE = 4

HEADING = re.compile(r"^(#{1,6})[ \t]+(\S.*?)(?:[ \t]+#+)?[ \t]*$")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)*")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LINE_BREAKS = re.compile(r"\n+")
_WORD = re.compile(r"\S+")
_SENTENCE_END = re.compile(r"[.!?\u2026][\"'\u201d\u2019\u00bb)\]]*[^\S\n]+")


def estimated_tokens(text: str) -> int:
    """Propose cut points only; a real count can exceed it, so it is never the limit."""
    return math.ceil(len(text.encode("utf-8")) / _BYTES_PER_TOKEN)


def fits_without_counting(text: str, limit: int) -> bool:
    """A Gemini token covers at least one UTF-8 byte, so text this short never exceeds `limit` tokens."""
    return len(text.encode("utf-8")) <= limit


@dataclass(frozen=True)
class Chunk:
    index: int
    section: str
    text: str


@dataclass(frozen=True)
class _Section:
    """`ordinal` tells apart sibling sections that share a heading path."""

    ordinal: int
    path: tuple[str, ...]
    body: str


@dataclass(frozen=True)
class _Piece:
    """`whole` is false for a word window or a character fragment, which overlap must not reuse."""

    section: _Section
    gap: str
    text: str
    whole: bool


def split(title: str, text: str, *, budget: int = CHUNK_TOKENS) -> tuple[Chunk, ...]:
    """Return no chunks only when there is nothing to embed: a blank title and blank text."""
    if budget < 1:
        msg = f"chunk budget must be positive, got {budget}"
        raise ValueError(msg)
    heading = title.strip()
    pieces = [
        piece
        for section in _sections(text)
        for piece in _pieces(section, title=heading, budget=budget)
    ]
    if not pieces:
        pieces = _pieces(_Section(ordinal=0, path=(), body=text), title=heading, budget=budget)
    if not pieces:
        pieces = _pieces(_Section(ordinal=0, path=(), body=heading), title="", budget=budget)
        heading = ""
    if not pieces:
        return ()
    return tuple(
        Chunk(index=index, section=section, text=body)
        for index, (section, body) in enumerate(_pack(pieces, title=heading, budget=budget))
    )


def _sections(text: str) -> Iterator[_Section]:
    stack: list[tuple[int, str]] = []
    lines: list[str] = []
    ordinal = 0
    for line, fenced in lines_with_fences(text):
        heading = None if fenced else HEADING.match(line)
        if heading is None:
            lines.append(line)
            continue
        yield _Section(
            ordinal=ordinal, path=tuple(name for _, name in stack), body="\n".join(lines)
        )
        level = len(heading.group(1))
        stack = [*(entry for entry in stack if entry[0] < level), (level, heading.group(2))]
        lines = []
        ordinal += 1
    yield _Section(ordinal=ordinal, path=tuple(name for _, name in stack), body="\n".join(lines))


def lines_with_fences(text: str) -> Iterator[tuple[str, bool]]:
    """Each line, and whether it sits in a code block, where a `#` is no heading."""
    fence: str | None = None
    for line in text.splitlines():
        fence = _fence_after(line, fence)
        yield line, fence is not None


def _fence_after(line: str, fence: str | None) -> str | None:
    """Follow CommonMark: `fence` is the open fence's marker run, and only a bare run closes it."""
    match = _FENCE.match(line)
    if match is None:
        return fence
    marker, info = match.groups()
    if fence is None:
        return None if marker[0] == "`" and "`" in info else marker
    closes = marker[0] == fence[0] and len(marker) >= len(fence) and not info.strip()
    return None if closes else fence


def _pieces(section: _Section, *, title: str, budget: int) -> list[_Piece]:
    """The prefix takes at most a quarter of the budget, so `room` is always at least one token."""
    paragraphs = [
        paragraph.rstrip().strip("\n") for paragraph in _PARAGRAPH_BREAK.split(section.body)
    ]
    room = budget - estimated_tokens(_prefix(title, section.path, budget=budget))
    return [
        piece
        for paragraph in paragraphs
        if paragraph.strip()
        for piece in _paragraph_pieces(section, paragraph, room=room)
    ]


def _paragraph_pieces(section: _Section, paragraph: str, *, room: int) -> list[_Piece]:
    if estimated_tokens(paragraph) <= room:
        return [_Piece(section=section, gap=_PARAGRAPH_GAP, text=paragraph, whole=True)]
    lines = [line for line in paragraph.split("\n") if line.strip()]
    return [
        piece
        for index, line in enumerate(lines)
        for piece in _line_pieces(
            section, line, gap=_PARAGRAPH_GAP if index == 0 else "\n", room=room
        )
    ]


def _line_pieces(section: _Section, line: str, *, gap: str, room: int) -> list[_Piece]:
    if estimated_tokens(line) <= room:
        return [_Piece(section=section, gap=gap, text=line, whole=True)]
    return [
        piece
        for index, sentence in enumerate(_sentences(line))
        for piece in _sentence_pieces(
            section, sentence, gap=gap if index == 0 else _SENTENCE_GAP, room=room
        )
    ]


def _sentences(line: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for end in _SENTENCE_END.finditer(line):
        sentences.append(line[start : end.end()].rstrip())
        start = end.end()
    if start < len(line):
        sentences.append(line[start:])
    return sentences


def _sentence_pieces(section: _Section, sentence: str, *, gap: str, room: int) -> list[_Piece]:
    if estimated_tokens(sentence) <= room:
        return [_Piece(section=section, gap=gap, text=sentence, whole=True)]
    pieces: list[_Piece] = []
    start: int | None = None
    end = 0
    for word in _WORD.finditer(sentence):
        if start is not None and estimated_tokens(sentence[start : word.end()]) <= room:
            end = word.end()
            continue
        if start is not None:
            pieces.append(_Piece(section=section, gap=gap, text=sentence[start:end], whole=False))
            gap = _SENTENCE_GAP
        start, end = word.span()
        if estimated_tokens(word.group()) > room:
            pieces.extend(_word_fragments(section, word.group(), gap=gap, room=room))
            gap = _SENTENCE_GAP
            start = None
    if start is not None:
        pieces.append(_Piece(section=section, gap=gap, text=sentence[start:end], whole=False))
    return pieces


def _word_fragments(section: _Section, word: str, *, gap: str, room: int) -> list[_Piece]:
    limit = room * _BYTES_PER_TOKEN
    fragments: list[str] = []
    current = ""
    for char in word:
        if len((current + char).encode("utf-8")) > limit:
            fragments.append(current)
            current = ""
        current += char
    fragments.append(current)
    return [
        _Piece(
            section=section, gap=gap if index == 0 else _WORD_PART_GAP, text=fragment, whole=False
        )
        for index, fragment in enumerate(fragments)
    ]


def _pack(pieces: list[_Piece], *, title: str, budget: int) -> Iterator[tuple[str, str]]:
    """Greedy in document order; `run` holds the chunk's pieces since its last section change."""
    prefix = _prefix(title, pieces[0].section.path, budget=budget)
    body = pieces[0].text
    sections = [pieces[0].section]
    run = [pieces[0]]
    for piece in pieces[1:]:
        same = piece.section.ordinal == run[-1].section.ordinal
        addition = piece.gap + piece.text if same else _heading_line(piece)
        if estimated_tokens(prefix + body + addition) <= budget:
            body += addition
            run = [*run, piece] if same else [piece]
            sections = sections if same else [*sections, piece.section]
            continue
        yield _label(sections), prefix + body
        prefix = _prefix(title, piece.section.path, budget=budget)
        run = _restart(run if same else [], piece, prefix=prefix, budget=budget)
        body = "".join(part.gap + part.text for part in run)[len(run[0].gap) :]
        sections = [piece.section]
    yield _label(sections), prefix + body


def _heading_line(piece: _Piece) -> str:
    heading = SECTION_SEPARATOR.join(piece.section.path)
    return f"{_PARAGRAPH_GAP}{heading}\n{piece.text}" if heading else _PARAGRAPH_GAP + piece.text


def _label(sections: list[_Section]) -> str:
    paths = (SECTION_SEPARATOR.join(section.path) for section in sections if section.path)
    return _SECTION_LIST.join(paths)


def _restart(run: list[_Piece], piece: _Piece, *, prefix: str, budget: int) -> list[_Piece]:
    """Carry the last one or two sentences or lines of `run`, capped so overlap can't double the cost."""
    gap = piece.gap or _SENTENCE_GAP
    for overlap in _overlap_candidates(run):
        capped = estimated_tokens(overlap) <= budget // _OVERLAP_SHARE
        if capped and estimated_tokens(f"{prefix}{overlap}{gap}{piece.text}") <= budget:
            carried = _Piece(section=piece.section, gap="", text=overlap, whole=True)
            return [
                carried,
                _Piece(section=piece.section, gap=gap, text=piece.text, whole=piece.whole),
            ]
    return [piece]


def _overlap_candidates(run: list[_Piece]) -> list[str]:
    """Longest first, cut from the rendered text so the original line breaks survive."""
    text = ""
    floor = 0
    for piece in run:
        text += (piece.gap if text else "") + piece.text
        floor = floor if piece.whole else len(text)
    boundaries = [
        match.end() for pattern in (_SENTENCE_END, _LINE_BREAKS) for match in pattern.finditer(text)
    ]
    starts = sorted(
        {start for start in (0, *boundaries) if floor <= start < len(text) and text[start] != "\n"}
    )
    return [text[start:].rstrip() for start in starts[-_OVERLAP_SENTENCES:]]


def _prefix(title: str, path: tuple[str, ...], *, budget: int) -> str:
    """Cap the prefix at a share of the budget: drop root headings first, then cut the title."""
    cap = budget // _PREFIX_SHARE * _BYTES_PER_TOKEN
    for start in range(len(path) + 1):
        prefix = _render_prefix(title, path[start:])
        if len(prefix.encode("utf-8")) <= cap:
            return prefix
    room = max(cap - len(_PARAGRAPH_GAP), 0)
    return _render_prefix(title.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip(), ())


def _render_prefix(title: str, path: tuple[str, ...]) -> str:
    head = SECTION_SEPARATOR.join(part for part in (title, SECTION_SEPARATOR.join(path)) if part)
    return f"{head}{_PARAGRAPH_GAP}" if head else ""
