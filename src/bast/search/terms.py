"""Reading the caller's query: words and quoted phrases, never a database's search syntax.

Only runs of word characters (`\\w`, and the combining marks Python's `\\w` leaves out, so `हिन्दी` and a
decomposed `café` stay whole) survive: everything else, engine operators included (`AND`, `-`, `*`,
`NEAR(...)`), is a separator, so `late AND -fee*` is the three words `late`, `and` and `fee`. A run with no
letter or digit in it (`_`, `__`) is no word either, on every database. Text in double quotes is a phrase (its
words must appear next to each other, in order); an unclosed quote is ignored, its text read as plain words. Words are casefolded and NFC-normalised, and a repeated word or phrase counts once."""

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from bast.errors import InvalidInput

MAX_QUERY_CHARS: Final = 200
MAX_TERMS: Final = 32
"""The most words and phrases, together, a query may have."""

_PHRASE: Final = re.compile(r'"([^"]*)"')
_WORD_CHAR: Final = re.compile(r"\w")
_LETTER_OR_DIGIT: Final = re.compile(r"[^\W_]")


@dataclass(frozen=True)
class Terms:
    """What a query searches for: every word and every phrase must match."""

    words: tuple[str, ...]
    phrases: tuple[tuple[str, ...], ...]
    """Each phrase's words, two or more (a quoted single word is a word)."""


def _is_word_char(char: str) -> bool:
    return _WORD_CHAR.match(char) is not None or unicodedata.category(char).startswith("M")


def _words(text: str) -> list[str]:
    """The words in `text`: NFC-normalised (before and after casefolding), each with at least one letter or digit.
    A run of only underscores (and marks) is no word: no engine indexes one, and SQL Server would require it."""
    folded = unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())
    spaced = "".join(char if _is_word_char(char) else " " for char in folded)
    return [word for word in spaced.split() if _LETTER_OR_DIGIT.search(word)]


def word_spans(text: str) -> Iterator[tuple[int, int, str]]:
    """Each word in `text` as `(start, end, word)`: the character range in `text` as given, and the word
    as the engine sees it (the same words `parse_terms` reads, so a text word and a query word compare equal)."""
    start = -1
    for index, char in enumerate(text):
        if _is_word_char(char):
            if start < 0:
                start = index
        elif start >= 0:
            yield from _span(text, start, index)
            start = -1
    if start >= 0:
        yield from _span(text, start, len(text))


def _span(text: str, start: int, end: int) -> Iterator[tuple[int, int, str]]:
    words = _words(text[start:end])
    if words:  # a run of only marks and underscores-free punctuation-like characters has no word in it
        yield start, end, "".join(words)


def _refuse(reason: str) -> InvalidInput:
    return InvalidInput(f"The search text is not usable: {reason}", details={"q": reason})


def parse_terms(q: str) -> Terms:
    """The words and phrases in `q`, or `InvalidInput` (details key `q`) when it is empty, longer than
    200 characters, has no word in it, or has more than 32 words and phrases."""
    q = q.strip()
    if not q:
        raise _refuse("Enter something to search for")
    if len(q) > MAX_QUERY_CHARS:
        raise _refuse(f"Use at most {MAX_QUERY_CHARS} characters")
    words: dict[str, None] = {}  # insertion-ordered sets
    phrases: dict[tuple[str, ...], None] = {}
    start = 0
    for quoted in _PHRASE.finditer(q):
        words.update(dict.fromkeys(_words(q[start : quoted.start()])))
        phrase = _words(quoted.group(1))
        if len(phrase) == 1:
            words[phrase[0]] = None
        elif phrase:
            phrases[tuple(phrase)] = None
        start = quoted.end()
    words.update(dict.fromkeys(_words(q[start:])))  # an unclosed quote is a separator like any other
    if not words and not phrases:
        raise _refuse("Use at least one letter or digit")
    if len(words) + len(phrases) > MAX_TERMS:
        raise _refuse(f"Use at most {MAX_TERMS} words and quoted phrases")
    return Terms(words=tuple(words), phrases=tuple(phrases))
