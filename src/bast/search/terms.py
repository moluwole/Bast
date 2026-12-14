"""Reading the caller's query: words and quoted phrases, never a database's search syntax.

Only runs of word characters (`\\w`) survive: everything else, engine operators included (`AND`, `-`, `*`,
`NEAR(...)`), is a separator, so `late AND -fee*` is the three words `late`, `and` and `fee`. Text in double
quotes is a phrase (its words must appear next to each other, in order); an unclosed quote is ignored, its
text read as plain words. Words are casefolded, and a repeated word or phrase counts once."""

import re
from dataclasses import dataclass
from typing import Final

from bast.errors import InvalidInput

MAX_QUERY_CHARS: Final = 200
MAX_TERMS: Final = 32
"""The most words and phrases, together, a query may have."""

_PHRASE: Final = re.compile(r'"([^"]*)"')
_SEPARATOR: Final = re.compile(r"\W+")


@dataclass(frozen=True)
class Terms:
    """What a query searches for: every word and every phrase must match."""

    words: tuple[str, ...]
    phrases: tuple[tuple[str, ...], ...]
    """Each phrase's words, two or more (a quoted single word is a word)."""


def _words(text: str) -> list[str]:
    return [word for word in _SEPARATOR.split(text.casefold()) if word]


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
