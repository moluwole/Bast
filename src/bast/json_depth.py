"""How deeply a JSON text nests, measured before it is decoded (`REQUEST_MAX_JSON_DEPTH`).

Every door checks the JSON it receives with `too_deep` before decoding it: a REST JSON body and a
multipart field's JSON, a GraphQL HTTP body (and a multipart request's `operations` and `map`), every
message on `/realtime` and `/graphql` over WebSocket, and an `/mcp` body. A text nested past the cap is
refused as malformed input, in the door's own shape, before a decoder or the code after it can recurse
on it: Python's `json` raises `RecursionError` some thousand levels down (a 500 and a traceback, which
anonymous clients could otherwise ask for at will), orjson decodes 1024 levels but encodes only 254,
and the code between them recurses too.

Depth counts from the text's root: `[]` and `{}` are depth 1, and a GraphQL variable's value sits two
levels below the body's root (`{"variables": {"v": …}}`).

The check costs two `count` calls on an ordinary body: a text with no more brackets than the cap
cannot nest past it. Only one with more is measured, with C-level scans (no Python loop per byte):
its strings are cut out, the brackets left are kept, and the deepest point of their running sum is
taken. An unterminated string counts its brackets: such a text is not JSON, refused either way.
"""

import re
from itertools import accumulate, count
from operator import sub
from typing import Final

_STRING: Final = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
"""A JSON string, escapes and all (the unrolled form: no backtracking per character)."""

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
    brackets = _STRING.sub(b"", data).translate(_WEIGHT, _NOT_BRACKET)
    return max(map(sub, accumulate(brackets), count(1)), default=0) > max_depth
