"""The snippet shown with a search hit, cut by Bast so it looks the same on every database.

About `width` words around the densest cluster of matched words, cut from the original text (never a
casefolded copy, so the offsets stay right for combining marks and for letters whose casefold changes
length). No markup: the matches come back as `(start, end)` character offsets into the snippet. Only the first
`SNIPPET_SCAN_CHARS` characters of a text are read, in one pass that stops at the best window."""

from collections import Counter
from collections.abc import Callable, Sequence
from typing import Final

from bast.search.terms import Terms, word_spans

ELLIPSIS: Final = "…"
MIN_PREFIX_TERM: Final = 4
"""A word matches a term it merely starts with only when the term has at least this many characters."""
SNIPPET_SCAN_CHARS: Final = 20_000
"""How much of each text a snippet reads: its first 20,000 characters, as much as PostgreSQL indexes of each class
(`bast.search.sql.PG_INDEXED_CHARS`). The database hands no more of a hit's text than this, so a page of long bodies
costs what a page of short ones does."""


def make_snippet(
    texts: Sequence[str | None], terms: Terms, *, width: int = 30
) -> tuple[str, tuple[tuple[int, int], ...]]:
    """The snippet and the `(start, end)` offsets of the matched words in it.

    Uses the first text (in the order given) that has a matched word in its first `SNIPPET_SCAN_CHARS` characters,
    cut to the window of `width` words with the most distinct matched terms (the earliest on a tie), with `…` where
    text was cut. The scan stops once a window holds every term, which nothing later can beat. When no text has a
    match there (the database matched on a stem Bast does not see, or past the characters read), it is the first
    `width` words of the first non-empty text, with no offsets."""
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

    width = max(width, 1)
    first_words: tuple[str, list[tuple[int, int, str]], bool] | None = None
    for text in texts:
        if not text:
            continue
        text = text[:SNIPPET_SCAN_CHARS]
        spans, hits, more = _scan(text, matches, len(wanted), width)
        if not spans:
            continue
        if hits:
            return _cut(text, spans, hits, width, more)
        if first_words is None:
            first_words = (text, spans, more)
    if first_words is None:
        return "", ()
    text, spans, more = first_words
    return _cut(text, spans, [], width, more)


def _scan(
    text: str, matches: Callable[[str], tuple[str, ...]], terms: int, width: int
) -> tuple[list[tuple[int, int, str]], list[tuple[int, tuple[str, ...]]], bool]:
    """The words of `text` read, the matched ones among them (index and terms), and whether words were left unread.

    Reads until a window of `width` words holds all `terms` distinct terms, then on to that window's end (and one
    word past it, to know whether text follows); with no match, just the first `width` words are needed, but the
    whole text is read, in case a match comes later."""
    spans: list[tuple[int, int, str]] = []
    hits: list[tuple[int, tuple[str, ...]]] = []
    counts: Counter[str] = Counter()
    left = 0
    stop: int | None = None  # read words up to this index, then stop
    for start, end, word in word_spans(text):
        index = len(spans)
        if stop is not None and index > stop:
            return spans, hits, True
        spans.append((start, end, word))
        found = matches(word)
        if not found:
            continue
        hits.append((index, found))
        if stop is not None:
            continue  # inside the window found: marked, but it cannot beat it
        counts.update(found)
        while index - hits[left][0] >= width:
            for term in hits[left][1]:
                counts[term] -= 1
                if not counts[term]:
                    del counts[term]
            left += 1
        if len(counts) >= terms:  # every term in one window: the best there is, and the earliest
            stop = hits[left][0] + width - 1
    return spans, hits, False


def _cut(
    text: str,
    spans: list[tuple[int, int, str]],
    hits: list[tuple[int, tuple[str, ...]]],
    width: int,
    more: bool,
) -> tuple[str, tuple[tuple[int, int], ...]]:
    """The window of `width` words around the best cluster of `hits` (or the first words), and the matches' offsets
    in it; `more`: `text` has words past the last of `spans`."""
    total = len(spans)
    if hits:
        first, last = _best_cluster(hits, width)
        lead = (width - (last - first + 1)) // 2
        start = min(max(first - lead, 0), max(total - width, 0))
    else:
        start = 0
    end = min(start + width, total)
    low = 0 if start == 0 else spans[start][0]
    high = len(text) if end == total and not more else spans[end - 1][1]
    prefix = ELLIPSIS if start > 0 else ""
    suffix = ELLIPSIS if end < total or more else ""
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
