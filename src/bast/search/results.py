"""What a search returns (`SearchPage`, of `SearchHit`s) and the cursor that pages through it.

A cursor is an offset into the ranked hits plus a key naming the search it belongs to (the model, the terms,
the filters and the facets asked for), so a cursor reused with another search is refused rather than read as a
position in it. Offsets stop at `MAX_DEPTH`: a search shows at most the first 1,000 hits.

On the database backend the offset counts visible hits, and the cursor is readable (`encode_cursor`). On an
external backend it counts the driver's candidates, the ones the caller's policy scopes hid included, so it is
sealed (`seal_cursor`): AES-256-GCM (`cryptography`) with a key derived from APP_KEY under the label
"bast.search.cursor", a random nonce per cursor, and the search's key as associated data. It reads as nothing, and a
changed one, or one moved to another search, does not open."""

import base64
import binascii
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from bast.errors import ConfigurationError, FieldError, InvalidInput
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


def cursor_key(
    model: str, terms: Terms, filters: Mapping[str, Any], facets: Sequence[str], *, across: bool = False
) -> str:
    """The key a cursor carries: the first 16 hex digits of the SHA-256 of the model's registry name, the terms,
    the filters (sorted by name), the facets asked for (in any order) and whether it searches across organizations."""
    canonical = json.dumps(
        {
            "model": model,
            "words": terms.words,
            "phrases": terms.phrases,
            "filters": sorted(filters.items()),
            "facets": sorted(facets),
            **({"across": True} if across else {}),
        },
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def encode_cursor(offset: int, key: str) -> str:
    """A cursor for the hits from `offset` on, in the search `key` names (url-safe base64 JSON)."""
    raw = json.dumps({"o": offset, "k": key}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _refused(code: str, reason: str) -> InvalidInput:
    return InvalidInput(f"Invalid cursor: {reason}", details={"after": FieldError(code=code, message=reason)})


def decode_cursor(cursor: str, key: str) -> int:
    """The offset `cursor` carries, or `InvalidInput` (details key `after`) when it is not a cursor (not text, or
    over `MAX_CURSOR_CHARS` characters included), belongs to another search than `key`, or is `MAX_DEPTH` or more
    hits deep."""
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_CHARS:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise _refused("invalid_cursor", "Not a search cursor")
    try:
        payload: Any = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise _refused("invalid_cursor", "Not a search cursor") from None
    if not isinstance(payload, dict) or set(cast(dict[str, Any], payload)) != {"o", "k"}:
        raise _refused("invalid_cursor", "Not a search cursor")
    offset, found = cast(dict[str, Any], payload)["o"], cast(dict[str, Any], payload)["k"]
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise _refused("invalid_cursor", "Not a search cursor")
    if found != key:
        raise _refused("cursor_mismatch", "This cursor belongs to a different search")
    if offset >= MAX_DEPTH:
        raise _refused("cursor_too_deep", f"A search shows at most the first {MAX_DEPTH} hits")
    return offset


CURSOR_KEY_LABEL: Final = b"bast.search.cursor"
"""The label the sealing key of an external backend's cursors is derived from APP_KEY under (`bast.keys`)."""
_NONCE_BYTES: Final = 12
_KEY_CHARS: Final = 16


def aesgcm() -> Any:
    """`cryptography`'s AESGCM class, or ConfigurationError naming the package to install (checked at startup too)."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        pass
    else:
        return AESGCM
    # raised outside the `except`, so the exception has no __context__
    raise ConfigurationError(
        "An external search backend seals its cursors with 'cryptography': pip install cryptography (or 'Bast[jobs]')"
    )


def seal_cursor(offset: int, key: str) -> str:
    """A sealed cursor for the candidates from `offset` on, in the search `key` names: `<key>.<sealed offset>`
    (url-safe base64 of the nonce, the encrypted offset and the tag), always with the current APP_KEY.
    `ConfigurationError` without a usable APP_KEY."""
    from bast.keys import derived_key

    cipher = aesgcm()
    secret = derived_key(CURSOR_KEY_LABEL)
    if secret is None:
        raise ConfigurationError("An external search backend seals its cursors with a key from APP_KEY: set APP_KEY")
    nonce = os.urandom(_NONCE_BYTES)
    sealed = cipher(secret).encrypt(nonce, offset.to_bytes(4, "big"), key.encode())
    return f"{key}.{base64.urlsafe_b64encode(nonce + sealed).decode().rstrip('=')}"


def open_cursor(cursor: str, key: str) -> int:
    """The offset a `seal_cursor` cursor carries, opened with APP_KEY, APP_KEY_NEXT or an APP_KEY_PREVIOUS; or
    `InvalidInput` (details key `after`), as `decode_cursor` refuses one: not a sealed cursor (changed, sealed with
    another key, or too long), another search's, or `MAX_DEPTH` or more deep."""
    from bast.keys import candidate_keys

    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_CHARS:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise _refused("invalid_cursor", "Not a search cursor")
    found, _, body = cursor.partition(".")
    if len(found) != _KEY_CHARS or not body:
        raise _refused("invalid_cursor", "Not a search cursor")
    if found != key:
        raise _refused("cursor_mismatch", "This cursor belongs to a different search")
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (ValueError, binascii.Error):
        raise _refused("invalid_cursor", "Not a search cursor") from None
    cipher = aesgcm()
    from cryptography.exceptions import InvalidTag  # installed: aesgcm() found the package

    nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    for secret in candidate_keys(CURSOR_KEY_LABEL):
        try:
            opened = cipher(secret).decrypt(nonce, sealed, key.encode())
        except (InvalidTag, ValueError):
            continue
        offset = int.from_bytes(opened, "big")
        if offset >= MAX_DEPTH:
            raise _refused("cursor_too_deep", f"A search shows at most the first {MAX_DEPTH} hits")
        return offset
    raise _refused("invalid_cursor", "Not a search cursor")
