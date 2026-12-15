"""Turning an external driver's candidates into hits: every candidate is re-loaded through the model's scoped query.

An external index holds no policy data, and may hold an entry whose record has since changed or gone, so what it
finds is only a candidate. Each batch of candidates is loaded with the model's query in the current context
(organization first, then the actor's policy scopes, then the search's filters: `Query.get`); a candidate that query
does not return is dropped. Batches of candidates (`size + 1`, then doubling) are read until the page is full and
one more visible candidate shows there is more, the candidates run out, `MAX_DEPTH` candidates have been passed, or
`CANDIDATE_BUDGET` candidates have been read for this page, a constant that does not depend on `size`.

A page carries a cursor only when that one more *visible* candidate was found: a page cut short by the budget
ends the search there, so neither an empty page with a cursor nor a cursor's presence says that records the caller
cannot see match. Pages are therefore approximate on a model with policy scopes: where many candidates in a row are
hidden, a page can come back short, and the visible hits past them are not reached.

The cursor's offset counts candidates, not hits, so the next page resumes in the driver's ranking exactly where this
one stopped; that count includes the hidden candidates, so the cursor is sealed (`bast.search.results.seal_cursor`).
How long a search takes still grows with the hidden candidates read (up to `CANDIDATE_BUDGET`)."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Final

from bast.search.drivers import Candidate
from bast.search.results import MAX_DEPTH

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query
    from bast.search.database import Ranked

CANDIDATE_BUDGET: Final = 500
"""The most candidates one page reads past its offset, whatever `first` is (or `first + 1`, for a page larger than
this). A constant, so a caller who varies `first` learns at most whether this many hidden candidates outrank a
visible one, never roughly how many (Shadow r2 N1). 500 is five pages of the default `MAX_PAGE_SIZE` (100): a page
of a model whose scope hides most matches still fills, while the work a search can cost stays bounded (at most 500
ids loaded, in at most 8 driver calls, the batches doubling); the budget before it, 10 batches of `first + 1`, read
up to 1,010."""
MAX_BATCHES: Final = 10
"""The most batches of candidates read to fill one page: a safety bound; the doubling batches reach
`CANDIDATE_BUDGET` first."""

type Fetch = Callable[[int, int], Awaitable[list[Candidate]]]
"""Reads candidates from the driver: `fetch(limit, offset)`."""


async def reload_scoped[M: "Model"](
    query: "Query[M]", fetch: Fetch, *, offset: int, size: int
) -> tuple["list[Ranked]", int | None]:
    """A page of at most `size` hits from the candidates `fetch` reads from `offset` on, each a record `query`
    returns in the current context (loaded, its snippet not cut yet: `bast.search.database.finish`), best first;
    and the candidate offset the next page starts at (None: no more)."""
    from bast.search.database import Ranked

    hits: list[Ranked] = []
    position = offset
    budget = max(CANDIDATE_BUDGET, size + 1)
    batch = size + 1  # a page with nothing hidden: one driver call and one load
    for _ in range(MAX_BATCHES):
        want = min(batch, offset + budget - position, MAX_DEPTH - position)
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
            c = candidate
            hits.append(Ranked(c.record_id, c.score, c.source, c.passage, c.texts, record=record))
        position += len(candidates)
        if len(candidates) < want:
            return hits, None  # the candidates ran out
        batch *= 2
    return hits, None  # no further visible hit found within the budget: no cursor
