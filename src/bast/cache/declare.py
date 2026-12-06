"""`Cached`: how an action (or a model's generated `list` and `get`) caches its result. Imports nothing heavy:
the kernel and the model layer read it when an action or model is declared."""

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from bast.errors import ConfigurationError


@dataclass(frozen=True, init=False)
class Cached:
    """Cache an action's result for `ttl` seconds, keyed by its inputs, organization and caller.

    `tags` (strings, or Models for their plural): what invalidates it; by default the action's models (its
    resource and record parameters), so a committed write to them drops it. `store`: a store named in
    config/cache.py (default: CACHE_STORE). The policy still runs on every call.

    On REST `get` and `list`: `http_max_age` lets the browser reuse the answer for that many seconds without
    asking (default 0: it asks every time, and gets a 304 when nothing changed). `public=True` lets shared caches
    (proxies, CDNs) keep it too: only for an action whose policy is "public" and whose answer does not depend on
    who asks."""

    ttl: float
    tags: tuple[str, ...] | None
    http_max_age: int
    public: bool
    store: str | None
    declared_tags: tuple[Any, ...] | None = field(repr=False, compare=False)

    def __init__(
        self,
        *,
        ttl: float,
        tags: Iterable[Any] | None = None,
        http_max_age: int = 0,
        public: bool = False,
        store: str | None = None,
    ) -> None:
        from bast.cache.runtime import tag_names

        if isinstance(ttl, bool) or not isinstance(ttl, int | float) or not (math.isfinite(ttl) and ttl > 0):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Cached: ttl must be a finite number of seconds above 0, got {ttl!r}")
        if isinstance(http_max_age, bool) or not isinstance(http_max_age, int) or http_max_age < 0:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Cached: http_max_age must be a whole number of seconds, 0 or more, got {http_max_age!r}")
        if not isinstance(public, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("Cached: public must be True or False")
        if store is not None and (not isinstance(store, str) or not store):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError("Cached: store must be the name of a store in config/cache.py")
        names: tuple[str, ...] | None = None
        if tags is not None:
            try:
                # Models are named now if they are declared; a Model class keeps its name when resolved later.
                names = tuple(tag_names(tags))
            except (TypeError, ValueError) as exc:
                raise ConfigurationError(f"Cached: tags: {exc}") from None
        object.__setattr__(self, "ttl", float(ttl))
        object.__setattr__(self, "tags", names)
        object.__setattr__(self, "http_max_age", http_max_age)
        object.__setattr__(self, "public", public)
        object.__setattr__(self, "store", store)
        object.__setattr__(self, "declared_tags", None if tags is None else tuple(tags))

    def with_tags(self, tags: tuple[str, ...]) -> "Cached":
        """A copy whose tags are `tags` (the default tags of the action it was declared on)."""
        copy = Cached(ttl=self.ttl, tags=tags, http_max_age=self.http_max_age, public=self.public, store=self.store)
        return copy
