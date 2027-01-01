"""How deeply a JSON text nests, measured before it is decoded (`REQUEST_MAX_JSON_DEPTH`).

Every door checks the JSON it receives with `too_deep` before decoding it: a REST JSON body and a
multipart field's JSON, a GraphQL HTTP body (and a multipart request's `operations` and `map`), every
message on `/realtime` and `/graphql` over WebSocket, and an `/mcp` body. A text nested past the cap is
refused as malformed input, in the door's own shape, before a decoder or the code after it can recurse
on it: Python's `json` raises `RecursionError` some thousand levels down (a 500 and a traceback, which
anonymous clients could otherwise ask for at will), the JSON codec (`bast._json`) decodes about 200 levels and encodes 255,
and the code between them recurses too.

Depth counts from the text's root: `[]` and `{}` are depth 1, and a GraphQL variable's value sits two
levels below the body's root (`{"variables": {"v": …}}`).

The check costs two `count` calls on an ordinary body: a text with no more brackets than the cap
cannot nest past it. Only one with more is measured, in time linear in its length and with C-level scans
(no Python loop per byte): its strings are cut out (by splitting on `"` when the text has no backslash, so
no string can hold an escaped quote; else by a regular expression that cannot fail once a string starts,
and so never retries), the brackets left are kept, and their running depth is followed until it first
passes the cap. A text whose last string is unterminated is not JSON, and the door's decode refuses it
whatever is counted after that quote. Cutting the strings out holds the pieces for a moment: a body of
short strings briefly takes some 20 to 50 times its size (tens of MiB at the 1 MiB `REQUEST_MAX_BYTES`, about
what decoding it costs), freed before the next request on the loop; raising `REQUEST_MAX_BYTES` raises it.

Bytes are measured as UTF-8, the only encoding these doors decode (RFC 8259): a door whose decoder would
take another (the standard library's `json` detects UTF-16 and UTF-32 in bytes) decodes the bytes as
strict UTF-8 first and measures the `str`.
"""

import re
from itertools import accumulate, count, repeat
from operator import ge, sub
from typing import Final

_STRING: Final = re.compile(rb'"(?:[^"\\]++|\\.)*+(?:"|\\?\Z)', re.DOTALL)
"""A JSON string, escapes and all, or an unterminated one to the end of the text. Possessive, and it always
matches from a quote, so `sub` scans the text once: a pattern that could fail would be retried from every
later quote (quadratic, on a string of escaped quotes left unterminated)."""

_NOT_BRACKET: Final = bytes(b for b in range(256) if b not in b"[]{}")
_WEIGHT: Final = bytes.maketrans(b"[{]}", b"\x02\x02\x00\x00")
"""An opener weighs 2 and a closer 0, so after `i + 1` brackets the running sum less `i + 1` is the
depth there (openers - closers)."""


def too_deep_message(max_depth: int) -> str:
    """The refusal every door gives a text nested past `max_depth` (it quotes nothing of the text)."""
    return f"The JSON is nested more deeply than allowed ({max_depth} levels)"


def too_deep(data: bytes | str, max_depth: int) -> bool:
    """Whether the JSON text `data` nests more than `max_depth` arrays and objects deep (outside strings)."""
    if isinstance(data, str):
        if data.count("[") + data.count("{") <= max_depth:
            return False
        data = data.encode("utf-8", "surrogatepass")
    elif data.count(b"[") + data.count(b"{") <= max_depth:
        return False
    outside = b"".join(data.split(b'"')[::2]) if b"\\" not in data else _STRING.sub(b"", data)
    depths = map(sub, accumulate(outside.translate(_WEIGHT, _NOT_BRACKET)), count(1))
    return any(map(ge, depths, repeat(max_depth + 1)))
