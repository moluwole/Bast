"""`DriverSuite` is safe inside another project's test session: it picks the test database as Bast's pytest plugin
does (`BAST_TEST_DATABASE_URL` first, one database per xdist worker, the `test`-in-the-name guard), never drops a
table it did not create, and leaves the models an app of the session mapped."""

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, inspect, select

from bast._context import context, system
from bast.database import Database
from bast.database.engine import create_engine
from bast.models import registry
from bast.organizations import Organization
from bast.search.drivers.memory import MemoryDriver
from bast.search.tables import create_search_tables, entries
from bast.testing import pytest as plugin
from bast.testing.search import DriverSuite, suite_database_url

SYSTEM = system("test")


class MemorySuite(DriverSuite):
    backend = "memory"


class DatabaseSuite(DriverSuite):
    backend = "database"


def test_url_prefers_bast_test_database_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/bast_test.db")
    monkeypatch.setenv("TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/plain_test.db")
    assert suite_database_url(tmp_path) == f"sqlite+aiosqlite:///{tmp_path}/bast_test.db"
    monkeypatch.delenv("BAST_TEST_DATABASE_URL")
    monkeypatch.delenv("TEST_DATABASE_URL")
    assert suite_database_url(tmp_path).startswith(f"sqlite+aiosqlite:///{tmp_path}/")


def test_url_is_split_per_xdist_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    split: list[tuple[str, str]] = []

    def worker_database_url(url: str, worker: str) -> str:
        split.append((url, worker))
        return url + "_" + worker

    monkeypatch.setattr(plugin, "worker_database_url", worker_database_url)
    monkeypatch.delenv("BAST_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/app_test")
    assert suite_database_url(tmp_path) == "postgresql+asyncpg://u:p@127.0.0.1:1/app_test_gw1"
    # A URL already split for this worker (Bast's own suite splits it at start-up) is not split again.
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/app_test_gw1")
    assert suite_database_url(tmp_path) == "postgresql+asyncpg://u:p@127.0.0.1:1/app_test_gw1"
    assert split == [("postgresql+asyncpg://u:p@127.0.0.1:1/app_test", "gw1")]


def test_url_split_is_guarded_before_any_database_is_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin, "worker_database_url", lambda url, worker: pytest.fail("created one"))
    monkeypatch.delenv("BAST_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/production")
    with pytest.raises(RuntimeError, match="test"):
        suite_database_url(tmp_path)


async def test_refuses_a_database_not_named_for_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("BAST_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/production")
    with pytest.raises(RuntimeError, match="test"):  # refused before connecting (nothing listens on port 1)
        async with MemorySuite().app(tmp_path):
            pass


async def test_keeps_the_tables_it_did_not_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A session's tables (created once per session by Bast's plugin, say) are emptied, never dropped; the tables
    the suite created itself are dropped."""
    url = f"sqlite+aiosqlite:///{tmp_path}/shared_test.db"
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", url)
    engine = create_engine(url)
    async with engine.connect() as conn:
        await conn.run_sync(registry.metadata.create_all)  # the session's own tables: organizations, users, ...
        await create_search_tables(conn, "english")
        await conn.commit()
    await engine.dispose()

    async with DatabaseSuite().app(tmp_path) as app:
        org = await DriverSuite.organization()
        await DriverSuite.note(org, "Lease renewal")
        async with app.database.engine.connect() as conn:
            assert "bast_suite_notes" in await conn.run_sync(lambda sync: inspect(sync).get_table_names())

    engine = create_engine(url)
    async with engine.connect() as conn:
        names = set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
        assert {"organizations", "users", "search_entries"} <= names
        assert "bast_suite_notes" not in names
        assert await conn.scalar(select(func.count()).select_from(Organization.__table__)) == 0
        assert await conn.scalar(select(func.count()).select_from(entries)) == 0
    await engine.dispose()


async def test_an_app_of_the_session_keeps_its_models_mapped(
    tmp_path: Path, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with context(actor=SYSTEM, org=None):
        await Organization(name="acme", slug="acme").save()
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/suite_test.db")  # its own database
    async with MemorySuite().app(tmp_path):
        pass
    assert Organization.__bast__.mapped
    async with context(actor=SYSTEM, org=None):
        assert [org.slug for org in await Organization.query().get()] == ["acme"]


class OrgBlind(MemoryDriver):
    """Indexes each organization's entries in their own partition, but `query` and `facets` read every partition of
    the model, the global one included (Shadow's probe: it passed the whole suite)."""

    def _matched(self, model: str, terms: Any, organization_id: int | None, filters: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        found: list[Any] = []
        for name, org in list(self._entries):  # pyright: ignore[reportPrivateUsage]
            if name == model:
                found += MemoryDriver._matched(self, model, terms, org, filters)  # pyright: ignore[reportPrivateUsage]
        return sorted(found, key=lambda item: (-item[0], item[1].record_id))


class OrgBlindSuite(DriverSuite):
    backend = "orgblind"


async def suite_failures(suite: DriverSuite, tmp_path: Path) -> list[str]:
    """The names of the suite's tests (those run on its app) that fail on its backend."""
    failed: list[str] = []
    tmp_path.mkdir()
    for name in sorted(dir(DriverSuite)):
        test = getattr(suite, name)
        if not name.startswith("test_") or "search_app" not in inspect_signature(test):
            continue
        (tmp_path / name).mkdir(exist_ok=True)
        async with suite.app(tmp_path / name) as app:
            try:
                await test(app)
            except AssertionError:
                failed.append(name)
    return failed


def inspect_signature(function: Any) -> list[str]:
    import inspect as pyinspect

    return list(pyinspect.signature(function).parameters)


async def test_the_suite_fails_a_driver_that_reads_other_organizations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow M2: a driver whose `query` and `facets` read another organization's entries (or the global
    partition's) fails the suite, though every hit is re-loaded through the scoped query and so looks right."""
    import bast.search.drivers as drivers

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("BAST_TEST_DATABASE_URL", raising=False)
    # Registered as `register_driver` would, and taken out again afterwards: other tests list the backends.
    monkeypatch.setitem(drivers._registered, "orgblind", lambda language: OrgBlind())  # pyright: ignore[reportPrivateUsage]
    assert await suite_failures(OrgBlindSuite(), tmp_path / "orgblind")
    assert await suite_failures(MemorySuite(), tmp_path / "memory") == []
