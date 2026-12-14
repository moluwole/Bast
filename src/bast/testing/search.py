"""Testing an app's search: waiting for SQL Server's full-text index to take in what was committed, and the driver
test suite every search backend must pass (`DriverSuite`)."""

import asyncio
import importlib
import os
import sys
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from bast.database.dialect import dialect_name

if TYPE_CHECKING:
    from bast.app import Bast
    from bast.search.results import SearchPage

FULL_TEXT_TIMEOUT: Final = 10.0
"""How long `wait_for_full_text` waits, in seconds."""


async def wait_for_full_text(session: AsyncSession | AsyncConnection) -> None:
    """On SQL Server, wait until its full-text index has taken in the committed rows (it fills in the
    background, a short while after the commit); on every other database, return at once.

    Raises `AssertionError` when the index is still filling after 10 seconds."""
    if dialect_name(session) != "mssql":
        return
    for _ in range(int(FULL_TEXT_TIMEOUT / 0.1)):
        await asyncio.sleep(0.1)  # change tracking starts after the commit: idle (0) right away is not yet "done"
        status = await session.scalar(text("SELECT FULLTEXTCATALOGPROPERTY('bast_search', 'PopulateStatus')"))
        if status == 0:
            return
    raise AssertionError(f"SQL Server's full-text index was not filled within {FULL_TEXT_TIMEOUT:g} seconds")


SUITE_MODELS: Final = "bast.testing._search_suite"
"""The module declaring the suite's model, `SuiteNote`."""
SUITE_FEATURES: Final = ("database", "auth", "organizations", "search")
_SUITE_KEY: Final = SecretStr("bast-driver-suite-secret-key-at-least-32-bytes")


def _note() -> Any:
    """The suite's model (importing its module registers it). Through `sys.modules`, never the package's attribute,
    which still holds the module an earlier test imported."""
    return importlib.import_module(SUITE_MODELS).SuiteNote


def _framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")


@contextmanager
def _isolated() -> Generator[None]:
    """The suite's model registered only inside, with only Bast's own models and actions beside it (the app under
    test's are set aside); afterwards the models, actions, policies, hooks and settings are as they were (every
    model unmapped: the next `configure()` maps afresh)."""
    from bast import actions, hooks, policies
    from bast.models import registry
    from bast.settings import configure_settings, get_settings

    saved_hooks = hooks.get_hooks()
    saved_settings = get_settings()
    sys.modules.pop(SUITE_MODELS, None)
    try:
        with (
            registry._registry_snapshot(keep=lambda model: _framework(model.__module__)),  # pyright: ignore[reportPrivateUsage]
            policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
            actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        ):
            for name, spec in list(actions.registry.items()):
                owner: Any = getattr(spec.action_cls, "__bast_crud_model__", None) or spec.action_cls
                if not _framework(owner.__module__):
                    del actions.registry[name]
            yield
    finally:
        sys.modules.pop(SUITE_MODELS, None)
        registry._start_over()  # pyright: ignore[reportPrivateUsage]
        hooks.install(saved_hooks)
        configure_settings(saved_settings)


class DriverSuite:
    """The tests every search backend passes: subclass it in a test module, setting `backend` to the backend's name,
    and pytest runs them (they are async: run them with `pytest-asyncio` in auto mode, as Bast's own suite does).

        class TestMyDriver(DriverSuite):
            backend = "mine"

    Each test builds an app with the `database`, `auth`, `organizations` and `search` features on `backend`, searching the
    suite's own tenant model `SuiteNote` (title weighing 3, body 1; `status` a filter and a facet), on
    `TEST_DATABASE_URL` or else a SQLite file of the test's own. They cover matching (every term), ranking by weight,
    organization isolation, deletion, re-indexing, a rolled-back change, filters, facets, pages, and the facet
    refusal rule: an external backend refuses at startup a model with both facets and a policy scope."""

    backend: ClassVar[str]
    """The backend's name, as `SEARCH_BACKEND` takes it."""
    language: ClassVar[str] = "english"

    def _build(self, tmp_path: Path) -> "Bast":
        from bast import Bast, Settings

        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/driver-suite.db"
        settings = Settings(_env_file=None, database_url=url, app_key=_SUITE_KEY, search_backend=self.backend)  # pyright: ignore[reportCallIssue]
        return Bast(modules=[SUITE_MODELS], features=SUITE_FEATURES, settings=settings)

    @pytest.fixture
    async def search_app(self, tmp_path: Path) -> AsyncIterator["Bast"]:
        """The suite's app on `backend`, with its tables (and, for an in-database backend, the search tables)."""
        from bast.database import engine as bast_db
        from bast.models import registry
        from bast.search import runtime
        from bast.search.tables import create_search_tables, drop_search_tables

        with _isolated():
            app = self._build(tmp_path)
            engine = app.database.engine
            in_database = runtime().driver.kind == "in_database"
            try:
                async with engine.connect() as conn:
                    if in_database and dialect_name(conn) == "mssql":
                        installed = await conn.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')"))
                        if installed != 1:
                            pytest.skip("SQL Server's Full-Text Search component is not installed here")
                    await conn.run_sync(registry.metadata.create_all)
                    if in_database:
                        await create_search_tables(conn, self.language)
                    await conn.commit()
                yield app
            finally:
                async with engine.connect() as conn:
                    if in_database:
                        await drop_search_tables(conn)
                    await conn.run_sync(registry.metadata.drop_all)
                    await conn.commit()
                await engine.dispose()
                bast_db.reset()

    # --- helpers ------------------------------------------------------------------------------------

    @staticmethod
    async def organization(name: str = "acme") -> int:
        from bast import context, system
        from bast.organizations import Organization

        async with context(actor=system("driver-suite"), org=None):
            org = Organization(name=name, slug=name)
            await org.save()
            return org.id

    @staticmethod
    async def note(org: int, title: str, body: str | None = None, status: str = "open") -> int:
        from bast import context, system

        async with context(actor=system("driver-suite"), org=org):
            note = _note()(title=title, body=body, status=status)
            await note.save()
            return note.id

    @staticmethod
    async def search(org: int | None, q: str, **options: Any) -> "SearchPage[Any]":
        from bast import Actor, context
        from bast._context import current_context

        reader = Actor(type="user", id="driver-suite", roles=frozenset())
        async with context(actor=reader, org=org):
            await wait_for_full_text(current_context().session)
            return await _note().search(q, **options)

    @staticmethod
    def ids(page: "SearchPage[Any]") -> list[int]:
        return [hit.record.id for hit in page.hits]

    # --- the suite ------------------------------------------------------------------------------------

    async def test_every_term_must_match(self, search_app: "Bast") -> None:
        org = await self.organization()
        both = await self.note(org, "Lease renewal", "signed by both parties")
        await self.note(org, "Lease termination")
        await self.note(org, "Contract renewal")
        page = await self.search(org, "lease renewal")
        assert self.ids(page) == [both]
        [hit] = page.hits
        assert [hit.snippet[start:end].lower() for start, end in hit.matches] == ["lease", "renewal"]
        assert (hit.source, hit.passage) == ("", 0)

    async def test_ranks_by_weight(self, search_app: "Bast") -> None:
        org = await self.organization()
        in_body = await self.note(org, "Quarterly report", "the invoice totals are attached")
        in_title = await self.note(org, "Invoice totals", "quarterly report attached")
        page = await self.search(org, "invoice")
        assert self.ids(page) == [in_title, in_body]
        assert page.hits[0].score > page.hits[1].score

    async def test_organizations_are_isolated(self, search_app: "Bast") -> None:
        acme = await self.organization("acme")
        globex = await self.organization("globex")
        ours = await self.note(acme, "Warehouse inventory")
        theirs = await self.note(globex, "Warehouse inventory")
        assert self.ids(await self.search(acme, "warehouse")) == [ours]
        assert self.ids(await self.search(globex, "warehouse")) == [theirs]
        assert self.ids(await self.search(None, "warehouse")) == []

    async def test_a_deleted_record_is_gone(self, search_app: "Bast") -> None:
        from bast import context, system

        org = await self.organization()
        kept = await self.note(org, "Office supplies")
        gone = await self.note(org, "Office furniture")
        async with context(actor=system("driver-suite"), org=org):
            record = await _note().query().where(id=gone).first()
            assert record is not None
            await record.delete()
        assert self.ids(await self.search(org, "office")) == [kept]

    async def test_reindexing_replaces_the_entry(self, search_app: "Bast") -> None:
        from bast import context, system

        org = await self.organization()
        note = await self.note(org, "Budget draft")
        async with context(actor=system("driver-suite"), org=org):
            record = await _note().query().where(id=note).first()
            assert record is not None
            record.title = "Forecast final"
            await record.save()
        assert self.ids(await self.search(org, "budget")) == []
        assert self.ids(await self.search(org, "forecast")) == [note]

    async def test_a_rolled_back_change_is_invisible(self, search_app: "Bast") -> None:
        from bast import context, system

        org = await self.organization()
        with pytest.raises(RuntimeError):
            async with context(actor=system("driver-suite"), org=org):
                await _note()(title="Vendor agreement").save()
                raise RuntimeError("roll it back")
        assert self.ids(await self.search(org, "vendor")) == []

    async def test_filters_and_facets(self, search_app: "Bast") -> None:
        org = await self.organization()
        open_one = await self.note(org, "Travel expenses", status="open")
        await self.note(org, "Travel expenses", status="closed")
        await self.note(org, "Travel expenses", status="closed")
        assert self.ids(await self.search(org, "travel", status="open")) == [open_one]
        page = await self.search(org, "travel", facets=True)
        assert page.facets == {"status": {"closed": 2, "open": 1}}
        assert (await self.search(org, "travel", status="draft", facets=True)).facets == {"status": {}}

    async def test_pages_through_every_hit_once(self, search_app: "Bast") -> None:
        org = await self.organization()
        made = {await self.note(org, f"Meeting minutes {n}") for n in range(5)}
        seen: list[int] = []
        after: str | None = None
        for _ in range(3):
            page = await self.search(org, "meeting", first=2, after=after)
            seen += self.ids(page)
            after = page.next_cursor
        assert after is None
        assert sorted(seen) == sorted(made)

    async def test_facets_on_a_model_with_a_policy_scope(self, tmp_path: Path) -> None:
        """An external backend refuses at startup a model with both facets and a policy scope (its counts would
        reveal records the scope hides); an in-database one counts over the scoped query, so it builds."""
        from bast.database import engine as bast_db
        from bast.errors import ConfigurationError
        from bast.policies import scope
        from bast.search import runtime
        from bast.search.drivers import driver_factory

        external = driver_factory(self.backend)(self.language).kind == "external"
        with _isolated():
            model = _note()
            scope(model)(lambda actor, query: query.where(status__in=["open", "closed"]))
            if external:
                with pytest.raises(ConfigurationError, match=r"SuiteNote.*facets.*policy scope"):
                    self._build(tmp_path)
            else:
                app = self._build(tmp_path)
                assert runtime().driver.kind == "in_database"
                await app.database.engine.dispose()
                bast_db.reset()
