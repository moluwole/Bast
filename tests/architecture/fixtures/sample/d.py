"""Imports c back lazily and e only for type checking: neither can cause an import-time cycle."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests.architecture.fixtures.sample import e
else:
    import json as e_runtime  # the else branch runs at import time

    _ = e_runtime


def name() -> str:
    from tests.architecture.fixtures.sample import c

    return c.NAME


def typed(value: "e.Marker") -> object:
    return value
