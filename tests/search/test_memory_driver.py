"""The `memory` search backend (tests/apps/searchmemory.py): changes reach it only once they commit, every hit is
re-loaded through the model's scoped query, and the startup rules every external backend shares (a backend is one
the registry knows; facets on a model with a policy scope are refused)."""

import importlib.metadata
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast._context import Actor, context, system
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.jobs import run_pending
from bast.models import registry
from bast.organizations import Organization
from bast.search import runtime
from bast.search.drivers import register_driver
from bast.search.drivers.memory import MemoryDriver
from bast.search.results import SearchPage
from tests.conftest import ALL_FEATURES
from tests.search.conftest import SEARCHSHOP, SECRET

SEARCHMEMORY = "tests.apps.searchmemory"
SYSTEM = system("test")
READER = Actor(type="user", id="reader", roles=frozenset())
OWNER = Actor(type="user", id="owner", roles=frozenset({"owner"}))


def app_module() -> Any:
    import tests.apps.searchmemory as module

    return module


def settings(tmp_path: Path, **values: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/memory.db"
    return Settings(_env_file=None, database_url=url, app_key=SECRET, queue_driver="memory", **values)  # pyright: ignore[reportCallIssue]


@pytest.fixture
async def notes(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """The searchmemory app on the `memory` backend, with its tables (no search tables: memory needs none)."""
    sys.modules.pop(SEARCHMEMORY, None)
    app = Bast(
        modules=[SEARCHMEMORY],
        features=(*ALL_FEATURES, "jobs", "search"),
        settings=settings(tmp_path, search_backend="memory"),
    )
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def make_org(name: str = "acme") -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name)
        await org.save()
        return org.id


async def find(actor: Actor, org: int, q: str) -> list[str]:
    async with context(actor=actor, org=org):
        page: SearchPage[Any] = await app_module().Note.search(q)
    return [hit.record.title for hit in page.hits]


async def test_applied_after_commit_only(notes: Bast) -> None:
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        await app_module().Note(title="lease renewal").save()
        page = await app_module().Note.search("lease")
        assert page.hits == []  # not yet committed: the index has not seen it
    assert await find(READER, org, "lease") == ["lease renewal"]

    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org):
            await app_module().Note(title="lease rolled back").save()
            raise RuntimeError("roll it back")
    assert await find(READER, org, "lease") == ["lease renewal"]


async def test_savepoint_rolled_back_is_never_applied(notes: Bast) -> None:
    org = await make_org()
    async with context(actor=SYSTEM, org=org) as ctx:
        await app_module().Note(title="kept before").save()
        with pytest.raises(RuntimeError):
            async with ctx.session.begin_nested():
                await app_module().Note(title="kept never").save()
                raise RuntimeError("roll back the savepoint")
        await app_module().Note(title="kept after").save()
    assert sorted(await find(READER, org, "kept")) == ["kept after", "kept before"]


async def test_each_change_applied_once(notes: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    driver = runtime().driver
    assert isinstance(driver, MemoryDriver)
    indexed: list[str] = []
    original = driver.index

    async def counting(entries: Any) -> None:
        indexed.extend(entry.texts[0] for entry in entries)
        await original(entries)

    monkeypatch.setattr(driver, "index", counting)
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        await app_module().Note(title="once").save()
    async with context(actor=SYSTEM, org=org):
        await app_module().Note(title="twice").save()
    assert indexed == ["once", "twice"]


async def test_a_jobs_committed_chunks_are_applied_and_its_failed_chunk_is_not(notes: Bast) -> None:
    org = await make_org()
    app_module().controls.fail_at_row = 3
    async with context(actor=SYSTEM, org=org):
        await app_module().ImportNotes.dispatch(count=3)
    assert await run_pending() == 1
    assert sorted(await find(READER, org, "imported")) == ["imported 1", "imported 2"]


async def test_a_tenant_search_with_no_organization_never_asks_the_driver(
    notes: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller with no organization finds nothing in a tenant model, and the driver is never asked: a third-party
    driver could read "no organization" as "every organization"."""
    driver = runtime().driver
    assert isinstance(driver, MemoryDriver)
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        await app_module().Note(title="budget open").save()
    asked: list[str] = []

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        asked.append("asked")
        raise AssertionError("the driver was asked for a tenant model's records with no organization")

    monkeypatch.setattr(driver, "query", refuse)
    monkeypatch.setattr(driver, "facets", refuse)
    async with context(actor=SYSTEM, org=None):
        page: SearchPage[Any] = await app_module().Note.search("budget")
    assert (page.hits, page.facets, page.next_cursor) == ([], {}, None)
    assert asked == []


async def test_policy_scope_reload_drops_hidden(notes: Bast) -> None:
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        await app_module().Note(title="budget open").save()
        await app_module().Note(title="budget secret", private=True).save()
    assert await find(READER, org, "budget") == ["budget open"]
    assert sorted(await find(OWNER, org, "budget")) == ["budget open", "budget secret"]


async def test_policy_scope_reload_fills_the_page_past_hidden_candidates(notes: Bast) -> None:
    """Hidden candidates ahead of visible ones are skipped, and the page is still filled from later ones."""
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(6):
            await app_module().Note(title=f"plan plan plan {n}", private=True).save()  # ranked first
        for n in range(3):
            await app_module().Note(title=f"plan {n}").save()
    async with context(actor=READER, org=org):
        first = await app_module().Note.search("plan", first=2)
        assert [hit.record.private for hit in first.hits] == [False, False]
        assert first.next_cursor is not None
        rest = await app_module().Note.search("plan", first=2, after=first.next_cursor)
    seen = [hit.record.title for hit in (*first.hits, *rest.hits)]
    assert sorted(seen) == ["plan 0", "plan 1", "plan 2"]
    assert rest.next_cursor is None


def test_facets_with_policy_scope_refused_at_startup(tmp_path: Path, fresh_process: None) -> None:
    sys.modules.pop(SEARCHSHOP, None)
    with pytest.raises(ConfigurationError, match=r"Contract.*facets.*policy scope.*memory"):
        Bast(
            modules=[SEARCHSHOP],
            features=(*ALL_FEATURES, "search"),
            settings=settings(tmp_path, search_backend="memory"),
        )


def test_unknown_backend_refused(tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"'nowhere'.*database, memory"):
        Bast(features=["database", "search"], settings=settings(tmp_path, search_backend="nowhere"))


class FakeEntryPoint:
    name = "packaged"

    def load(self) -> Any:
        return lambda language: PackagedDriver()


class PackagedDriver(MemoryDriver):
    """A driver a package ships, found through the `bast.search.drivers` entry point."""


def test_entry_point_driver_registered(tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    groups: list[str] = []

    def entry_points(*, group: str) -> list[FakeEntryPoint]:
        groups.append(group)
        return [FakeEntryPoint()]

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
    Bast(features=["database", "search"], settings=settings(tmp_path, search_backend="packaged"))
    assert isinstance(runtime().driver, PackagedDriver)
    assert groups == ["bast.search.drivers"]
    with pytest.raises(ConfigurationError, match=r"'missing'.*database, memory, packaged"):
        Bast(features=["database", "search"], settings=settings(tmp_path, search_backend="missing"))


def test_registered_driver_used(tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.search import drivers

    monkeypatch.setattr(drivers, "_registered", {})
    register_driver("mine", lambda language: PackagedDriver())
    Bast(features=["database", "search"], settings=settings(tmp_path, search_backend="mine"))
    assert isinstance(runtime().driver, PackagedDriver)


class BrokenEntryPoint:
    name = "broken"

    def load(self) -> Any:
        raise ImportError("No module named 'broken_search_driver'")


def test_entry_point_that_fails_to_load_names_the_backend(
    tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **_: [BrokenEntryPoint()])
    with pytest.raises(ConfigurationError, match=r"search backend 'broken'.*could not be loaded.*broken_search_driver"):
        Bast(features=["database", "search"], settings=settings(tmp_path, search_backend="broken"))


async def reader_search(org: int, q: str, first: int, after: str | None = None) -> SearchPage[Any]:
    async with context(actor=READER, org=org):
        return await app_module().Note.search(q, first=first, after=after)


@pytest.mark.parametrize(("hidden", "shown"), [(0, ["public"]), (7, ["public"]), (25, ["public"])])
async def test_the_cursor_says_nothing_of_the_matches_a_scope_hides(notes: Bast, hidden: int, shown: list[str]) -> None:
    """Shadow M1: on an external backend a page carries a cursor only when a further *visible* hit exists, so a
    reader gets no cursor whether 0, 7 or 25 private notes the reader cannot see also match. (Past
    `CANDIDATE_BUDGET` hidden candidates the page ends short: the documented limit of a scoped model on an
    external backend.)"""
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(hidden):
            await app_module().Note(title=f"layoff plan {n}", private=True).save()  # ranked above the public one
        await app_module().Note(title="public", body="layoff mention").save()
    page = await reader_search(org, "layoff", first=1)
    assert ([hit.record.title for hit in page.hits], page.next_cursor) == (shown, None)


async def test_a_word_only_hidden_records_hold_gives_an_empty_page_with_no_cursor(notes: Bast) -> None:
    """"Empty, with a cursor" would tell the reader that records hidden from them hold the word."""
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(25):
            await app_module().Note(title=f"redundancy {n}", private=True).save()
    for q in ("redundancy", "zzzunseen"):
        page = await reader_search(org, q, first=1)
        assert (page.hits, page.next_cursor) == ([], None)


async def test_an_external_cursor_is_sealed(notes: Bast) -> None:
    """The cursor's candidate offset counts hidden candidates too, so it is sealed (AES-GCM, a key derived from
    APP_KEY, bound to the search): it reads as nothing, a changed one is refused, and it still pages."""
    import base64
    import json

    from bast.errors import InvalidInput

    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(7):
            await app_module().Note(title=f"layoff plan {n}", private=True).save()
        await app_module().Note(title="public one", body="layoff mention").save()
        await app_module().Note(title="public two", body="layoff mention").save()
    first = await reader_search(org, "layoff", first=1)
    cursor = first.next_cursor
    assert cursor is not None
    _, _, sealed = cursor.partition(".")
    raw = base64.urlsafe_b64decode(sealed + "=" * (-len(sealed) % 4))
    with pytest.raises(ValueError):
        json.loads(raw)
    assert len(raw) == 12 + 4 + 16  # a nonce, the encrypted offset and the tag: no readable offset
    second = await reader_search(org, "layoff", first=1, after=cursor)
    assert [hit.record.title for hit in (*first.hits, *second.hits)] == ["public one", "public two"]
    assert second.next_cursor is None
    changed = cursor[:-2] + ("A" if cursor[-2] != "A" else "B") + cursor[-1]
    with pytest.raises(InvalidInput) as refused:
        await reader_search(org, "layoff", first=1, after=changed)
    assert refused.value.details == {"after": [{"code": "invalid_cursor", "message": "Not a search cursor"}]}
    with pytest.raises(InvalidInput) as other:
        await reader_search(org, "mention", first=1, after=cursor)
    assert other.value.details == {"after": [{"code": "cursor_mismatch", "message": "This cursor belongs to a different search"}]}


def memory_settings(tmp_path: Path, app_key: str | None) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/memory.db"
    return Settings(_env_file=None, database_url=url, app_key=app_key, search_backend="memory")  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("app_key", [None, "", "short"], ids=["unset", "empty", "too-short"])
def test_an_external_backend_without_a_usable_app_key_stops_startup(
    tmp_path: Path, fresh_process: None, app_key: str | None
) -> None:
    """An external backend seals its cursors with a key from APP_KEY: without a usable one the app does not start
    (rather than fail the first search with a next page). The message names APP_KEY, never a value. (No `auth`
    here: with it, auth's own check refuses first.)"""
    with pytest.raises(ConfigurationError, match=r"search backend.*APP_KEY") as refused:
        Bast(features=["database", "search"], settings=memory_settings(tmp_path, app_key))
    assert "short" not in str(refused.value)


def test_an_external_backend_without_cryptography_stops_startup(
    tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)  # as if not installed
    with pytest.raises(ConfigurationError, match=r"pip install cryptography"):
        Bast(features=["database", "search"], settings=memory_settings(tmp_path, SECRET))


def test_an_external_backend_with_app_key_and_cryptography_starts(tmp_path: Path, fresh_process: None) -> None:
    Bast(features=["database", "search"], settings=memory_settings(tmp_path, SECRET))
    assert runtime().driver.kind == "external"


async def test_a_cursor_without_cryptography_is_a_configuration_error_not_a_crash(
    notes: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The query-time defence: opening a cursor with the package gone is the same ConfigurationError."""
    from bast.search.results import open_cursor

    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    monkeypatch.setitem(sys.modules, "cryptography.exceptions", None)
    with pytest.raises(ConfigurationError, match=r"pip install cryptography"):
        open_cursor("0123456789abcdef.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "0123456789abcdef")


@pytest.mark.parametrize(("hidden", "shown"), [(8, ["public"]), (15, [])])
async def test_how_deep_a_page_looks_past_hidden_candidates_never_depends_on_first(
    notes: Bast, monkeypatch: pytest.MonkeyPatch, hidden: int, shown: list[str]
) -> None:
    """Shadow r2 N1: a page reads at most `CANDIDATE_BUDGET` candidates, whatever `first` is, so a caller who
    varies `first` learns at most whether more than that many hidden records outrank a visible one, not how many.
    (With the budget 12: 8 hidden notes leave the public one in reach, 15 put it out of reach, for every `first`.)"""
    from bast.search import reload

    monkeypatch.setattr(reload, "CANDIDATE_BUDGET", 12, raising=False)
    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(hidden):
            await app_module().Note(title=f"merger plan {n}", private=True).save()  # ranked above the public one
        await app_module().Note(title="public", body="merger mention").save()
    for first in (1, 2, 5, 11):  # a page larger than the budget reads first + 1
        page = await reader_search(org, "merger", first=first)
        assert ([hit.record.title for hit in page.hits], page.next_cursor) == (shown, None), first


async def test_a_page_with_nothing_hidden_costs_one_driver_call_and_one_load(
    notes: Bast, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.search.drivers.memory import MemoryDriver

    org = await make_org()
    async with context(actor=SYSTEM, org=org):
        for n in range(6):
            await app_module().Note(title=f"audit {n}").save()
    calls: list[tuple[int, int]] = []
    query = MemoryDriver.query

    async def counted(self: MemoryDriver, *args: Any) -> Any:
        calls.append((args[-2], args[-1]))
        return await query(self, *args)

    monkeypatch.setattr(MemoryDriver, "query", counted)
    page = await reader_search(org, "audit", first=3)
    assert (len(page.hits), page.next_cursor is not None, calls) == (3, True, [(4, 0)])
