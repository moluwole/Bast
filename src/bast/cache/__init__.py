"""The `cache` feature: named stores (memory, Redis/Valkey), keys scoped to the organization by default, action
results cached behind their policy, and HTTP validators on REST `get` and `list`. See `docs/features/cache.md`.

Importing this package imports neither redis nor the model layer."""

from bast.cache.api import Cache, cache
from bast.cache.declare import Cached

__all__ = ["Cache", "Cached", "cache"]
