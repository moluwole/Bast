"""What Bast lists and searches of a global model whose rows belong to an organization (17tnw2bwgk3): the rows of the
call's organization, as for a tenant model, on every door. Rows of no organization are left out, and a call that names no
organization is refused (tests/apps/owned_lists.py)."""

import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from bast import Settings
from bast._context import context, system
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, InvalidInput
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.search import runtime, search
from bast.search.drivers import Candidate
from bast.search.tables import create_search_tables, drop_search_tables
from bast.testing import ALL_DOORS, TestClient, Via
from bast.testing.database import full_text_installed, wait_for_full_text
from tests.testing.conftest import built_app

MODULE = "tests.apps.owned_lists"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail", "cache", "search")
SYSTEM = system("test")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
DOORS_OUTSIDE = pytest.mark.parametrize("via", [via for via in ALL_DOORS if via != "internal"])
LISTED = pytest.mark.parametrize("name", ["depots", "permits"])


@dataclass
class Town:
    """`ann` owns the organization `mine`, `bob` owns `theirs`; `nowhere` is `ann` naming no organization. `mine` has two
    rows of each model, `theirs` three, and one permit has no organization."""

    client: TestClient
    ann: TestClient
    bob: TestClient
    nowhere: TestClient
    mine: Any
    theirs: Any


def module() -> Any:
    return sys.modules[MODULE]


async def _rows(mine: int, theirs: int) -> None:
    m = module()
    async with context(actor=SYSTEM, org=None):
        for org, whose, count in ((mine, "mine", 2), (theirs, "theirs", 3)):
            for n in range(1, count + 1):
                await m.Depot(title=f"depot {whose} {n}", size=n, home_id=org).save()
                for model in (m.Permit, m.Rack, m.Shelf):
                    await model(title=f"{whose} {n}", organization_id=org).save()
        await m.Permit(title="nobody's", organization_id=None).save()
        await m.Country(title="Peru").save()
    for org, whose in ((mine, "mine"), (theirs, "theirs")):
        async with context(actor=SYSTEM, org=org):
            await m.Memo(title=f"depot memo {whose}").save()


@asynccontextmanager
async def opened(tmp_path: Path, settings: Settings, backend: str) -> AsyncGenerator[Town]:
    configured = settings.model_copy(
        update={"realtime_broker": "memory", "rate_limit_store": "memory", "cache_store": "memory", "search_backend": backend}
    )
    async with built_app(MODULE, FEATURES, tmp_path, configured) as built:
        engine = built.database.engine
        if backend == "database":
            async with engine.connect() as conn:
                mssql = dialect_name(conn) == "mssql"
            if mssql and not await full_text_installed(engine):
                pytest.skip("SQL Server's Full-Text Search component is not installed here")
            async with engine.connect() as conn:
                await create_search_tables(conn, "english")
                await conn.commit()
        try:
            async with TestClient(built) as client:
                mine, theirs = await client.orgs.create("Acme"), await client.orgs.create("Beta")
                ann = client.as_user(await client.users.create(org=mine, role="owner"), org=mine)
                bob = client.as_user(await client.users.create(org=theirs, role="owner"), org=theirs)
                token = {key: value for key, value in (await ann._headers()).items() if key.lower() == "authorization"}  # pyright: ignore[reportPrivateUsage]
                await _rows(mine.id, theirs.id)
                if backend == "database":
                    async with engine.connect() as conn:
                        await wait_for_full_text(conn)  # SQL Server indexes in the background
                yield Town(client, ann, bob, client.with_headers(token), mine, theirs)
        finally:
            if backend == "database":
                async with engine.connect() as conn:
                    await drop_search_tables(conn)
                    await conn.commit()


@pytest.fixture
async def town(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Town]:
    async with opened(tmp_path, settings, "database") as built:
        yield built


@pytest.fixture
async def external(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Town]:
    """The same app on a search backend outside the database."""
    async with opened(tmp_path, settings, "memory") as built:
        yield built


async def titles(caller: TestClient, action: str, sent: dict[str, Any] | None = None, via: Via = "rest") -> list[str]:
    page = (await caller.call(action, sent or {}, via=via)).ok()
    return [item["title"] for item in page["items"]]


def ours(name: str, whose: str = "mine", count: int = 2) -> list[str]:
    return [f"{'depot ' if name == 'depots' else ''}{whose} {n}" for n in range(1, count + 1)]


# --- the generated list ------------------------------------------------------------------------------


@EVERY_DOOR
@LISTED
async def test_a_list_holds_the_rows_of_the_calls_organization(town: Town, via: Via, name: str) -> None:
    assert await titles(town.ann, f"list_{name}", via=via) == ours(name)
    assert await titles(town.bob, f"list_{name}", via=via) == ours(name, "theirs", 3)


@EVERY_DOOR
async def test_the_total_counts_the_same_rows(town: Town, via: Via) -> None:
    page = (await town.ann.call("list_permits", {"page": 1, "page_size": 1}, via=via)).ok()
    assert (page.get("total_count", page.get("totalCount")), len(page["items"])) == (2, 1)
    past = (await town.ann.call("list_permits", {"page": 3, "page_size": 1}, via=via)).ok()
    assert past["items"] == []


@EVERY_DOOR
async def test_the_next_page_stays_in_the_organization(town: Town, via: Via) -> None:
    first = (await town.ann.call("list_depots", {"first": 1}, via=via)).ok()
    cursor = first.get("next_cursor", first.get("nextCursor"))
    last = (await town.ann.call("list_depots", {"first": 5, "after": cursor}, via=via)).ok()
    assert [item["title"] for item in first["items"] + last["items"]] == ours("depots")
    assert last.get("next_cursor", last.get("nextCursor")) is None


@EVERY_DOOR
async def test_a_filter_does_not_reach_another_organization(town: Town, via: Via) -> None:
    assert await titles(town.ann, "list_depots", {"home_id": town.theirs.id}, via) == []
    assert await titles(town.ann, "list_depots", {"title": "depot theirs 1"}, via) == []
    assert await titles(town.ann, "list_permits", {"organization_id": town.theirs.id}, via) == []
    assert await titles(town.ann, "list_depots", {"home_id": town.mine.id}, via) == ours("depots")
    assert await titles(town.ann, "list_depots", {"size": 2}, via) == ["depot mine 2"]


@DOORS_OUTSIDE
@LISTED
async def test_a_call_with_no_organization_is_refused_as_a_tenant_models_is(town: Town, via: Via, name: str) -> None:
    for caller, code in ((town.nowhere, "organization_required"), (town.client.anonymous(), "unauthenticated")):
        refused, tenant = await caller.call(f"list_{name}", {}, via=via), await caller.call("list_memos", {}, via=via)
        assert refused.error == code
        assert (refused.status, refused.error, refused.message) == (tenant.status, tenant.error, tenant.message)


@DOORS_OUTSIDE
async def test_the_refusal_comes_before_the_policy(town: Town, via: Via) -> None:
    module().ASKED.clear()
    assert (await town.nowhere.call("list_depots", {}, via=via)).error == "organization_required"
    assert module().ASKED == []
    await titles(town.ann, "list_depots", via=via)
    assert module().ASKED == ["depots.list"]


@DOORS_OUTSIDE
@pytest.mark.parametrize("name", ["depots", "trucks"])
async def test_a_filter_by_a_known_or_an_unknown_id_is_refused_alike(town: Town, via: Via, name: str) -> None:
    async with context(actor=SYSTEM, org=None):
        permit = await module().Permit.where(title="theirs 1").first()
    answers = [
        await town.client.anonymous().call(f"list_{name}", {"permit_id": str(uid)}, via=via) for uid in (permit.uid, uuid4())
    ]
    assert [answer.error for answer in answers] == ["unauthenticated"] * 2


async def test_a_script_with_no_organization_lists_nothing(town: Town) -> None:
    from bast import run_action
    from bast.actions import registry

    for action in ("list_depots", "list_permits"):
        page = await run_action(registry[action], {}, actor=SYSTEM, organization_id=None, via="internal")
        assert page.items == []


async def test_a_cached_list_is_the_organizations_own(town: Town) -> None:
    for _ in range(2):  # the second from the cache
        assert await titles(town.ann, "list_racks") == ours("racks")
        assert await titles(town.bob, "list_racks") == ours("racks", "theirs", 3)
    assert (await town.nowhere.call("list_racks", {})).error == "organization_required"


# --- what stays --------------------------------------------------------------------------------------


@EVERY_DOOR
async def test_a_model_that_belongs_to_none_is_listed_to_everyone(town: Town, via: Via) -> None:
    assert await titles(town.ann, "list_countries", via=via) == ["Peru"]
    if via != "internal":
        assert await titles(town.nowhere, "list_countries", via=via) == ["Peru"]


@EVERY_DOOR
async def test_an_action_of_the_apps_own_lists_every_organization(town: Town, via: Via) -> None:
    everything = ours("shelves") + ours("shelves", "theirs", 3)
    assert await titles(town.ann, "list_shelves", via=via) == everything


async def test_queries_in_the_apps_code_are_not_filtered(town: Town) -> None:
    async with context(actor=SYSTEM, org=town.mine.id):
        assert await module().Depot.query().count() == 5
        assert await module().Permit.query().count() == 6


async def test_without_organizations_the_column_is_only_a_number(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    name = "tests.apps.owned_without_organizations"
    async with built_app(name, ("database", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as client:
        async with context(actor=SYSTEM, org=None):
            for of in (None, 7):
                await sys.modules[name].Parcel(title="p", organization_id=of).save()
        assert await titles(client, "list_parcels") == ["p", "p"]


# --- search ------------------------------------------------------------------------------------------


async def found(caller: TestClient, action: str = "find_depots", **sent: Any) -> dict[str, Any]:
    return (await caller.call(action, sent)).ok()


async def test_a_search_finds_the_organizations_rows(town: Town) -> None:
    assert (await found(town.ann))["titles"] == ours("depots")
    assert (await found(town.bob))["titles"] == ours("depots", "theirs", 3)
    assert (await found(town.ann, home=town.theirs.id))["titles"] == []


async def test_facets_count_the_organizations_rows(town: Town) -> None:
    assert (await found(town.ann, facets=True))["facets"] == {"size": {"1": 1, "2": 1}, "home": {str(town.mine.id): 2}}


async def test_the_next_page_of_a_search_stays_in_the_organization(town: Town) -> None:
    first = await found(town.ann, first=1)
    last = await found(town.ann, first=5, after=first["next"])
    assert (sorted(first["titles"] + last["titles"]), last["next"]) == (ours("depots"), None)


async def test_a_search_of_several_models_finds_the_organizations_rows(town: Town) -> None:
    assert (await found(town.ann, "find_all"))["titles"] == ["depot memo mine", *ours("depots")]


@DOORS_OUTSIDE
@pytest.mark.parametrize("action", ["find_depots", "find_all"])
async def test_a_search_with_no_organization_is_refused(town: Town, via: Via, action: str) -> None:
    assert (await town.nowhere.call(action, {}, via=via)).error == "organization_required"


@pytest.mark.parametrize("backend", ["database", "memory"])
async def test_a_script_with_no_organization_finds_nothing(
    tmp_path: Path, settings: Settings, fresh_process: None, backend: str
) -> None:
    async with opened(tmp_path, settings, backend):
        async with context(actor=SYSTEM, org=None):
            page = await module().Depot.search("depot")
        assert (page.hits, page.next_cursor) == ([], None)


async def test_a_signed_out_search_asks_to_sign_in(town: Town) -> None:
    assert (await town.client.anonymous().call("find_depots", {})).error == "unauthenticated"


@EVERY_DOOR
async def test_a_public_search_finds_nothing_unless_it_reaches_across(town: Town, via: Via) -> None:
    """A public action runs in no organization, whoever calls it."""
    assert (await town.ann.call("public_find", {}, via=via)).ok() == {"titles": []}
    found_across = (await town.ann.call("public_find", {"across": True}, via=via)).ok()
    assert found_across == {"titles": ours("depots") + ours("depots", "theirs", 3)}


@pytest.mark.parametrize("value", ["false", 1, None])
async def test_the_reach_of_a_search_is_true_or_false(town: Town, value: Any) -> None:
    """A value that is not a bool is refused, not read as true."""
    async with context(actor=SYSTEM, org=town.mine.id):
        with pytest.raises(InvalidInput, match="across_organizations must be True or False"):
            await module().Depot.search("depot", across_organizations=value)
        with pytest.raises(InvalidInput, match="across_organizations must be True or False"):
            await search("depot", in_=[module().Memo], across_organizations=value)


async def test_a_search_across_organizations_says_so(town: Town) -> None:
    everything = ours("depots") + ours("depots", "theirs", 3)
    page = await found(town.ann, across=True, facets=True)
    assert page["titles"] == everything
    assert page["facets"]["home"] == {str(town.theirs.id): 3, str(town.mine.id): 2}
    assert (await found(town.nowhere, across=True))["titles"] == everything


async def test_a_search_across_organizations_keeps_a_tenant_model_in_its_own(town: Town) -> None:
    everything = ["depot memo mine", *ours("depots"), *ours("depots", "theirs", 3)]
    assert (await found(town.ann, "find_all", across=True))["titles"] == everything


async def test_a_cursor_of_one_reach_is_refused_by_the_other(town: Town) -> None:
    wide = await found(town.ann, first=1, across=True)
    refused = await town.ann.call("find_depots", {"first": 1, "after": wide["next"]})
    assert refused.status == 422


async def test_an_external_backend_finds_the_organizations_rows(external: Town) -> None:
    assert (await found(external.ann))["titles"] == ours("depots")
    assert (await found(external.ann, home=external.theirs.id))["titles"] == []
    assert (await found(external.ann, "find_all"))["titles"] == ["depot memo mine", *ours("depots")]
    assert (await external.nowhere.call("find_depots", {})).error == "organization_required"
    assert (await found(external.ann, across=True))["titles"] == ours("depots") + ours("depots", "theirs", 3)


async def test_an_external_backend_counts_no_facets_of_one_organization(external: Town) -> None:
    async with context(actor=SYSTEM, org=external.mine.id):
        with pytest.raises(ConfigurationError, match="Depot rows belong to an organization"):
            await module().Depot.search("depot", facets=True)
        page = await module().Depot.search("depot", facets=["size"], across_organizations=True)
    assert page.facets == {"size": {"1": 2, "2": 2, "3": 1}}


async def test_an_external_backend_reads_only_the_organizations_entries(
    external: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No candidate of another organization is read, so none can shorten a page."""
    driver, read = runtime().driver, list[int]()
    query = getattr(driver, "query")

    async def spied(*args: Any) -> list[Candidate]:
        candidates: list[Candidate] = await query(*args)
        read.extend(candidate.record_id for candidate in candidates)
        return candidates

    monkeypatch.setattr(driver, "query", spied)
    monkeypatch.setattr("bast.search.reload.CANDIDATE_BUDGET", 2)
    async with context(actor=SYSTEM, org=external.theirs.id):
        page = await module().Depot.search("depot", first=1)
        theirs = {depot.id for depot in await module().Depot.where(home_id=external.theirs.id).get()}
    assert [hit.record.title for hit in page.hits] == ["depot theirs 1"]
    assert page.next_cursor is not None
    assert read and set(read) <= theirs


async def test_an_external_backend_is_not_asked_without_an_organization(
    external: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unexpected(*args: Any) -> list[Candidate]:
        raise AssertionError("the backend was asked")

    monkeypatch.setattr(runtime().driver, "query", unexpected)
    async with context(actor=SYSTEM, org=None):
        assert (await module().Depot.search("depot")).hits == []
        with pytest.raises(AssertionError, match="was asked"):
            await module().Depot.search("depot", across_organizations=True)


async def test_an_external_backend_asked_for_another_organization_finds_nothing(
    external: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unexpected(*args: Any) -> list[Candidate]:
        raise AssertionError("the backend was asked")

    monkeypatch.setattr(runtime().driver, "query", unexpected)
    async with context(actor=SYSTEM, org=external.mine.id):
        page = await module().Depot.search("depot", home=external.theirs.id)
    assert (page.hits, page.next_cursor) == ([], None)


async def test_an_external_backend_follows_a_row_to_its_new_organization(external: Town) -> None:
    async with context(actor=SYSTEM, org=None):
        crane = module().Crane(title="crane", organization_id=external.mine.id)
        await crane.save()
    for owner, other in ((external.mine, external.theirs), (external.theirs, external.mine)):
        async with context(actor=SYSTEM, org=other.id):
            assert (await module().Crane.search("crane")).hits == []
        async with context(actor=SYSTEM, org=owner.id):
            assert len((await module().Crane.search("crane")).hits) == 1
        async with context(actor=SYSTEM, org=None):
            moved = await module().Crane.find(crane.id)
            moved.organization_id = other.id
            await moved.save()
