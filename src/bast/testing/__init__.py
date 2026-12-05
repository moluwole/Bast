"""Test your Bast app: a client that runs it and calls its actions through every door.

`TestClient` is loaded on first use, so `import bast.testing` imports no optional dependency;
building a client needs the `testing` extra (`pip install 'Bast[testing]'`).
"""

from typing import TYPE_CHECKING, Any

from bast.testing.result import ALL_DOORS, Result, Via, status_for

if TYPE_CHECKING:
    from bast.testing.client import TestClient

__all__ = ["ALL_DOORS", "Result", "TestClient", "Via", "status_for"]


def __getattr__(name: str) -> Any:
    if name == "TestClient":
        from bast.testing.client import TestClient

        return TestClient
    raise AttributeError(f"module 'bast.testing' has no attribute {name!r}")
