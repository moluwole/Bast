"""Reading the caller's query: words and quoted phrases, never a database's search syntax.

Only runs of word characters (`\\w`, and the combining marks Python's `\\w` leaves out, so `हिन्दी` and a
decomposed `café` stay whole) survive: everything else, engine operators included (`AND`, `-`, `*`,
`NEAR(...)`), is a separator, so `late AND -fee*` is the three words `late`, `and` and `fee`. A run with no
letter or digit in it (`_`, `__`) is no word either, on every database. Text in double quotes is a phrase (its
words must appear next to each other, in order); an unclosed quote is ignored, its text read as plain words. Words are NFC-normalised and compared casefolded, and
a repeated word or phrase counts once (as first typed); the engines are handed them as typed (`Terms.typed`)."""

import re
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from typing import Final

from bast.errors import FieldError, InvalidInput

MAX_QUERY_CHARS: Final = 200
MAX_TERMS: Final = 32
"""The most words and phrases, together, a query may have."""

_PHRASE: Final = re.compile(r'"([^"]*)"')
_WORD_CHAR: Final = re.compile(r"\w")
_LETTER_OR_DIGIT: Final = re.compile(r"[^\W_]")


@cache
def _word_run() -> re.Pattern[str]:
    """A run of word characters: `\\w`, and the combining marks (Unicode category M) it leaves out, the same
    characters as `_is_word_char`. Built on first use (it reads every code point once, about 60 ms)."""
    codes = [code for code in range(sys.maxunicode + 1) if unicodedata.category(chr(code)).startswith("M")]
    codes = [code for code in codes if not re.match(r"\w", chr(code))]
    ranges: list[str] = []
    start = previous = codes[0]
    for code in [*codes[1:], -1]:
        if code != previous + 1:
            ranges.append(re.escape(chr(start)) if start == previous else f"{re.escape(chr(start))}-{re.escape(chr(previous))}")
            start = code
        previous = code
    return re.compile(rf"[\w{''.join(ranges)}]+")


@dataclass(frozen=True)
class Terms:
    """What a query searches for: every word and every phrase must match.

    `words` and `phrases` are casefolded, the form Bast compares text in (snippets, the memory backend, a cursor's
    key). The engines get them as typed (`typed`): each database folds a query word the way it folds the text it
    stores, which casefolding is not (`ß` stays `ß` in PostgreSQL's and SQLite's lowercase, but casefolds to `ss`)."""

    words: tuple[str, ...]
    phrases: tuple[tuple[str, ...], ...]
    """Each phrase's words, two or more (a quoted single word is a word)."""
    typed_words: tuple[str, ...] | None = field(default=None, compare=False, repr=False)
    """`words` as the caller typed them (NFC-normalised, not casefolded); None: the same as `words`."""
    typed_phrases: tuple[tuple[str, ...], ...] | None = field(default=None, compare=False, repr=False)
    """`phrases` as the caller typed them; None: the same as `phrases`."""

    def typed(self) -> "Terms":
        """These terms as the caller typed them, for an engine to fold itself."""
        words = self.words if self.typed_words is None else self.typed_words
        phrases = self.phrases if self.typed_phrases is None else self.typed_phrases
        return Terms(words=words, phrases=phrases)


def _is_word_char(char: str) -> bool:
    return _WORD_CHAR.match(char) is not None or unicodedata.category(char).startswith("M")


def _fold(word: str) -> str:
    """`word` casefolded, NFC-normalised before and after."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", word).casefold())


def _typed_words(text: str) -> list[str]:
    """The words in `text` as typed (NFC-normalised), each with at least one letter or digit. A run of only
    underscores (and marks) is no word: no engine indexes one, and SQL Server would require it."""
    normal = unicodedata.normalize("NFC", text)
    spaced = "".join(char if _is_word_char(char) else " " for char in normal)
    return [word for word in spaced.split() if _LETTER_OR_DIGIT.search(word)]


def _words(text: str) -> list[str]:
    """The words in `text`, casefolded (`_fold`)."""
    return [_fold(word) for word in _typed_words(text)]


def word_spans(text: str) -> Iterator[tuple[int, int, str]]:
    """Each word in `text` as `(start, end, word)`: the character range in `text` as given, and the word
    as the engine sees it (the same words `parse_terms` reads, so a text word and a query word compare equal).
    Lazy: a caller that stops early reads no further."""
    for run in _word_run().finditer(text):
        yield from _span(text, run.start(), run.end())


def _span(text: str, start: int, end: int) -> Iterator[tuple[int, int, str]]:
    words = _words(text[start:end])
    if words:  # a run of only marks and underscores-free punctuation-like characters has no word in it
        yield start, end, "".join(words)


def _refuse(code: str, reason: str) -> InvalidInput:
    return InvalidInput(f"The search text is not usable: {reason}", details={"q": FieldError(code=code, message=reason)})


def parse_terms(q: str) -> Terms:
    """The words and phrases in `q`, or `InvalidInput` (details key `q`) when it is empty, longer than
    200 characters, has no word in it, or has more than 32 words and phrases."""
    q = q.strip()
    if not q:
        raise _refuse("empty_query", "Enter something to search for")
    if len(q) > MAX_QUERY_CHARS:
        raise _refuse("query_too_long", f"Use at most {MAX_QUERY_CHARS} characters")
    words: dict[str, str] = {}  # casefolded to as typed, insertion-ordered: the first spelling of a word counts
    phrases: dict[tuple[str, ...], tuple[str, ...]] = {}

    def add_words(text: str) -> None:
        for word in _typed_words(text):
            words.setdefault(_fold(word), word)

    start = 0
    for quoted in _PHRASE.finditer(q):
        add_words(q[start : quoted.start()])
        phrase = _typed_words(quoted.group(1))
        if len(phrase) == 1:
            add_words(phrase[0])
        elif phrase:
            phrases.setdefault(tuple(_fold(word) for word in phrase), tuple(phrase))
        start = quoted.end()
    add_words(q[start:])  # an unclosed quote is a separator like any other
    if not words and not phrases:
        raise _refuse("no_words", "Use at least one letter or digit")
    if len(words) + len(phrases) > MAX_TERMS:
        raise _refuse("too_many_terms", f"Use at most {MAX_TERMS} words and quoted phrases")
    return Terms(
        words=tuple(words),
        phrases=tuple(phrases),
        typed_words=tuple(words.values()),
        typed_phrases=tuple(phrases.values()),
    )
