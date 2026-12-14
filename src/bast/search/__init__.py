"""The `search` feature: full-text search of the models that declare what to search. See `docs/features/search.md`.

Importing this package imports neither the model layer nor a database driver."""

import sys
from types import ModuleType
from typing import TYPE_CHECKING, Any

from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast.search._runtime import SearchRuntime
    from bast.search.across import CrossHit, SearchResults, search

__all__ = ["CrossHit", "SearchResults", "runtime", "search"]


def __getattr__(name: str) -> object:
    # Loaded on first use, so importing this package imports neither the model layer nor a database driver.
    if name in ("CrossHit", "SearchResults", "search"):
        from bast.search import across

        return getattr(across, name)
    raise AttributeError(f"module 'bast.search' has no attribute {name!r}")


def runtime() -> "SearchRuntime":
    """The installed search runtime. Raises `ConfigurationError` when the `search` feature is off."""
    from bast.hooks import get_hooks

    installed = get_hooks().search
    if installed is None:
        raise ConfigurationError("the search feature is off: add 'search' to features in config/app.py")
    return installed


class _CallableModule(ModuleType):
    """`bast.search` is both this package and the `search()` function that `bast` exports under the same name.
    Importing any `bast.search.*` module makes Python set the package as `bast.search`, replacing the function, so
    the package is callable: `await bast.search("late fee", in_=[...])` works whichever of the two `bast.search` is."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        from bast.search.across import search

        return search(*args, **kwargs)


sys.modules[__name__].__class__ = _CallableModule
