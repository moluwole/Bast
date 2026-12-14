"""The search runtime the `search` feature installs (`bast.hooks.Hooks.search`)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SearchRuntime:
    backend: str
    """`database` (the app's database's own full-text search) or `memory`."""
    language: str
    """The text-search language, one of `bast.search.config.LANGUAGES`."""
