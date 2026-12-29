"""`search()`: full-text search of several models at once, the hits merged by reciprocal rank fusion.

It is built only on what `Model.search` runs (`bast.search.database.rank_model`, then `finish`), so each model is
searched as `list` would read it (organization first, then the actor's policy scopes). It never reads entries
itself. Each model is ranked for up to `limit` hits; only the `limit` hits the merge keeps have their records loaded
and their snippets cut."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from bast._context import current_context
from bast.errors import ConfigurationError, FieldError, InvalidInput

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.search.results import SearchHit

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
    across_organizations: bool = False,
) -> SearchResults:
    """Search several models at once in the current context and merge their hits by reciprocal rank fusion:
    `await search("late fee", in_=[Contract, Note], limit=10)`.

    Each model is searched with its own scoping and ranking; a hit's score is `1 / (60 + rank)` in its model, and
    hits are ordered by it, ties going to the model listed first in `in_`.

    A global model whose rows belong to an organization is searched in the context's, as `Model.search` does it;
    `across_organizations=True` searches every organization's rows of such models. A tenant model stays in its own.

    Raises `MissingContextError` outside a context, `ConfigurationError` when the `search` feature is off or a model
    has no `Meta.search`, and `InvalidInput` for an empty `in_`, a `limit` under 1 or over `max_page_size`, an unusable query or a `per` that
    is not yet open (`"passage"` arrives with documents)."""
    from bast.search import runtime
    from bast.settings import get_settings

    current_context()  # MissingContextError outside one, before anything else
    runtime()  # ConfigurationError when the search feature is off
    models: list[type[Model]] = list(dict.fromkeys(in_))
    if not models:
        raise InvalidInput("in_ must name at least one model", details={"in_": FieldError(code="no_models", message="Name at least one model")})
    for model in models:
        if model.__bast__.search is None:
            raise ConfigurationError(f"{model.__name__} is not searchable: declare what it searches in Meta.search")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidInput("limit must be a positive integer", details={"limit": FieldError(code="must_be_positive", message="Must be a positive integer")})
    max_size = get_settings().max_page_size
    if limit > max_size:
        raise InvalidInput(
            f"limit must be at most {max_size} (max_page_size)", details={"limit": FieldError(code="above_maximum", message=f"At most {max_size}")}
        )
    if str(per) == "passage":
        raise InvalidInput(
            'per="passage" arrives with documents: only per="record" is available', details={"per": FieldError(code="not_supported", message="Not yet available")}
        )
    if per != "record":  # pyright: ignore[reportUnnecessaryComparison]
        raise InvalidInput(f'per must be "record", not {per!r}', details={"per": FieldError(code="invalid_choice", message='Must be "record"')})

    from bast.search.database import Ranked, RankedPage, finish, rank_model

    pages: list[RankedPage[Model]] = [
        await rank_model(model, q, first=limit, across_organizations=across_organizations) for model in models
    ]
    fused: list[tuple[float, int, int, Ranked]] = []
    for position, page in enumerate(pages):
        fused.extend((1 / (RANK_OFFSET + rank), position, rank, hit) for rank, hit in enumerate(page.hits, start=1))
    fused.sort(key=lambda item: (-item[0], item[1], item[2]))
    kept = fused[:limit]
    # Only the merged hits have their records loaded and their snippets cut: one load per model.
    finished: dict[tuple[int, int], SearchHit[Model]] = {}
    for position, page in enumerate(pages):
        mine = [hit for _, at, _, hit in kept if at == position]
        for done in await finish(page, mine) if mine else []:
            finished[(position, done.record.id)] = done
    hits: list[CrossHit] = []
    for score, position, _, hit in kept:
        done = finished.get((position, hit.record_id))
        if done is None:  # deleted since it was ranked
            continue
        hits.append(
            CrossHit(
                model=models[position].__bast__.name,
                record=done.record,
                score=score,
                snippet=done.snippet,
                matches=done.matches,
                source=done.source,
                passage=done.passage,
            )
        )
    return SearchResults(hits=hits)


__all__ = ["CrossHit", "SearchResults", "search"]
