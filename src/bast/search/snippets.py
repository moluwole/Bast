"""The snippet shown with a search hit, cut by Bast so it looks the same on every database.

About `width` words around the densest cluster of matched words, cut from the original text (never a
casefolded copy, so the offsets stay right for combining marks and for letters whose casefold changes
length). No markup: the matches come back as `(start, end)` character offsets into the snippet. The work is
linear in the number of words, so a megabyte of text costs one pass."""

from collections import Counter
from collections.abc import Sequence
from typing import Final

from bast.search.terms import Terms, word_spans

ELLIPSIS: Final = "…"
MIN_PREFIX_TERM: Final = 4
"""A word matches a term it merely starts with only when the term has at least this many characters."""


def make_snippet(
    texts: Sequence[str | None], terms: Terms, *, width: int = 30
) -> tuple[str, tuple[tuple[int, int], ...]]:
    """The snippet and the `(start, end)` offsets of the matched words in it.

    Uses the first text (in the order given) that has a matched word, cut to the window of `width` words with
    the most distinct matched terms (the earliest on a tie), with `…` where text was cut. When no text has a
    match (the database matched on a stem Bast does not see), it is the first `width` words of the first
    non-empty text, with no offsets."""
    wanted = dict.fromkeys((*terms.words, *(word for phrase in terms.phrases for word in phrase)))
    prefix_lengths = {len(term) for term in wanted if len(term) >= MIN_PREFIX_TERM}
    cache: dict[str, tuple[str, ...]] = {}

    def matches(word: str) -> tuple[str, ...]:
        found = cache.get(word)
        if found is None:
            hit = [word] if word in wanted else []
            hit += [word[:n] for n in prefix_lengths if n < len(word) and word[:n] in wanted]
            found = cache[word] = tuple(hit)
        return found

    first_words: tuple[str, list[tuple[int, int, str]]] | None = None
    for text in texts:
        if not text:
            continue
        spans = list(word_spans(text))
        if not spans:
            continue
        hits = [(i, matches(word)) for i, (_, _, word) in enumerate(spans)]
        hits = [(i, found) for i, found in hits if found]
        if hits:
            return _cut(text, spans, hits, width)
        if first_words is None:
            first_words = (text, spans)
    if first_words is None:
        return "", ()
    text, spans = first_words
    return _cut(text, spans, [], width)


def _cut(
    text: str,
    spans: list[tuple[int, int, str]],
    hits: list[tuple[int, tuple[str, ...]]],
    width: int,
) -> tuple[str, tuple[tuple[int, int], ...]]:
    total = len(spans)
    width = max(width, 1)
    if hits:
        first, last = _best_cluster(hits, width)
        lead = (width - (last - first + 1)) // 2
        start = min(max(first - lead, 0), max(total - width, 0))
    else:
        start = 0
    end = min(start + width, total)
    low = 0 if start == 0 else spans[start][0]
    high = len(text) if end == total else spans[end - 1][1]
    prefix = ELLIPSIS if start > 0 else ""
    suffix = ELLIPSIS if end < total else ""
    offsets = tuple(
        (spans[i][0] - low + len(prefix), spans[i][1] - low + len(prefix)) for i, _ in hits if start <= i < end
    )
    return prefix + text[low:high] + suffix, offsets


def _best_cluster(hits: list[tuple[int, tuple[str, ...]]], width: int) -> tuple[int, int]:
    """The first and last word index of the matched words, within `width` words, holding the most distinct
    terms (the earliest on a tie): a two-pointer sweep over the matched words."""
    counts: Counter[str] = Counter()
    best = (-1, 0, 0)  # distinct terms, first word, last word
    left = 0
    for position, found in hits:
        counts.update(found)
        while position - hits[left][0] >= width:
            for term in hits[left][1]:
                counts[term] -= 1
                if not counts[term]:
                    del counts[term]
            left += 1
        if len(counts) > best[0]:
            best = (len(counts), hits[left][0], position)
    return best[1], best[2]
