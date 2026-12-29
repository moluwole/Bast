"""The links of a global model whose rows belong to an organization (17tnw2bwgmt): a saved link stays inside the
organization of the row that holds it, whichever door or code writes it (tests/apps/owned_links.py)."""

import re
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import update

from bast import Settings
from bast._context import ANONYMOUS, context, current_context, system
from bast.database.dialect import dialect_name
from bast.errors import InvalidInput, PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.organizations.models import Organization
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

MODULE = "tests.apps.owned_links"
ONLY = "tests.apps.owned_links_only"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail")
SYSTEM = system("test")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
DOORS_OUTSIDE = pytest.mark.parametrize("via", [via for via in ALL_DOORS if via != "internal"])
OWNED = pytest.mark.parametrize("name", ["dock", "pier"])
EVERY_ROW = pytest.mark.parametrize("row", ["crane", "sign"])


@dataclass
class Port:
    """`ann` owns the organization `mine` and is no member of `theirs`; `nowhere` is `ann` naming no organization."""

    client: TestClient
    ann: TestClient
    nowhere: TestClient
    mine: int
    theirs: int


def model(name: str) -> Any:
    return getattr(sys.modules[MODULE], name.title())


async def stored(name: str, organization_id: int | None, **values: Any) -> Any:
    """A row of `organization_id`, saved by the app's own code."""
    if name == "memo":
        async with context(actor=SYSTEM, org=organization_id):
            row = model(name)(title="memo", **values)
            await row.save()
        return row
    row = model(name)(title=name, **{"home_id" if name == "dock" else "organization_id": organization_id}, **values)
    async with context(actor=SYSTEM, org=None):
        await row.save()
    return row


async def crane(organization_id: int | None, **values: Any) -> Any:
    return await stored("crane", organization_id, **values)


async def linked(name: str, column: str, title: str = "new") -> list[Any]:
    async with context(actor=SYSTEM, org=None):
        return [getattr(row, column) for row in await model(name).where(title=title).order_by("id").get()]


async def forced(row: Any, **values: Any) -> None:
    """Write past Bast, as a link saved by an earlier release is."""
    async with context(actor=SYSTEM, org=None) as ctx:
        table = cast(Any, type(row)).__table__
        await ctx.session.execute(update(table).where(table.c.id == row.id).values(**values))


def named(name: str, row: Any) -> Any:
    """The id a client names `row` by."""
    return str(row.uid) if name == "pier" else row.id


def unknown(name: str) -> Any:
    return str(uuid4()) if name == "pier" else 987654


def said(refused: Any) -> tuple[Any, ...]:
    """A refusal as the client reads it, without the id it sent itself."""
    return refused.status, refused.error, re.sub(r" \d+$", " <id>", refused.message), refused.details


@asynccontextmanager
async def running(module: str, tmp_path: Path, settings: Settings) -> AsyncGenerator[Port]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(module, FEATURES, tmp_path, configured) as built, TestClient(built) as client:
        mine, theirs = await client.orgs.create("Acme"), await client.orgs.create("Beta")
        ann = client.as_user(await client.users.create(org=mine, role="owner"), org=mine)
        token = {key: value for key, value in (await ann._headers()).items() if key.lower() == "authorization"}  # pyright: ignore[reportPrivateUsage]
        yield Port(client, ann, client.with_headers(token), mine.id, theirs.id)


@pytest.fixture
async def port(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Port]:
    async with running(MODULE, tmp_path, settings) as built:
        yield built


# --- the generated create and update --------------------------------------------------------------------


@EVERY_DOOR
@OWNED
@EVERY_ROW
async def test_a_created_row_links_to_its_own_organization(port: Port, via: Via, name: str, row: str) -> None:
    target = await stored(name, port.mine)
    (await port.ann.call(f"create_{row}", {"title": "new", f"{name}_id": named(name, target)}, via=via)).ok()
    assert await linked(row, f"{name}_id") == [target.id]


@EVERY_DOOR
@OWNED
@EVERY_ROW
async def test_create_answers_another_organizations_row_as_an_unknown_one(port: Port, via: Via, name: str, row: str) -> None:
    foreign = named(name, await stored(name, port.theirs))
    answers = [
        said(await port.ann.call(f"create_{row}", {"title": "new", f"{name}_id": given}, via=via)) for given in (foreign, unknown(name))
    ]
    assert answers[0] == answers[1]
    assert answers[0][3] == {f"{name}_id": [{"code": "not_found", "message": f"No {name.title()} with this id"}]}
    assert await linked(row, f"{name}_id") == []


@EVERY_DOOR
@OWNED
@EVERY_ROW
async def test_update_answers_another_organizations_row_as_an_unknown_one(port: Port, via: Via, name: str, row: str) -> None:
    before, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        owner = {"organization_id": port.mine} if row == "crane" else {}
        kept = model(row)(title="new", **owner, **{f"{name}_id": before.id})
        await kept.save()
    answers = [
        said(await port.ann.call(f"update_{row}", {f"{row}_id": kept.id, f"{name}_id": given}, via=via))
        for given in (named(name, foreign), unknown(name))
    ]
    assert answers[0] == answers[1]
    assert answers[0][1] == "validation_error"
    assert await linked(row, f"{name}_id") == [before.id]


@EVERY_DOOR
async def test_a_row_of_no_organization_cannot_be_linked_to(port: Port, via: Via) -> None:
    nobodys = await stored("pier", None)
    refused = await port.ann.call("create_crane", {"title": "new", "pier_id": str(nobodys.uid)}, via=via)
    assert refused.error == "validation_error"


@DOORS_OUTSIDE
@OWNED
@pytest.mark.parametrize("who", ["nowhere", "client"])
async def test_a_call_with_no_organization_is_refused_whatever_it_names(port: Port, via: Via, name: str, who: str) -> None:
    """A `Sign` belongs to no organization, so only its link needs one."""
    known = named(name, await stored(name, port.mine))
    answers = [
        said(await getattr(port, who).call("create_sign", {"title": "new", f"{name}_id": given}, via=via)) for given in (known, unknown(name))
    ]
    assert answers[0] == answers[1]
    assert answers[0][1] == ("organization_required" if who == "nowhere" else "unauthenticated")
    (await getattr(port, who).call("create_sign", {"title": "new"}, via=via)).ok()


# --- the app's own code --------------------------------------------------------------------------------


@OWNED
async def test_a_script_with_no_organization_links_rows_of_one(port: Port, name: str) -> None:
    ours, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    await crane(port.theirs, **{f"{name}_id": foreign.id})
    with pytest.raises(InvalidInput, match=f"{name}_id: no {name.title()} with"):
        await crane(port.theirs, **{f"{name}_id": ours.id})


@OWNED
async def test_the_rows_own_organization_decides_not_the_contexts(port: Port, name: str) -> None:
    ours, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.theirs, **{f"{name}_id": foreign.id}).save()
        with pytest.raises(InvalidInput):
            await model("crane")(title="new", organization_id=port.theirs, **{f"{name}_id": ours.id}).save()


async def test_a_tenant_row_must_be_of_both(port: Port) -> None:
    ours, foreign = await stored("memo", port.mine), await stored("memo", port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo_id=ours.id).save()
        for owner, memo in ((port.mine, foreign), (port.theirs, ours), (port.theirs, foreign)):
            with pytest.raises(InvalidInput):
                await model("crane")(title="new", organization_id=owner, memo_id=memo.id).save()
    with pytest.raises(PolicyDenied):
        await crane(port.mine, memo_id=ours.id)


async def test_a_new_tenant_row_is_of_the_contexts_organization(port: Port) -> None:
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo=model("memo")(title="held")).save()
        with pytest.raises(InvalidInput):
            await model("crane")(title="new", organization_id=port.theirs, memo=model("memo")(title="held")).save()


@pytest.mark.parametrize("row", ["crane", "sign"])
async def test_a_row_of_no_organization_follows_the_contexts(port: Port, row: str) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        await model(row)(title="new", dock_id=ours.id).save()
        with pytest.raises(InvalidInput):
            await model(row)(title="new", dock_id=foreign.id).save()
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied, match="requires an organization context"):
            await model(row)(title="new", dock_id=ours.id).save()


async def test_a_link_to_a_row_of_no_organizations_model_is_free(port: Port) -> None:
    async with context(actor=SYSTEM, org=None):
        country = model("country")(title="Peru")
        await country.save()
    await crane(port.mine, country_id=country.id)
    await crane(None, country_id=country.id)


async def test_an_unknown_id_of_no_organizations_model_is_the_databases_to_refuse(port: Port) -> None:
    """Bast does not look for it: a database with foreign keys refuses it (SQLite has none on in the tests)."""
    async with context(actor=SYSTEM, org=None) as ctx:
        if dialect_name(ctx.session) == "sqlite":
            pytest.skip("SQLite does not check foreign keys here")
    with pytest.raises(InvalidInput, match="This Crane conflicts with existing data or is missing a required value"):
        await crane(port.mine, country_id=987654)


async def test_a_row_links_to_another_of_its_own_model(port: Port) -> None:
    ours, foreign = await crane(port.mine), await crane(port.theirs)
    await crane(port.mine, twin_id=ours.id)
    with pytest.raises(InvalidInput):
        await crane(port.mine, twin_id=foreign.id)


async def test_a_deleted_row_cannot_be_linked_to(port: Port) -> None:
    dock = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=None):
        await (await model("dock").find_or_fail(dock.id)).soft_delete()
    with pytest.raises(InvalidInput):
        await crane(port.mine, dock_id=dock.id)


@OWNED
async def test_a_held_record_is_checked(port: Port, name: str) -> None:
    ours, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    await crane(port.mine, **{name: ours})
    with pytest.raises(InvalidInput):
        await crane(port.mine, **{name: foreign})


async def test_a_held_record_not_yet_saved_is_checked(port: Port) -> None:
    await crane(port.mine, dock=model("dock")(title="new", home_id=port.mine))
    with pytest.raises(InvalidInput):
        await crane(port.mine, dock=model("dock")(title="new", home_id=port.theirs))
    with pytest.raises(InvalidInput):
        await crane(port.mine, pier=model("pier")(title="new"))


async def test_rows_of_an_organization_saved_with_them(port: Port) -> None:
    """The organization, the row and the row it links to, all new: one held organization is the same organization."""
    new, other = Organization(name="New", slug="new"), Organization(name="Other", slug="other")
    async with context(actor=SYSTEM, org=None):
        first, second = model("dock")(title="new", home=new), model("dock")(title="new", home=new)
        await first.save()
        await second.save()
        assert first.home_id == second.home_id == new.id
        await other.save()
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput):
            await model("crane")(title="new", organization_id=new.id, dock=model("dock")(title="new", home=other)).save()
        await model("crane")(title="new", organization_id=new.id, dock=model("dock")(title="new", home=new)).save()


# --- a row that changes ---------------------------------------------------------------------------------


@OWNED
async def test_a_row_moved_to_another_organization_leaves_its_links(port: Port, name: str) -> None:
    ours, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    kept = await crane(port.mine, **{f"{name}_id": ours.id})
    async with context(actor=SYSTEM, org=None):
        row = await model("crane").find_or_fail(kept.id)
        row.organization_id = port.theirs
        with pytest.raises(InvalidInput, match=f"{name}_id"):
            await row.save()
    async with context(actor=SYSTEM, org=None):
        row = await model("crane").find_or_fail(kept.id)
        row.organization_id = port.theirs
        setattr(row, f"{name}_id", foreign.id)
        await row.save()
    async with context(actor=SYSTEM, org=None):
        assert (await model("crane").find_or_fail(kept.id)).organization_id == port.theirs


async def test_a_row_saved_and_moved_in_one_context_leaves_its_links(port: Port) -> None:
    dock = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=None):
        row = model("crane")(title="new", organization_id=port.mine, dock_id=dock.id)
        await row.save()
        current_context().session.sync_session.expire(row)
        row.organization_id = port.theirs
        with pytest.raises(InvalidInput):
            await row.save()


async def test_a_row_given_an_organization_keeps_only_links_of_it(port: Port) -> None:
    dock = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=port.mine):
        row = model("crane")(title="new", dock_id=dock.id)
        await row.save()
        row.organization_id = port.theirs
        with pytest.raises(InvalidInput):
            await row.save()
    async with context(actor=SYSTEM, org=port.mine):
        row = model("crane")(title="new", dock_id=dock.id)
        await row.save()
        row.organization_id = port.mine
        await row.save()


async def test_a_link_saved_earlier_stays_until_it_changes(port: Port) -> None:
    """Bast checks what is written: an older link is still read, and does not stop another change."""
    foreign, ours = await stored("dock", port.theirs), await stored("dock", port.mine)
    kept = await crane(port.mine)
    await forced(kept, dock_id=foreign.id)
    async with context(actor=SYSTEM, org=port.mine):
        row = await model("crane").find_or_fail(kept.id)
        row.title = "renamed"
        await row.save()
        assert (await row.related("dock")).id == foreign.id
        row.dock_id = ours.id
        await row.save()
        row.dock_id = foreign.id
        with pytest.raises(InvalidInput):
            await row.save()


async def test_a_link_loaded_with_the_row_is_checked_when_it_changes(port: Port) -> None:
    ours, foreign = await stored("memo", port.mine), await stored("memo", port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo_id=ours.id).save()
    async with context(actor=SYSTEM, org=port.mine):
        row = await model("crane").where(title="new").with_related("memo").first()
        assert row.memo.id == ours.id
        row.memo_id = foreign.id
        with pytest.raises(InvalidInput):
            await row.save()


# --- Query.update() -------------------------------------------------------------------------------------


@OWNED
async def test_update_of_many_rows_links_to_their_organization(port: Port, name: str) -> None:
    ours, foreign = await stored(name, port.mine), await stored(name, port.theirs)
    await crane(port.mine)
    await crane(port.theirs)
    column = f"{name}_id"
    async with context(actor=SYSTEM, org=None):
        Crane = model("crane")
        assert await Crane.where(organization_id=port.mine).update(**{column: ours.id}) == 1
        assert await Crane.where(organization_id=port.theirs).update(**{column: foreign.id}) == 1
    for ctx_org in (None, port.mine, port.theirs):
        async with context(actor=SYSTEM, org=ctx_org):
            with pytest.raises(InvalidInput, match=column):
                await Crane.where(organization_id=port.mine).update(**{column: foreign.id})
            with pytest.raises(InvalidInput, match=column):
                await Crane.where(organization_id=port.mine).update(**{column: 987654})
            with pytest.raises(InvalidInput, match=column):
                await Crane.where(organization_id__in=[port.mine, port.theirs]).update(**{column: ours.id})
            assert await Crane.where(organization_id__in=[port.mine, port.theirs]).update(**{column: None}) == 2


async def test_update_of_many_rows_links_to_a_tenant_row_of_both(port: Port) -> None:
    ours, foreign = await stored("memo", port.mine), await stored("memo", port.theirs)
    await crane(port.mine)
    await crane(port.theirs)
    Crane = model("crane")
    async with context(actor=SYSTEM, org=port.mine):
        assert await Crane.where(organization_id=port.mine).update(memo_id=ours.id) == 1
        for owner, memo in ((port.mine, foreign), (port.theirs, ours), (port.theirs, foreign)):
            with pytest.raises(InvalidInput):
                await Crane.where(organization_id=owner).update(memo_id=memo.id)
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied):
            await Crane.where(organization_id=port.mine).update(memo_id=ours.id)


async def test_update_of_rows_of_no_organization_follows_the_contexts(port: Port) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    Sign = model("sign")
    async with context(actor=SYSTEM, org=port.mine):
        await Sign(title="new").save()
        assert await Sign.where(title="new").update(dock_id=ours.id) == 1
        with pytest.raises(InvalidInput):
            await Sign.where(title="new").update(dock_id=foreign.id)
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(PolicyDenied):
            await Sign.where(title="new").update(dock_id=ours.id)


# --- which apps -----------------------------------------------------------------------------------------


async def test_an_app_with_no_tenant_model_is_checked_too(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with running(ONLY, tmp_path, settings) as port:
        module = sys.modules[ONLY]
        async with context(actor=SYSTEM, org=None):
            hall = module.Hall(title="hall", organization_id=port.theirs)
            await hall.save()
            with pytest.raises(InvalidInput):
                await module.Door(title="door", organization_id=port.mine, hall_id=hall.id).save()


async def test_without_organizations_the_column_is_a_number(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with built_app(ONLY, ("database",), tmp_path, settings):
        module = sys.modules[ONLY]
        async with context(actor=ANONYMOUS, org=None):
            hall = module.Hall(title="hall", organization_id=1)
            await hall.save()
            door = module.Door(title="door", organization_id=2, hall_id=hall.id)
            await door.save()
            assert await module.Door.where(organization_id=2).update(hall_id=hall.id) == 1
