"""Planted: a module outside search that imports `bast.search` at module level (loading it with search off)."""

from bast.search import runtime

RUNTIME = runtime
