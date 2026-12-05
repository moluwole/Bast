"""Test your Bast app: a client that runs it and calls its actions through every door.

`TestClient` is loaded on first use, so `import bast.testing` imports no optional dependency;
building a client needs the `testing` extra (`pip install 'Bast[testing]'`).
"""

from typing import TYPE_CHECKING, Any

from bast.testing.result import ALL_DOORS, Result, Via, status_for

if TYPE_CHECKING:
    from bast.testing.acting import TestApiKey
    from bast.testing.client import TestClient
    from bast.testing.doors import doors_for
    from bast.testing.factories import Factory, Sequence, SubFactory, reset_all_sequences

__all__ = [
    "ALL_DOORS",
    "Factory",
    "Result",
    "Sequence",
    "SubFactory",
    "TestApiKey",
    "TestClient",
    "Via",
    "doors_for",
    "reset_all_sequences",
    "status_for",
]

_FACTORY_NAMES = ("Factory", "Sequence", "SubFactory", "reset_all_sequences")


def __getattr__(name: str) -> Any:
    if name == "TestClient":
        from bast.testing.client import TestClient

        return TestClient
    if name == "TestApiKey":
        from bast.testing.acting import TestApiKey

        return TestApiKey
    if name == "doors_for":
        from bast.testing.doors import doors_for

        return doors_for
    if name in _FACTORY_NAMES:
        from bast.testing import factories

        return getattr(factories, name)
    raise AttributeError(f"module 'bast.testing' has no attribute {name!r}")
