"""Closing disks: the app's shutdown (the ASGI lifespan, and the `panther` commands' `_closing`)
awaits every disk's close(), and `bast.storage.close()` does the same for a script."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

import bast.storage
from bast import Bast, Settings
from bast.cli import _closing  # pyright: ignore[reportPrivateUsage]
from bast.hooks import get_hooks


class FakeS3Disk:
    """Shaped like `S3Disk` as far as closing goes: it records that it was closed."""

    name = "fake"

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def _app(tmp_path: Path) -> tuple[Bast, FakeS3Disk]:
    app = Bast(
        modules=[], features=["storage"],
        settings=Settings(app_key=SecretStr("closing-tests-key-at-least-32-bytes-long"), storage_root=str(tmp_path / "s")),
    )
    disks = get_hooks().storage
    assert disks is not None
    fake = FakeS3Disk()
    disks._all["fake"] = fake  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    return app, fake


async def test_the_asgi_lifespan_closes_every_disk(tmp_path: Path, fresh_process: None) -> None:
    app, fake = _app(tmp_path)
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
    sent: list[str] = []

    async def receive() -> dict[str, Any]:
        return next(messages)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message["type"])

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert fake.closed == 1


async def test_panther_commands_close_every_disk(tmp_path: Path, fresh_process: None) -> None:
    app, fake = _app(tmp_path)

    async def work() -> str:
        return "done"

    assert await _closing(app, work()) == "done"
    assert fake.closed == 1


async def test_a_script_closes_the_disks_with_bast_storage_close(tmp_path: Path, fresh_process: None) -> None:
    _app_built, fake = _app(tmp_path)
    await bast.storage.close()
    assert fake.closed == 1


async def test_bast_storage_close_without_storage_does_nothing() -> None:
    assert get_hooks().storage is None
    await bast.storage.close()


def test_close_is_exported() -> None:
    assert "close" in bast.storage.__all__
    with pytest.raises(TypeError):
        bast.storage.close(1)  # type: ignore[call-arg]
