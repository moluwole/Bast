"""Each searchable model's declaration fingerprint (`SearchSpec.fingerprint`), as its entries were last built.

`panther search:reindex` saves the fingerprint of each model it rebuilds (`save_fingerprints`). When the app starts
(database backend), a model whose stored fingerprint differs from its code, or that has none (its entries were
never built by a reindex of every organization), is logged as a warning naming the command (`warn_changed`): it
warns, never refuses. The values live
in `search_state` under `fingerprint:<model>`; the statements are `bast.search.sql`'s."""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Final

from bast.search.sql import Session, read_state, write_state

if TYPE_CHECKING:
    from bast.models.base import Model

_logger: Final = logging.getLogger("bast.search")

PREFIX: Final = "fingerprint:"


async def stored_fingerprints(session: Session) -> dict[str, str]:
    """The stored fingerprint of each model, by the model's registry name."""
    stored = await read_state(session, PREFIX)
    return {key.removeprefix(PREFIX): value for key, value in stored.items()}


async def save_fingerprints(session: Session, models: "Iterable[type[Model]]") -> None:
    """Store the current fingerprint of each of `models` (searchable models)."""
    values: dict[str, str] = {}
    for model in models:
        spec = model.__bast__.search
        if spec is not None:
            values[f"{PREFIX}{model.__bast__.name}"] = spec.fingerprint
    await write_state(session, values)


def searchable_models(features: frozenset[str]) -> "list[type[Model]]":
    """The models with a `Meta.search` that `features` enable, by name."""
    from bast.models import registry

    found = [
        model
        for model in registry.models.values()
        if model.__bast__.search is not None and model.__bast__.enabled(features)
    ]
    return sorted(found, key=lambda model: model.__bast__.name)


async def warn_changed(session: Session) -> None:
    """Log one warning for each searchable model whose stored fingerprint differs from its code, or is missing."""
    from bast.hooks import get_hooks

    stored = await stored_fingerprints(session)
    for model in searchable_models(get_hooks().features):
        name = model.__bast__.name
        spec = model.__bast__.search
        assert spec is not None
        fingerprint = stored.get(name)
        if fingerprint is None:
            _logger.warning("%s has never been indexed: run 'panther search:reindex %s'", name, name)
        elif fingerprint != spec.fingerprint:
            _logger.warning("%s's search declaration changed: run 'panther search:reindex %s'", name, name)
