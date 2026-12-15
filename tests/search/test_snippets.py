"""Cutting the snippet shown with a hit: the best cluster of matched words, with offsets, no markup."""

import gc
import time
from collections.abc import Iterator

import pytest

from bast.search import snippets
from bast.search.snippets import SNIPPET_SCAN_CHARS, make_snippet
from bast.search.terms import Terms, parse_terms

ELLIPSIS = "…"


def filler(count: int, prefix: str = "w") -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def test_window_centres_on_matches() -> None:
    text = f"{filler(100, 'a')} invoice late payment {filler(100, 'b')}"
    snippet, offsets = make_snippet([text], parse_terms("invoice payment"), width=10)
    assert snippet.startswith(ELLIPSIS) and snippet.endswith(ELLIPSIS)
    assert len(snippet.strip(ELLIPSIS).split()) == 10
    assert [snippet[s:e] for s, e in offsets] == ["invoice", "payment"]


def test_offsets_point_at_matches() -> None:
    snippet, offsets = make_snippet(["Late fees apply to Lateness and LATE notices"], parse_terms("late"), width=30)
    assert len(offsets) == 3
    for start, end in offsets:
        assert snippet[start:end].casefold().startswith("late")


def test_offsets_survive_combining_marks_and_length_changing_casefold() -> None:
    text = f"{filler(40)} Straße İstanbul café target {filler(40)}"
    snippet, offsets = make_snippet([text], parse_terms("strasse İstanbul target"), width=8)
    assert [snippet[s:e] for s, e in offsets][-1] == "target"
    assert any(snippet[s:e] == "Straße" for s, e in offsets)
    assert any(snippet[s:e] == "İstanbul" for s, e in offsets)
    marks, _ = make_snippet(["x café y"], parse_terms("café"), width=5)
    assert marks == "x café y"


def test_prefix_match_only_for_long_terms() -> None:
    assert make_snippet(["feedback form"], parse_terms("fee"))[1] == ()
    snippet, offsets = make_snippet(["the lateness of it"], parse_terms("late"))
    assert [snippet[s:e] for s, e in offsets] == ["lateness"]


def test_phrase_words_count_as_terms() -> None:
    snippet, offsets = make_snippet(["pay the late fee now"], parse_terms('"late fee"'))
    assert [snippet[s:e] for s, e in offsets] == ["late", "fee"]


def test_first_text_with_a_match_is_used() -> None:
    snippet, offsets = make_snippet([None, "", "nothing here", "has the word needle"], parse_terms("needle"))
    assert snippet == "has the word needle"
    assert [snippet[s:e] for s, e in offsets] == ["needle"]


def test_no_match_falls_back_to_start() -> None:
    text = filler(100)
    snippet, offsets = make_snippet([None, text, "other"], parse_terms("zebra"), width=5)
    assert snippet == "w0 w1 w2 w3 w4" + ELLIPSIS
    assert offsets == ()


def test_nothing_to_show() -> None:
    assert make_snippet([None, ""], Terms(words=("a",), phrases=())) == ("", ())


def test_long_text_snippet_is_bounded() -> None:
    text = ("lorem ipsum dolor sit amet " * 40_000) + " needle " + ("lorem ipsum " * 10)
    started = time.perf_counter()
    snippet, offsets = make_snippet([text], parse_terms("needle lorem ipsum"), width=30)
    assert time.perf_counter() - started < 5
    assert len(snippet.strip(ELLIPSIS).split()) <= 30
    assert len(snippet) < 400
    assert offsets


def test_no_markup() -> None:
    snippet, offsets = make_snippet(["a <b>bold</b> claim"], parse_terms("bold"))
    assert snippet == "a <b>bold</b> claim"
    assert [snippet[s:e] for s, e in offsets] == ["bold"]


PAGE_SNIPPETS_RATIO = 3.0
"""The bound, relative to the runner it runs on: a full page (100 hits, `max_page_size`) of 1 MB bodies builds its
snippets in under three times what a page of short bodies takes, short being no longer than the scan reads. Before
the scan was bounded the 1 MB page cost about 50 times the short one (26 s against 0.5 s); bounded, about the same."""


def test_a_full_page_of_megabyte_bodies_costs_what_a_page_of_short_ones_does() -> None:
    """Vera H1: a snippet scans at most `SNIPPET_SCAN_CHARS` characters of each text, and stops once the best
    possible window is found, so a page of 1 MB bodies costs what a page of short ones does. Both pages are timed on
    the same runner, so a slow one slows both alike."""
    words = "lorem ipsum dolor sit amet consectetur adipiscing elit "
    half = words * (500_000 // len(words))
    short = words * (SNIPPET_SCAN_CHARS // len(words))  # read whole: the most a snippet ever scans
    terms = parse_terms("payment")

    def bodies(body: str) -> tuple[tuple[str | None, ...], tuple[str | None, ...]]:
        matched = ("Title", f"{body} payment due {body}", None, None)  # the match only in the body, half way in
        unmatched = ("Title", body * 2, None, None)  # no match Bast sees (the database matched a stem): a full scan
        return matched, unmatched

    def page(matched: tuple[str | None, ...], unmatched: tuple[str | None, ...]) -> float:
        started = time.perf_counter()
        for n in range(100):
            make_snippet(matched if n % 2 else unmatched, terms)
        return time.perf_counter() - started

    long_page, short_page = bodies(half), bodies(short[: len(short) // 2])
    # The fastest of three runs of each, interleaved, with the collector off: what each page costs, not what a busy
    # CI runner adds to one of them.
    gc.disable()
    try:
        runs = [(page(*long_page), page(*short_page)) for _ in range(3)]
    finally:
        gc.enable()
    fastest_long = min(long for long, _ in runs)
    fastest_short = min(short for _, short in runs)
    assert fastest_long < PAGE_SNIPPETS_RATIO * fastest_short


def test_a_snippet_never_reads_past_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same bound without a clock: however long a text, the scan is handed at most `SNIPPET_SCAN_CHARS` of it."""
    read: list[int] = []
    spans = snippets.word_spans

    def counting(text: str) -> Iterator[tuple[int, int, str]]:
        read.append(len(text))
        return spans(text)

    monkeypatch.setattr(snippets, "word_spans", counting)
    body = "lorem ipsum " * 100_000
    make_snippet(("Title", f"{body} payment {body}", None, None), parse_terms("payment"))
    make_snippet(("Title", body * 2, None, None), parse_terms("payment"))
    assert read and max(read) <= SNIPPET_SCAN_CHARS


def test_the_snippet_stops_scanning_at_its_bound() -> None:
    """A match past the first `SNIPPET_SCAN_CHARS` characters of a text is not looked for: the snippet is then the
    text's first words, with no offsets, as when the database matched a stem Bast does not see."""
    from bast.search.snippets import SNIPPET_SCAN_CHARS

    text = "a" * 10 + " " + filler(SNIPPET_SCAN_CHARS // 4) + " needle"
    snippet, offsets = make_snippet([text], parse_terms("needle"), width=5)
    assert (snippet, offsets) == (f"{'a' * 10} w0 w1 w2 w3{ELLIPSIS}", ())
    near, found = make_snippet([f"w0 needle {filler(SNIPPET_SCAN_CHARS)}"], parse_terms("needle"), width=5)
    assert [near[s:e] for s, e in found] == ["needle"]


def test_the_best_window_is_found_without_reading_the_rest() -> None:
    """Once a window holds every term, nothing after it can beat it: the scan stops there, and the cut is the
    same as a full read gives."""
    text = f"{filler(50, 'a')} late fee {filler(50, 'b')} late fee {filler(50, 'c')}"
    snippet, offsets = make_snippet([text], parse_terms("late fee"), width=6)
    assert snippet == f"{ELLIPSIS}a48 a49 late fee b0 b1{ELLIPSIS}"
    assert [snippet[s:e] for s, e in offsets] == ["late", "fee"]
