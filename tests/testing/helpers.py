"""Helpers shared by `bast.testing`'s own tests (the fixtures are in conftest.py)."""

from typing import Any

from bast.testing import TestClient


async def make(client: TestClient, name: str = "sprocket") -> dict[str, Any]:
    """Create a gizmo (over REST) and answer it as REST renders it."""
    created: dict[str, Any] = (await client.call("create_gizmo", {"name": name})).ok()
    return created
