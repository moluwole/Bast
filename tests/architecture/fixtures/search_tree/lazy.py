"""Imports `bast.search` only inside a function and for type checking: neither loads it with search off."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bast.search.results import SearchPage


def describe(page: "SearchPage[Any]") -> str:
    from bast.search import runtime

    return f"{runtime.__name__}: {len(page.hits)}"
