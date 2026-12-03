"""Policies. Task 5 replaces `apply_scopes` with per-model policy scopes."""

from typing import TYPE_CHECKING

from bast.context import Actor

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query


def apply_scopes[M: "Model"](model: type[M], actor: Actor, query: "Query[M]") -> "Query[M]":
    """Narrow `query` to what `actor` may see. Scopes can only add conditions, never remove them."""
    return query
