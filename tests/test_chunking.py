import re
from itertools import pairwise

from pydantic import BaseModel, ConfigDict

from lazar_library.chunking import (
    Chunk,
    estimated_tokens,
    fits_without_counting,
    split,
)
from tests.fakes import FIXTURES

SENTENCE = re.compile(r"[^.!?]+[.!?]")

GUIDE = """The kettle guide keeps every recipe in one place.

# Setup

Install uv first. It pins every dependency.

## Install

Run the sync command. It reads the lock file.

The second paragraph explains the cooldown. It waits seven days before trusting a release.

## Configure

Set the store path.

# Usage

Search the library by meaning. Results come back ranked.

Each result names its source. The reader opens the best one.
"""


class TokenSample(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    text: str
    gemini_tokens: int


class TokenCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: str
    recorded: str
    samples: list[TokenSample]


def assert_well_formed(chunks: tuple[Chunk, ...], budget: int) -> None:
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        assert chunk.text.strip()
        assert estimated_tokens(chunk.text) <= budget


def body(chunk: Chunk) -> str:
    _, _, rest = chunk.text.partition("\n\n")
    return rest


def assert_in_order(sentences: list[str], chunks: tuple[Chunk, ...]) -> None:
    joined = "\n".join(chunk.text for chunk in chunks)
    position = 0
    for sentence in sentences:
        found = joined.find(sentence, position)
        assert found >= 0, sentence
        position = found + len(sentence)


def assert_cuts_at_paragraph_ends(
    chunks: tuple[Chunk, ...], paragraphs: list[str], *, headings: set[str]
) -> None:
    for chunk in chunks:
        for position, part in enumerate(body(chunk).split("\n\n")):
            heading, _, rest = part.partition("\n")
            text = rest if heading in headings else part
            overlap = position == 0 and any(p.endswith(text) for p in paragraphs)
            assert text in paragraphs or overlap, part


def test_splits_a_markdown_guide_at_headings_and_paragraph_ends() -> None:
    chunks = split("Guide", GUIDE, budget=60)

    assert_well_formed(chunks, budget=60)
    assert [chunk.section for chunk in chunks] == [
        "Setup; Setup \u203a Install",
        "Setup \u203a Install; Setup \u203a Configure",
        "Usage",
    ]
    assert chunks[0].text.startswith("Guide\n\nThe kettle guide keeps")
    assert "\n\nSetup\nInstall uv first." in chunks[0].text
    assert "\n\nSetup \u203a Configure\nSet the store path." in chunks[1].text
    paths = {"Setup", "Setup \u203a Install", "Setup \u203a Configure"}
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", GUIDE) if not part.startswith("#")]
    assert_cuts_at_paragraph_ends(chunks, paragraphs, headings=paths)
    assert_in_order(
        [sentence.strip() for sentence in SENTENCE.findall("\n\n".join(paragraphs))], chunks
    )


def test_splits_a_flattened_article_at_sentence_ends_with_overlap() -> None:
    sentences = [
        f"Sentence {number} explains one more detail about chunking." for number in range(30)
    ]
    article = "## Article\n\n" + " ".join(sentences)

    chunks = split("Post", article, budget=80)

    assert_well_formed(chunks, budget=80)
    assert len(chunks) > 3
    bodies = [body(chunk) for chunk in chunks]
    assert all(chunk.section == "Article" for chunk in chunks)
    assert all(text.endswith(".") for text in bodies)
    for previous, current in pairwise(bodies):
        tail = [sentence.strip() for sentence in SENTENCE.findall(previous)]
        assert any(current.startswith(" ".join(tail[-count:]) + " ") for count in (1, 2))
    assert_in_order(sentences, chunks)


def test_hard_splits_an_enormous_word_within_budget() -> None:
    word = "x" * 2000 + "é" * 300

    chunks = split("", word, budget=60)

    assert_well_formed(chunks, budget=60)
    assert len(chunks) > 1
    assert "".join(chunk.text for chunk in chunks) == word


def test_returns_sensible_chunks_for_degenerate_inputs() -> None:
    assert split("", "") == ()
    assert split("  ", " \n\t\n ") == ()
    assert split("Title", "") == (Chunk(index=0, section="", text="Title"),)
    assert split("Title", "   \n\n  ") == (Chunk(index=0, section="", text="Title"),)

    headings_only = split("Title", "# Setup\n## Install\n", budget=60)
    assert headings_only == (Chunk(index=0, section="", text="Title\n\n# Setup\n## Install"),)

    long_title = split("T" * 1000, "", budget=60)
    assert_well_formed(long_title, budget=60)
    assert "".join(chunk.text for chunk in long_title) == "T" * 1000


def test_bounds_tokens_by_bytes_but_not_by_the_estimate() -> None:
    counts = TokenCounts.model_validate_json((FIXTURES / "gemini_token_counts.json").read_text())

    assert counts.samples
    for sample in counts.samples:
        size = len(sample.text.encode("utf-8"))
        assert fits_without_counting(sample.text, size)
        assert not fits_without_counting(sample.text, size - 1)
        assert sample.gemini_tokens <= size, sample.name
    assert any(sample.gemini_tokens > estimated_tokens(sample.text) for sample in counts.samples)


def test_keeps_hash_lines_inside_code_fences_as_code() -> None:
    document = "# Real\n\nIntro.\n\n```py\n# comment\nx=1\n```\n\n## Sub\n\nSub body."

    merged = split("", document, budget=60)
    alone = split("", document, budget=12)

    assert merged == (
        Chunk(
            index=0,
            section="Real; Real \u203a Sub",
            text="Real\n\nIntro.\n\n```py\n# comment\nx=1\n```\n\nReal \u203a Sub\nSub body.",
        ),
    )
    assert [chunk.section for chunk in alone] == ["Real", "Real \u203a Sub"]
    assert "```py\n# comment\nx=1\n```" in alone[0].text
    assert alone[1].text.endswith("Sub body.")


def test_caps_a_long_title_instead_of_raising() -> None:
    chunks = split("Title " * 200, "First body sentence. Second body sentence.", budget=40)

    assert_well_formed(chunks, budget=40)
    assert all(chunk.text.startswith("Title Title") for chunk in chunks)
    assert_in_order(["First body sentence.", "Second body sentence."], chunks)


def test_drops_root_headings_from_a_deep_prefix_instead_of_raising() -> None:
    document = "".join(
        f"{'#' * level} Heading level {level} has a long descriptive name\n\nText {level}.\n\n"
        for level in range(1, 7)
    )

    chunks = split("Handbook", document, budget=40)

    assert_well_formed(chunks, budget=40)
    assert_in_order([f"Text {level}." for level in range(1, 7)], chunks)
    assert chunks[-1].section.endswith("Heading level 6 has a long descriptive name")
    assert "Heading level 1" not in chunks[-1].text


def test_lists_every_section_a_merged_chunk_covers_including_repeated_names() -> None:
    chunks = split("", "# Notes\n\nA.\n\n# Other\n\nB.\n\n# Notes\n\nC.", budget=60)

    assert chunks == (
        Chunk(
            index=0,
            section="Notes; Other; Notes",
            text="Notes\n\nA.\n\nOther\nB.\n\nNotes\nC.",
        ),
    )


def test_splits_an_oversized_list_and_code_block_on_lines() -> None:
    bullets = [f"- Item {number} needs   careful handling of whitespace." for number in range(12)]
    code = ["    def scale(x):", *(f"        y{number} = x * {number}" for number in range(30))]
    source = "\n".join(["Requirements:", *bullets]) + "\n\n" + "\n".join(code)

    chunks = split("Job", source, budget=60)

    assert_well_formed(chunks, budget=60)
    assert len(chunks) > 3
    lines = {"Requirements:", *bullets, *code}
    for chunk in chunks:
        assert all(line in lines for line in body(chunk).split("\n") if line), chunk.text
    assert_in_order(["Requirements:", *bullets, *code], chunks)


def test_keeps_original_whitespace_inside_word_windows() -> None:
    line = "  ".join(f"word{number}" for number in range(80))

    chunks = split("", line, budget=30)

    assert_well_formed(chunks, budget=30)
    assert len(chunks) > 1
    assert "  ".join(chunk.text for chunk in chunks) == line


def test_follows_commonmark_fences_when_finding_headings() -> None:
    inline = split("", "# One\n\n```js const x``` is inline code\n\n# Two\n\nBody.", budget=60)
    mixed = split("", "```\n~~~\n# not heading\n```\n\n# Real\n\nBody.", budget=60)
    nested = split("", "````md\n```\n# inside\n```\n````\n\n# After\n\nBody.", budget=60)

    labeled = split("", "```\n``` py\n# inside\n```\n\n# Later\n\nBody.", budget=60)

    assert inline[0].section == "One; Two"
    assert mixed[0].section == "Real"
    assert "~~~\n# not heading\n```" in mixed[0].text
    assert nested[0].section == "After"
    assert labeled[0].section == "Later"
    assert "```\n# inside\n```" in nested[0].text


def test_overlap_never_opens_a_chunk_with_a_blank_line() -> None:
    source = "\n".join(f"Line {number} ends here.   " for number in range(20))

    chunks = split("Notes", source, budget=30)

    assert_well_formed(chunks, budget=30)
    assert len(chunks) > 2
    assert all(not body(chunk).startswith(("\n", " ")) for chunk in chunks)
    assert_in_order([f"Line {number} ends here." for number in range(20)], chunks)


def test_caps_overlap_so_long_unpunctuated_lines_are_not_embedded_twice() -> None:
    source = "\n".join(" ".join(f"w{word}" for word in range(300)) for line in range(30))

    chunks = split("Probe", source)

    assert_well_formed(chunks, budget=1500)
    embedded = sum(estimated_tokens(chunk.text) for chunk in chunks)
    assert embedded < 4 / 3 * estimated_tokens(source)
