"""Turning an external driver's candidates into hits: every candidate is re-loaded through the model's scoped query.

An external index holds no policy data, and may hold an entry whose record has since changed or gone, so what it
finds is only a candidate. Each batch of candidates is loaded with the model's query in the current context
(organization first, then the actor's policy scopes, then the search's filters: `Query.get`); a candidate that query
does not return is dropped. Batches of `size + 1` candidates are read until the page is full and one more visible
candidate shows there is more, the candidates run out, `MAX_DEPTH` candidates have been passed, or `MAX_BATCHES`
batches have been read. Pages are therefore approximate on a model with policy scopes: a page can come back short
with a cursor when many candidates in a row are hidden.

The cursor's offset counts candidates, not hits, so the next page resumes in the driver's ranking exactly where this
one stopped."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Final

from bast.search.drivers import Candidate
from bast.search.results import MAX_DEPTH, SearchHit
from bast.search.snippets import make_snippet
from bast.search.terms import Terms

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query

MAX_BATCHES: Final = 10
"""The most batches of candidates read to fill one page."""

type Fetch = Callable[[int, int], Awaitable[list[Candidate]]]
"""Reads candidates from the driver: `fetch(limit, offset)`."""


async def reload_scoped[M: "Model"](
    query: "Query[M]", fetch: Fetch, terms: Terms, *, offset: int, size: int
) -> tuple[list[SearchHit[M]], int | None]:
    """A page of at most `size` hits from the candidates `fetch` reads from `offset` on, each a record `query`
    returns in the current context, best first; and the candidate offset the next page starts at (None: no more)."""
    hits: list[SearchHit[M]] = []
    position = offset
    for _ in range(MAX_BATCHES):
        want = min(size + 1, MAX_DEPTH - position)
        if want <= 0:
            return hits, None
        candidates = await fetch(want, position)
        ids = [candidate.record_id for candidate in candidates]
        loaded: list[Any] = await query.where(id__in=ids).get() if ids else []
        records: dict[int, M] = {record.id: record for record in loaded}
        for n, candidate in enumerate(candidates):
            record = records.get(candidate.record_id)
            if record is None:  # hidden from the caller, filtered out, or gone
                continue
            if len(hits) == size:
                return hits, position + n  # a further visible hit: the next page starts with it
            snippet, matches = make_snippet(candidate.texts, terms)
            hits.append(SearchHit(record, candidate.score, snippet, matches, candidate.source, candidate.passage))
        position += len(candidates)
        if len(candidates) < want:
            return hits, None  # the candidates ran out
    return hits, position if position < MAX_DEPTH else None
