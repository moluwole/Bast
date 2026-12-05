import os

# Set these before `app` is imported: importing it builds the app from the environment, and a real
# environment variable wins over .env, so the tests never touch your development database.
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["APP_KEY"] = "test-key-for-the-notes-tests-at-least-32-bytes"
os.environ["QUEUE_DRIVER"] = "memory"
os.environ["MAIL_MAILER"] = "memory"

from collections.abc import AsyncIterator  # noqa: E402
from pathlib import Path  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from bast import Bast, Settings  # noqa: E402
from bast.database import engine as database  # noqa: E402
from bast.mail import register_transport  # noqa: E402
from bast.mail.transports.memory import MemoryTransport  # noqa: E402
from bast.models import registry  # noqa: E402

from app import create_app  # noqa: E402

@pytest.fixture
def outbox() -> MemoryTransport:
    """The mail the app sends, kept in memory: registered as the `memory` transport before the app is built."""
    transport = MemoryTransport()
    register_transport("memory", lambda config: transport)
    return transport


@pytest.fixture
async def app(tmp_path: Path, outbox: MemoryTransport) -> AsyncIterator[Bast]:
    """A new app on a new SQLite file, with its tables made from the models."""
    built = create_app(
        Settings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/notes.db",
            app_key=SecretStr("test-key-for-the-notes-tests-at-least-32-bytes"),
            queue_driver="memory",
            mail_mailer="memory",
            storage_root=str(tmp_path / "storage"),
            app_url="http://notes.test",
        )
    )
    async with built.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    yield built
    await built.database.engine.dispose()
    database.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://notes.test") as c:
        yield c
