"""Testing an app's search: waiting for SQL Server's full-text index to take in what was committed, and the driver
test suite every search backend must pass (`DriverSuite`)."""

import os
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final

import pytest
import pytest_asyncio
from pydantic import SecretStr

from bast.testing.database import FULL_TEXT_TIMEOUT, wait_for_full_text

if TYPE_CHECKING:
    from bast.app import Bast
    from bast.search.results import SearchPage

__all__ = ["FULL_TEXT_TIMEOUT", "DriverSuite", "suite_database_url", "wait_for_full_text"]

SUITE_MODELS: Final = "bast.testing._search_suite"
"""The module declaring the suite's model, `SuiteNote`."""
SUITE_FEATURES: Final = ("database", "auth", "organizations", "search")
_SUITE_KEY: Final = SecretStr("bast-driver-suite-secret-key-at-least-32-bytes")


def suite_database_url(tmp_path: Path) -> str:
    """The database `DriverSuite` runs on, chosen as Bast's pytest plugin chooses it: `BAST_TEST_DATABASE_URL`, then
    `TEST_DATABASE_URL`, else a SQLite file under `tmp_path`; under pytest-xdist a server database is this worker's
    own, `<name>_<worker>` (created when missing; a URL already ending so is kept). A server database whose name
    does not say it is for tests is refused (`check_safe_to_empty`, RuntimeError) before anything is created."""
    from bast.testing.database import URL_VARIABLES, check_safe_to_empty, database_name, test_database_url
    from bast.testing.pytest import _backend_name, _worker_server_url  # pyright: ignore[reportPrivateUsage]

    url = next((value for name in URL_VARIABLES if (value := os.environ.get(name))), None)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    if url and worker and _backend_name(url) != "sqlite":
        check_safe_to_empty(url)
        if database_name(url).endswith(f"_{worker}"):
            return url  # already this worker's (Bast's own suite splits the URL as each worker starts)
    return _worker_server_url(url, worker) or test_database_url(tmp_path)


def _note() -> Any:
    """The suite's model (importing its module registers it). A plain import of the submodule: it is found
    through `sys.modules` (imported again when `_isolated` removed it), never a stale attribute of the package."""
    import bast.testing._search_suite as suite_models

    return suite_models.SuiteNote


def _framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")


@contextmanager
def _isolated() -> Generator[None]:
    """The suite's model registered only inside, with only Bast's own models and actions beside it (the app under
    test's are set aside); afterwards the models, actions, policies, hooks, settings and configured database are as
    they were, and the models mapped again for the features they were configured for, so an app the session built
    before keeps working."""
    from bast import actions, hooks, policies
    from bast.models import registry
    from bast.settings import configure_settings, get_settings
    from bast.testing.database import keep_configured_database

    with keep_configured_database():
        saved_hooks = hooks.get_hooks()
        saved_settings = get_settings()
        saved_features = registry._configured  # pyright: ignore[reportPrivateUsage]
        sys.modules.pop(SUITE_MODELS, None)
        try:
            with (
                registry._registry_snapshot(keep=lambda model: _framework(model.__module__)),  # pyright: ignore[reportPrivateUsage]
                policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
                actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
            ):
                for name, spec in list(actions.registry.items()):
                    owner: Any = getattr(spec.action_cls, "__bast_crud_model__", None) or spec.action_cls
                    if not actions.is_bast_action(owner):
                        del actions.registry[name]
                        if (builtin := actions.displaced.pop(name, None)) is not None:
                            actions.registry[name] = builtin  # the built-in the app's action set aside is back
                yield
        finally:
            sys.modules.pop(SUITE_MODELS, None)
            registry._start_over()  # pyright: ignore[reportPrivateUsage]  # the suite's model was mapped: unmap it
            if saved_features is not None:  # and map the session's models again
                registry.configure(
                    features=saved_features[0],
                    public_ids=saved_features[1],
                    extensions=saved_features[2],
                    organization_owners=saved_features[3],
                )
            hooks.install(saved_hooks)
            configure_settings(saved_settings)


async def _clean(engine: Any, existing: set[str], in_database: bool, allowed_root: Path) -> None:
    """Leave the database as the suite found it: the tables it created dropped, the ones that were there emptied."""
    from bast.models import registry
    from bast.search.sql import TABLE
    from bast.search.tables import drop_search_tables, entries, state
    from bast.testing.database import drop_tables, empty_tables

    if in_database:
        async with engine.connect() as conn:
            if TABLE in existing:
                await conn.execute(entries.delete())
                if state.name in existing:
                    await conn.execute(state.delete())
            else:
                await drop_search_tables(conn)
            await conn.commit()
    tables = registry.metadata.sorted_tables
    if any(table.name in existing for table in tables):
        await empty_tables(engine, allowed_root=allowed_root)
    created = [table for table in tables if table.name not in existing]
    await drop_tables(engine, allowed_root=allowed_root, tables=created)


class DriverSuite:
    """The tests every search backend passes: subclass it in a test module, setting `backend` to the backend's name,
    and pytest runs them (async, with pytest-asyncio, in auto or strict mode).

        class TestMyDriver(DriverSuite):
            backend = "mine"

    Each test builds an app with the `database`, `auth`, `organizations` and `search` features on `backend`,
    searching the suite's own tenant model `SuiteNote` (title weighing 3, body 1; `status` a filter and a facet).
    The database is chosen as Bast's pytest plugin chooses it (`suite_database_url`): it must be one the tests may
    empty. The suite creates the tables that are missing and, after each test, drops those it created and empties
    the others (a session's own tables are emptied, never dropped). The suite's app is built for each test, and
    the models are mapped again afterwards for the features they had, so an app the session built keeps working.
    The tests cover matching (every term), ranking by weight, organization isolation (of the hits, and of what the
    driver itself finds and counts), deletion, re-indexing, a
    filter or facet value changed, a rolled-back change, filters, facets, pages, and the facet refusal rule: an
    external backend refuses at startup a model with both facets and a policy scope."""

    backend: ClassVar[str]
    """The backend's name, as `SEARCH_BACKEND` takes it."""
    language: ClassVar[str] = "english"

    def _build(self, url: str) -> "Bast":
        from bast import Bast, Settings

        settings = Settings(_env_file=None, database_url=url, app_key=_SUITE_KEY, search_backend=self.backend)  # pyright: ignore[reportCallIssue]
        return Bast(modules=[SUITE_MODELS], features=SUITE_FEATURES, settings=settings)

    @asynccontextmanager
    async def app(self, tmp_path: Path) -> AsyncGenerator["Bast"]:
        """The suite's app on `backend`, with its tables (and, for an in-database backend, the search tables);
        the database left as it was found afterwards."""
        from bast.models import registry
        from bast.search import runtime
        from bast.search.sql import TABLE
        from bast.search.tables import create_search_tables
        from bast.testing.database import (
            check_safe_to_empty,
            full_text_installed,
            release_configured_database,
            table_names,
        )

        url = suite_database_url(tmp_path)
        check_safe_to_empty(url, allowed_root=tmp_path)
        with _isolated():
            try:
                app = self._build(url)
                engine = app.database.engine
                in_database = runtime().driver.kind == "in_database"
                if in_database and engine.dialect.name == "mssql" and not await full_text_installed(engine):
                    pytest.skip("SQL Server's Full-Text Search component is not installed here")
                existing = await table_names(engine)
                try:
                    async with engine.connect() as conn:
                        await conn.run_sync(registry.metadata.create_all)
                        if in_database and TABLE not in existing:
                            await create_search_tables(conn, self.language)
                        await conn.commit()
                    yield app
                finally:
                    await _clean(engine, existing, in_database, tmp_path)
            finally:
                await release_configured_database()

    @pytest_asyncio.fixture
    async def search_app(self, tmp_path: Path) -> AsyncIterator["Bast"]:
        """The suite's app on `backend` (see `app`)."""
        async with self.app(tmp_path) as app:
            yield app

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
        ours = await self.note(acme, "Travel budget")
        theirs = await self.note(globex, "Travel budget")
        assert self.ids(await self.search(acme, "budget")) == [ours]
        assert self.ids(await self.search(globex, "budget")) == [theirs]
        assert self.ids(await self.search(None, "budget")) == []

    async def test_a_query_reads_only_its_organization(self, search_app: "Bast") -> None:
        """What the driver itself finds, before Bast re-loads it, is one organization's: an external driver's
        `query` returns no candidate, and its `facets` count no entry, of another organization or of the global
        partition. (Every hit is re-loaded through the scoped query, so the hits alone would not show a driver
        that reads every organization; its candidates and its facet counts do.)"""
        from bast.search import runtime
        from bast.search.drivers import Entry

        acme, globex = await self.organization("acme"), await self.organization("globex")
        ours = await self.note(acme, "Merger plan", status="open")
        theirs = sorted([await self.note(globex, "Merger plan", status="closed") for _ in range(2)])
        driver = runtime().driver
        if driver.kind == "external":
            stray = Entry("SuiteNote", theirs[-1] + 50, None, ("Merger plan", None, None, None), {"status": "draft"})
            await driver.index([stray])  # an entry in the global partition: no tenant search may read it
        assert await self._candidates(acme, "merger") == [ours]
        assert await self._candidates(globex, "merger") == theirs
        assert (await self.search(acme, "merger", facets=True)).facets == {"status": {"open": 1}}
        assert (await self.search(globex, "merger", facets=True)).facets == {"status": {"closed": 2}}

    async def test_no_organization_finds_nothing(self, search_app: "Bast") -> None:
        """A caller with no organization gets an empty page of a tenant model: no hits, and no facet counts."""
        org = await self.organization()
        await self.note(org, "Travel budget", status="open")
        page = await self.search(None, "budget", facets=True)
        assert (self.ids(page), page.facets, page.next_cursor) == ([], {"status": {}}, None)

    async def test_highest_id_is_the_largest_record_id_held_in_the_partition(self, search_app: "Bast") -> None:
        """An external driver's `highest_id(model, organization)`: the largest record id it holds an entry for in
        that partition, whether the record still exists or not (None: it holds none). Another organization's
        entries do not count. An in-database driver has no `highest_id`."""
        from bast.search import runtime
        from bast.search.drivers import Entry

        driver = runtime().driver
        if driver.kind != "external":
            # An in-database driver keeps its entries with the records: it has no highest_id, and must not grow one.
            assert not hasattr(driver, "highest_id")
            return
        acme, globex = await self.organization("acme"), await self.organization("globex")
        assert await driver.highest_id("SuiteNote", acme) is None
        first = await self.note(acme, "Fleet report")
        theirs = await self.note(globex, "Fleet report")
        assert await driver.highest_id("SuiteNote", acme) == first
        # An entry whose record is gone (deleted by raw SQL) still counts: it is what a reindex must clear.
        await driver.index([Entry("SuiteNote", theirs + 50, acme, ("Fleet report", None, None, None), {})])
        assert await driver.highest_id("SuiteNote", acme) == theirs + 50
        assert await driver.highest_id("SuiteNote", globex) == theirs

    async def _delete_by_raw_sql(self, search_app: "Bast", *ids: int) -> None:
        name = _note().__table__.name  # the suite's own table; the ids are whole numbers
        async with search_app.database.engine.begin() as conn:
            await conn.exec_driver_sql(f"DELETE FROM {name} WHERE id IN ({', '.join(str(int(i)) for i in ids)})")

    async def _candidates(self, org: int, q: str) -> list[int]:
        """The record ids the driver itself matches (an external driver's orphans included; every hit is
        re-loaded, so `search` never shows them)."""
        from bast.search import runtime
        from bast.search.terms import parse_terms

        driver = runtime().driver
        if driver.kind != "external":
            return self.ids(await self.search(org, q))
        return sorted(c.record_id for c in await driver.query("SuiteNote", parse_terms(q), org, {}, 50, 0))

    async def test_a_reindex_drops_the_entries_of_the_newest_records_deleted_behind_bast(
        self, search_app: "Bast"
    ) -> None:
        """Records deleted by raw SQL, the newest among them (ids past the last live record): after a reindex
        their entries are gone from the matches and the facet counts."""
        from bast.search.reindex import reindex_inline

        org = await self.organization()
        kept = await self.note(org, "Fleet report", status="draft")
        newest = [await self.note(org, "Fleet report", status="closed") for _ in range(2)]
        await self._delete_by_raw_sql(search_app, *newest)
        await reindex_inline("SuiteNote", None, echo=lambda line: None)
        assert await self._candidates(org, "fleet") == [kept]
        assert (await self.search(org, "fleet", facets=True)).facets == {"status": {"draft": 1}}

    async def test_a_reindex_drops_every_entry_of_a_model_whose_records_were_all_deleted_behind_bast(
        self, search_app: "Bast"
    ) -> None:
        """Every record deleted by raw SQL: after a reindex nothing of them is matched or counted."""
        from bast.search.reindex import reindex_inline

        org = await self.organization()
        gone = [await self.note(org, "Fleet report", status="closed") for _ in range(2)]
        await self._delete_by_raw_sql(search_app, *gone)
        await reindex_inline("SuiteNote", None, echo=lambda line: None)
        assert await self._candidates(org, "fleet") == []
        assert (await self.search(org, "fleet", facets=True)).facets == {"status": {}}

    async def test_clear_removes_entries_through_an_id_only(self, search_app: "Bast") -> None:
        """An external driver's `clear(model, organization, through_id=...)` removes every entry of the partition
        whose record id is at most `through_id`, whether its record still exists or not (the entry of one deleted
        behind Bast's back goes, from the hits and the facet counts), and leaves every entry past it (a record
        saved since a reindex read its bounds). An in-database driver has no `clear`."""
        from bast import context, system
        from bast.search import runtime
        from bast.search.drivers import Entry

        driver = runtime().driver
        if driver.kind != "external":
            # An in-database driver keeps its entries with the records: it has no clear, and must not grow one.
            assert not hasattr(driver, "clear")
            return
        org = await self.organization()
        gone = await self.note(org, "Fleet report", status="closed")
        kept = await self.note(org, "Fleet report", status="draft")
        async with context(actor=system("driver-suite"), org=org):
            record = await _note().query().where(id=gone).first()
            assert record is not None
            await record.delete()
        # The entry a raw SQL delete would have left behind: the record is gone, its entry is not.
        await driver.index([Entry("SuiteNote", gone, org, ("Fleet report", None, None, None), {"status": "closed"})])
        new = await self.note(org, "Fleet report", status="open")
        assert (await self.search(org, "fleet", facets=True)).facets == {"status": {"closed": 1, "draft": 1, "open": 1}}
        await driver.clear("SuiteNote", org, through_id=kept)
        page = await self.search(org, "fleet", facets=True)
        assert (self.ids(page), page.facets) == ([new], {"status": {"open": 1}})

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

    async def test_a_changed_filter_value_is_followed(self, search_app: "Bast") -> None:
        """Changing only a filter (and facet) field: the search filters and counts by the new value."""
        from bast import context, system

        org = await self.organization()
        note = await self.note(org, "Hiring plan", status="open")
        async with context(actor=system("driver-suite"), org=org):
            record = await _note().query().where(id=note).first()
            assert record is not None
            record.status = "closed"
            await record.save()
        assert self.ids(await self.search(org, "hiring", status="closed")) == [note]
        assert self.ids(await self.search(org, "hiring", status="open")) == []
        assert (await self.search(org, "hiring", facets=True)).facets == {"status": {"closed": 1}}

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

    async def test_a_filter_reads_any_value_an_entry_holds(self, search_app: "Bast") -> None:
        """An external driver filters by every column of `Entry.values`, one the model's `Meta.search` does not name
        included: Bast holds a global model whose rows belong to an organization to the caller's that way."""
        from bast.search import runtime
        from bast.search.drivers import Entry
        from bast.search.terms import parse_terms

        driver = runtime().driver
        if driver.kind != "external":
            return
        texts = ("Harbour lease", None, None, None)
        await driver.index([Entry("SuiteNote", n, None, texts, {"owner_id": owner}) for n, owner in ((1, 7), (2, 8), (3, 7))])
        terms = parse_terms("harbour")
        for owner, expected in ((7, [1, 3]), (8, [2]), (9, [])):
            candidates = await driver.query("SuiteNote", terms, None, {"owner_id": owner}, 10, 0)
            assert [candidate.record_id for candidate in candidates] == expected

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

    async def test_facets_on_a_model_whose_policy_scope_came_after_startup(self, search_app: "Bast") -> None:
        """The startup refusal has a second line: a policy scope registered after the app was built (a module
        imported late) makes an external backend refuse facets for the model at query time, rather than count
        records the scope hides; the search itself still runs. An in-database backend counts over the scoped
        query."""
        from bast.errors import ConfigurationError
        from bast.policies import scope
        from bast.search import runtime

        org = await self.organization()
        await self.note(org, "Fleet report", status="open")
        await self.note(org, "Fleet report", status="draft")
        scope(_note())(lambda actor, query: query.where(status__in=["open", "closed"]))
        if runtime().driver.kind == "external":
            with pytest.raises(ConfigurationError, match=r"SuiteNote.*policy scope"):
                await self.search(org, "fleet", facets=True)
            assert len(self.ids(await self.search(org, "fleet"))) == 1
        else:
            assert (await self.search(org, "fleet", facets=True)).facets == {"status": {"open": 1}}

    async def test_facets_on_a_model_with_a_policy_scope(self, tmp_path: Path) -> None:
        """An external backend refuses at startup a model with both facets and a policy scope (its counts would
        reveal records the scope hides); an in-database one counts over the scoped query, so it builds."""
        from bast.errors import ConfigurationError
        from bast.policies import scope
        from bast.search import runtime
        from bast.search.drivers import driver_factory
        from bast.testing.database import check_safe_to_empty, release_configured_database

        external = driver_factory(self.backend)(self.language).kind == "external"
        url = suite_database_url(tmp_path)
        check_safe_to_empty(url, allowed_root=tmp_path)
        with _isolated():
            try:
                model = _note()
                scope(model)(lambda actor, query: query.where(status__in=["open", "closed"]))
                if external:
                    with pytest.raises(ConfigurationError, match=r"SuiteNote.*facets.*policy scope"):
                        self._build(url)
                else:
                    self._build(url)
                    assert runtime().driver.kind == "in_database"
            finally:
                await release_configured_database()  # the database feature installed before search refused
