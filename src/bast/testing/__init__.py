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

__all__ = ["ALL_DOORS", "Result", "TestApiKey", "TestClient", "Via", "doors_for", "status_for"]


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
    raise AttributeError(f"module 'bast.testing' has no attribute {name!r}")
