"""HTTP caching on the REST `get` and `list` routes (with the `cache` feature on).

Every 200 answer carries a strong `ETag` (a digest of its body) and `Cache-Control`; a request whose
`If-None-Match` matches it (weak comparison, `*` included) is answered `304 Not Modified` with no body. The
action ran first, policy included: a caller the policy now refuses gets the refusal, never a 304.

`Cache-Control` is `private, no-cache` (a browser may keep the answer but asks again each time, cheaply with
the ETag), `private, max-age=N` with `Cached(http_max_age=N)`, and `public` only with `Cached(public=True)`,
which the action may declare only when its policy is `"public"`. Every answer varies on the credentials, and
a private one on the organization header too, so no shared cache serves an answer made for one signed-in
caller to another: a public action's anonymous answer is the one entry shared.
"""

import hashlib

from starlette.requests import Request
from starlette.responses import Response

from bast.cache.declare import Cached
from bast.settings import Settings

_CREDENTIAL_HEADERS = ("Authorization", "X-API-Key")


def etag_of(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def cache_control(cached: Cached | None) -> str:
    visibility = "public" if cached is not None and cached.public else "private"
    age = 0 if cached is None else cached.http_max_age
    return f"{visibility}, max-age={age}" if age else f"{visibility}, no-cache"


def matches(if_none_match: str | None, etag: str) -> bool:
    """Whether an If-None-Match header names `etag` (weak comparison: `W/` is ignored), or is `*`."""
    if not if_none_match:
        return False
    wanted = etag.removeprefix("W/")
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate == "*" or candidate.removeprefix("W/") == wanted:
            return True
    return False


def vary(cached: Cached | None, organization_header: str) -> str:
    """The Vary header: the credentials always (a public action may still answer a signed-in caller its own
    way), and the organization header unless the action is public (a public action runs in no organization)."""
    if cached is not None and cached.public:
        return ", ".join(_CREDENTIAL_HEADERS)
    return ", ".join((*_CREDENTIAL_HEADERS, organization_header))


def answer(request: Request, body: bytes, cached: Cached | None, settings: Settings) -> Response:
    """The 200 answer for `body` with its caching headers, or a 304 when the client holds it already."""
    etag = etag_of(body)
    headers = {"ETag": etag, "Cache-Control": cache_control(cached), "Vary": vary(cached, settings.organization_header)}
    if matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(body, status_code=200, headers=headers, media_type="application/json")
