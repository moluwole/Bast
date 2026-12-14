"""What a search returns (`SearchPage`, of `SearchHit`s) and the cursor that pages through it.

A cursor is an offset into the ranked hits plus a key naming the search it belongs to (the model, the terms,
the filters and the facets asked for), so a cursor reused with another search is refused rather than read as a
position in it. Offsets stop at `MAX_DEPTH`: a search shows at most the first 1,000 hits."""

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from bast.errors import InvalidInput
from bast.search.terms import Terms

if TYPE_CHECKING:
    from bast.models.base import Model

MAX_DEPTH: Final = 1000
"""How many hits deep a search goes: a cursor past this is refused."""
MAX_CURSOR_CHARS: Final = 512
"""The longest text read as a cursor (one Bast writes is under 60 characters)."""


@dataclass(frozen=True)
class PassageHit:
    """Another matching passage of a hit's record (documents arrive later: none yet)."""

    source: str
    passage: int
    snippet: str
    matches: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class SearchHit[M: "Model"]:
    """One record found, scored by its best matching entry; the snippet, source and passage are that entry's.

    `matches` are `(start, end)` character offsets of the matched words in `snippet` (no markup)."""

    record: M
    score: float
    snippet: str
    matches: tuple[tuple[int, int], ...]
    source: str
    """`""` for the record's own fields."""
    passage: int
    """0 for the record's own fields."""
    passages: tuple[PassageHit, ...] = ()


@dataclass(frozen=True)
class SearchPage[M: "Model"]:
    """A page of hits, best first. `facets` counts the matched records per value of each facet asked for;
    pass `next_cursor` as `after` for the next page (None on the last). There is no total."""

    hits: list[SearchHit[M]]
    facets: dict[str, dict[str, int]]
    next_cursor: str | None


def cursor_key(model: str, terms: Terms, filters: Mapping[str, Any], facets: Sequence[str]) -> str:
    """The key a cursor carries: the first 16 hex digits of the SHA-256 of the model's registry name, the terms,
    the filters (sorted by name) and the facets asked for (in any order)."""
    canonical = json.dumps(
        {
            "model": model,
            "words": terms.words,
            "phrases": terms.phrases,
            "filters": sorted(filters.items()),
            "facets": sorted(facets),
        },
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def encode_cursor(offset: int, key: str) -> str:
    """A cursor for the hits from `offset` on, in the search `key` names (url-safe base64 JSON)."""
    raw = json.dumps({"o": offset, "k": key}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _refused(reason: str) -> InvalidInput:
    return InvalidInput(f"Invalid cursor: {reason}", details={"after": reason})


def decode_cursor(cursor: str, key: str) -> int:
    """The offset `cursor` carries, or `InvalidInput` (details key `after`) when it is not a cursor (not text, or
    over `MAX_CURSOR_CHARS` characters included), belongs to another search than `key`, or is `MAX_DEPTH` or more
    hits deep."""
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_CHARS:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise _refused("Not a search cursor")
    try:
        payload: Any = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise _refused("Not a search cursor") from None
    if not isinstance(payload, dict) or set(cast(dict[str, Any], payload)) != {"o", "k"}:
        raise _refused("Not a search cursor")
    offset, found = cast(dict[str, Any], payload)["o"], cast(dict[str, Any], payload)["k"]
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise _refused("Not a search cursor")
    if found != key:
        raise _refused("This cursor belongs to a different search")
    if offset >= MAX_DEPTH:
        raise _refused(f"A search shows at most the first {MAX_DEPTH} hits")
    return offset
