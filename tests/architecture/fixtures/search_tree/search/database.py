"""Read as `bast.search.database`: builds on the scoped query, as the rule asks."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bast.models.query import Query


def scoped(query: "Query[Any]") -> object:
    return query
