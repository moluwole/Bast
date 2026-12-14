"""`search()`: full-text search of several models at once, the hits merged by reciprocal rank fusion.

It is built only on `Model.search`, so each model is searched as `list` would read it (organization first, then the
actor's policy scopes). It never reads entries itself."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from bast._context import current_context
from bast.errors import ConfigurationError, InvalidInput

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.search.results import SearchPage

RANK_OFFSET: Final = 60
"""The constant in reciprocal rank fusion: a hit at rank `r` (1 is best) scores `1 / (RANK_OFFSET + r)`."""


@dataclass(frozen=True)
class CrossHit:
    """One record found by `search()`: the model it came from (its registry name), the record, and the fused score.

    `snippet`, `matches`, `source` and `passage` are the same as on a `SearchHit`."""

    model: str
    record: "Model"
    score: float
    snippet: str
    matches: tuple[tuple[int, int], ...]
    source: str
    """`""` for the record's own fields."""
    passage: int
    """0 for the record's own fields."""


@dataclass(frozen=True)
class SearchResults:
    """What `search()` returns: the merged hits, best first."""

    hits: list[CrossHit]


async def search(
    q: str,
    *,
    in_: "Sequence[type[Model]]",
    limit: int = 10,
    per: Literal["record"] = "record",
) -> SearchResults:
    """Search several models at once in the current context and merge their hits by reciprocal rank fusion:
    `await search("late fee", in_=[Contract, Note], limit=10)`.

    Each model is searched with its own scoping and ranking; a hit's score is `1 / (60 + rank)` in its model, and
    hits are ordered by it, ties going to the model listed first in `in_`.

    Raises `MissingContextError` outside a context, `ConfigurationError` when the `search` feature is off or a model
    has no `Meta.search`, and `InvalidInput` for an empty `in_`, a `limit` under 1 or over `max_page_size`, an unusable query or a `per` that
    is not yet open (`"passage"` arrives with documents)."""
    from bast.search import runtime
    from bast.settings import get_settings

    current_context()  # MissingContextError outside one, before anything else
    runtime()  # ConfigurationError when the search feature is off
    models: list[type[Model]] = list(dict.fromkeys(in_))
    if not models:
        raise InvalidInput("in_ must name at least one model", details={"in_": "Name at least one model"})
    for model in models:
        if model.__bast__.search is None:
            raise ConfigurationError(f"{model.__name__} is not searchable: declare what it searches in Meta.search")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("limit must be a positive integer", details={"limit": "Must be a positive integer"})
    max_size = get_settings().max_page_size
    if limit > max_size:
        raise InvalidInput(
            f"limit must be at most {max_size} (max_page_size)", details={"limit": f"At most {max_size}"}
        )
    if str(per) == "passage":
        raise InvalidInput(
            'per="passage" arrives with documents: only per="record" is available', details={"per": "Not yet available"}
        )
    if per != "record":  # pyright: ignore[reportUnnecessaryComparison]
        raise InvalidInput(f'per must be "record", not {per!r}', details={"per": 'Must be "record"'})

    ranked: list[tuple[float, int, CrossHit]] = []
    for position, model in enumerate(models):
        page: SearchPage[Model] = await model.search(q, first=limit)
        for rank, hit in enumerate(page.hits, start=1):
            score = 1 / (RANK_OFFSET + rank)
            cross = CrossHit(
                model=model.__bast__.name,
                record=hit.record,
                score=score,
                snippet=hit.snippet,
                matches=hit.matches,
                source=hit.source,
                passage=hit.passage,
            )
            ranked.append((score, position, cross))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return SearchResults(hits=[item[2] for item in ranked[:limit]])


__all__ = ["CrossHit", "SearchResults", "search"]
