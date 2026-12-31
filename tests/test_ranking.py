"""A project's own Git files rank above notes that match about as well, and lifting them never
reorders the notes among themselves or the files among themselves."""

from collections.abc import Iterator
from itertools import permutations

from lazar_library.ranking import fuse, lift

# The first 45 places of each list in a live search over a store of notes, saved posts and job
# postings, and the guides of one project, asked "Who is responsible for investigating when the
# continuous integration pipeline fails on the main branch?" with no filter. Numbers are records;
# the answer is in AGENTS.md. Other guides are renamed.
WHO_FIXES_MAIN_BY_MEANING: list[int | str] = [
    42192, 42962, 44773, 43175, 42187, 45902, 45076, 42068, 42791, 42151, "guides/A.md", 45075,
    40193, 45495, 45365, 44124, 45414, "guides/B.md", "guides/C.md", "guides/D.md", 45071, 42974,
    45709, 42040, "guides/E.md", 45675, "AGENTS.md", 43028, 41903, 45687, 43343, 43670, 42794,
    44772, 45412, 45786, 45690, 43111, 45073, 42984, 45074, 43760, 45079, 45693, "guides/F.md",
]  # fmt: skip
WHO_FIXES_MAIN_BY_WORD: list[int | str] = [
    42962, 38782, "guides/M.md", 45071, 37723, 44689, 37844, 44658, 44771, 40773, 44770, 44773,
    45074, 38745, "guides/P.md", "guides/E.md", 37785, "guides/H.md", 38600, 38342, 38449, 37767,
    44662, 37870, 37851, 43175, 38093, 38495, 37672, 37687, 38026, 40578, 44755, 37675,
    "guides/Q.md", 44769, 37965, 44366, 44002, 38537, "AGENTS.md", 37874, 45075, 37974, 38774,
]  # fmt: skip
# The same store asked "Why do some Iconic Shift tests pass on pull requests but fail on main?",
# which note 45902 answers.
FLAKY_TESTS_BY_MEANING: list[int | str] = [
    45902, 44773, 44757, 44776, 44090, 44002, 44775, 44763, 44767, 44584, 43860, 43866, 44758,
    45880, 44739, 43878, 44724, 44019, 44008, 44001, 44598, 44087, 44768, 43862, 45387, 44083,
    44727, 43882, "guides/A.md", 44723, 44324, 44731, 44688, 44755, 44085, 43863, 43865, 44713,
    44799, 44086, 44660, 44719, 44762, 44681, 43915,
]  # fmt: skip
FLAKY_TESTS_BY_WORD: list[int | str] = [
    45902, 44660, 43883, 44691, 44579, 44018, 44587, 44656, 44769, 44683, 44798, 44662, 44090,
    44723, 43879, 43509, 44681, 43920, 44689, 44680, 44755, 44713, 44757, 44687, 44766, 44799,
    44776, 44718, 44735, 43864, 44654, 45469, 44731, 44575, 43862, 44768, 44688, 44775, 44578,
    45403, 43510, 44721, 45405, 44019, 44697,
]  # fmt: skip


def _is_file(key: int | str) -> bool:
    return isinstance(key, str)


def _order(scores: dict[int | str, float]) -> list[int | str]:
    return sorted(scores, key=lambda key: -scores[key])


def test_a_projects_guide_climbs_past_unrelated_notes_into_the_top_five() -> None:
    """Before the lift, saved posts and job postings about CI in general held the first places and
    the guide that answers was 8th."""
    fused = fuse([WHO_FIXES_MAIN_BY_MEANING, WHO_FIXES_MAIN_BY_WORD])
    assert _order(fused).index("AGENTS.md") + 1 == 8
    lifted = lift(fused, _is_file, lists=2)
    assert _order(lifted).index("AGENTS.md") + 1 == 4


def test_a_note_both_lists_put_first_stays_first() -> None:
    fused = fuse([FLAKY_TESTS_BY_MEANING, FLAKY_TESTS_BY_WORD])
    assert _order(lift(fused, _is_file, lists=2))[0] == 45902


def test_lifting_files_never_reorders_notes_or_files_among_themselves() -> None:
    """A file lower among files also gains less, so one that matched a little cannot leap as far
    as the file that matched best. Bounded check: every pair of rankings of four keys by two
    lists, and every ranking by one, with every choice of which keys are files. Expected orders
    come from the fused scores alone."""
    for lists, files in _every_case(keys=(1, 2, 3, 4)):
        fused = fuse(lists)
        lifted = lift(fused, files.__contains__, lists=len(lists))
        for one in fused:
            assert (lifted[one] > fused[one]) == (one in files), (lists, files, one)
            for other in fused:
                _assert_kept_order(fused, lifted, files=files, one=one, other=other)


def _every_case(keys: tuple[int, ...]) -> Iterator[tuple[list[tuple[int, ...]], set[int]]]:
    rankings = list(permutations(keys))
    lists = [[one, other] for one in rankings for other in rankings]
    lists += [[one] for one in rankings]
    for chosen in lists:
        for mask in range(1 << len(keys)):
            yield chosen, {key for index, key in enumerate(keys) if mask >> index & 1}


def _assert_kept_order(
    fused: dict[int, float], lifted: dict[int, float], *, files: set[int], one: int, other: int
) -> None:
    ahead, level = fused[one] > fused[other], fused[one] == fused[other]
    case = (files, one, other)
    if one in files and (ahead or (level and other not in files)):
        assert lifted[one] > lifted[other], case
    if one not in files and other not in files and ahead:
        assert lifted[one] > lifted[other], case
    if one in files and other in files and ahead:
        assert lifted[one] - fused[one] > lifted[other] - fused[other], case
