"""Cutting the snippet shown with a hit: the best cluster of matched words, with offsets, no markup."""

import time

from bast.search.snippets import make_snippet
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
