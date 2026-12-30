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
from sqlalchemy import insert, update

from bast import Q, Settings
from bast._context import ANONYMOUS, context, current_context, system
from bast.database.dialect import dialect_name
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.models import persistence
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
async def test_a_row_owned_through_a_relation_links_inside_it_on_every_door(port: Port, via: Via) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    (await port.ann.call("create_boat", {"title": "new", "dock_id": ours.id}, via=via)).ok()
    async with context(actor=SYSTEM, org=None):
        kept = await model("boat").where(title="new").first()
    assert (kept.owner_id, kept.dock_id) == (port.mine, ours.id)
    for call, row in (("create_boat", {"title": "new"}), ("update_boat", {"boat_id": kept.id})):
        answers = [said(await port.ann.call(call, {**row, "dock_id": given}, via=via)) for given in (foreign.id, unknown("dock"))]
        assert answers[0] == answers[1]
        assert answers[0][1] == "validation_error"
    assert await linked("boat", "dock_id") == [ours.id]


@EVERY_DOOR
async def test_update_links_a_row_to_no_foreign_row_of_its_own_model(port: Port, via: Via) -> None:
    kept, foreign = await crane(port.mine), await crane(port.theirs)
    answers = [
        said(await port.ann.call("update_crane", {"crane_id": kept.id, "twin_id": given}, via=via)) for given in (foreign.id, 987654)
    ]
    assert answers[0] == answers[1]
    assert answers[0][1] == "validation_error"
    (await port.ann.call("update_crane", {"crane_id": kept.id, "twin_id": kept.id}, via=via)).ok()
    assert await linked("crane", "twin_id", "crane") == [kept.id, None]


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


@OWNED
async def test_code_with_no_organization_is_told_so_whatever_it_names(port: Port, name: str) -> None:
    known = named(name, await stored(name, port.mine))
    for given in (known, unknown(name)):
        refused = await port.nowhere.call("create_sign", {"title": "new", f"{name}_id": given}, via="internal")
        assert refused.message == f"Sign.{name}_id: a reference to a {name.title()} requires an organization context"


@OWNED
async def test_code_with_no_organization_cannot_create_a_row_of_one_whatever_it_names(port: Port, name: str) -> None:
    refused = await port.nowhere.call("create_crane", {"title": "new", f"{name}_id": unknown(name)}, via="internal")
    assert refused.message == "A Crane belongs to an organization, and this context has none"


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
    async with context(actor=SYSTEM, org=port.mine):
        row = await model("crane").find_or_fail(ours.id)
        row.twin_id = foreign.id
        with pytest.raises(InvalidInput, match=f"no Crane with id {foreign.id}"):
            await row.save()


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
    with pytest.raises(InvalidInput, match="pier_id: no Pier with this id"):
        await crane(port.mine, pier=model("pier")(title="new"))
    async with context(actor=SYSTEM, org=None):  # a record that is not stored has no id to name
        with pytest.raises(InvalidInput, match="dock_id: no Dock with this id"):
            await model("crane")(title="new", organization_id=port.mine, dock=model("dock")(title="new", home_id=port.theirs)).save()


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


async def test_a_row_is_moved_with_a_new_record(port: Port) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    kept = await crane(port.mine, dock_id=ours.id)
    async with context(actor=SYSTEM, org=None):
        row, dock = await model("crane").find_or_fail(kept.id), await model("dock").find_or_fail(foreign.id)
        row.organization_id = port.theirs
        row.dock = dock
        await row.save()
        assert row.dock_id == foreign.id


async def test_a_row_linked_to_itself_can_move(port: Port) -> None:
    kept = await crane(port.mine)
    async with context(actor=SYSTEM, org=None):
        row = await model("crane").find_or_fail(kept.id)
        row.twin_id = row.id
        await row.save()
        row.organization_id = port.theirs
        await row.save()


async def test_a_moved_row_whose_new_record_is_not_written_is_refused(port: Port) -> None:
    """SQLAlchemy writes no record that left the session, so the old link would stay."""
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    kept = await crane(port.mine, dock_id=ours.id)
    async with context(actor=SYSTEM, org=None) as ctx:
        row, dock = await model("crane").find_or_fail(kept.id), await model("dock").find_or_fail(foreign.id)
        row.organization_id = port.theirs
        row.dock = dock
        ctx.session.expunge(dock)
        with pytest.raises(InvalidInput, match=f"no Dock with id {ours.id}"):
            await ctx.session.flush()
        ctx.session.expunge(row)  # else the context saves it again as it ends


# --- a row owned through a relation -----------------------------------------------------------------------


def boat(**values: Any) -> Any:
    return model("boat")(title="new", **values)


@pytest.mark.parametrize("given", ["owner", "owner_id", "both"])
async def test_a_row_owned_through_a_relation_links_to_its_organization(port: Port, given: str) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        theirs = await Organization.find_or_fail(port.theirs)
        owner: dict[str, Any] = {"owner": theirs, "owner_id": theirs.id}
        sent = owner if given == "both" else {given: owner[given]}
        row = boat(**sent, dock_id=foreign.id)
        await row.save()
        assert row.owner_id == port.theirs
        with pytest.raises(InvalidInput):
            await boat(**sent, dock_id=ours.id).save()


@pytest.mark.parametrize("how", ["owner", "owner_id"])
async def test_a_row_owned_through_a_relation_moves_without_its_links(port: Port, how: str) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        kept = boat(owner_id=port.mine, dock_id=ours.id)
        await kept.save()
    for link in (None, foreign.id):
        async with context(actor=SYSTEM, org=None):
            theirs = await Organization.find_or_fail(port.theirs)
            row = await model("boat").where(id=kept.id).with_related("owner").first()
            assert row.owner.id == port.mine
            if link is not None:
                row.dock_id = link
            setattr(row, how, theirs if how == "owner" else theirs.id)
            if link is None:
                with pytest.raises(InvalidInput, match="dock_id"):
                    await row.save()
            else:
                await row.save()
                assert (row.owner_id, row.dock_id) == (port.theirs, foreign.id)


async def test_a_row_of_a_new_organization_links_to_no_stored_row(port: Port) -> None:
    ours = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=port.mine):
        with pytest.raises(InvalidInput, match="dock_id: no Dock with"):
            await boat(owner=Organization(name="New", slug="new"), dock_id=ours.id).save()


async def test_an_owner_given_twice_that_disagrees_is_refused(port: Port) -> None:
    """SQLAlchemy writes the relation over the id."""
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        theirs = await Organization.find_or_fail(port.theirs)
        for dock in (ours, foreign):
            with pytest.raises(InvalidInput, match="owner_id and owner disagree"):
                await boat(owner=theirs, owner_id=port.mine, dock_id=dock.id).save()


@pytest.mark.parametrize("twin", [False, True])
@pytest.mark.parametrize("how", ["none", "del"])
async def test_links_follow_the_owner_id_set_after_the_owner_is_cleared(port: Port, how: str, twin: bool) -> None:
    """The last assignment is the one written, so it is the one the links are checked against."""
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        kept, other = boat(owner_id=port.mine, dock_id=ours.id), boat(owner_id=port.theirs)
        await kept.save()
        await other.save()
    for dock in (None, ours, foreign):  # None: the row keeps the link to ours
        async with context(actor=SYSTEM, org=port.mine):
            row = await model("boat").where(id=kept.id).with_related("owner").first()
            twin_row = await model("boat").find_or_fail(other.id)
            if how == "del":
                del row.owner
            else:
                row.owner = None
            row.owner_id = port.theirs
            if twin:
                row.twin = twin_row
            if dock is not None:
                row.dock_id = dock.id
            if dock is foreign:
                await row.save()
            else:
                with pytest.raises(InvalidInput, match="dock_id: no Dock with"):
                    await row.save()
    async with context(actor=SYSTEM, org=None):
        row = await model("boat").find_or_fail(kept.id)
        assert (row.owner_id, row.dock_id) == (port.theirs, foreign.id)


@pytest.mark.parametrize("twin", [False, True])
@pytest.mark.parametrize("how", ["none", "del"])
async def test_a_row_whose_owner_is_cleared_after_its_id_is_set_belongs_to_none(port: Port, how: str, twin: bool) -> None:
    """Its links are then of the context's organization."""
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        kept, other = boat(owner_id=port.mine, dock_id=ours.id), boat(owner_id=port.mine)
        await kept.save()
        await other.save()
    for dock in (foreign, ours):
        async with context(actor=SYSTEM, org=port.mine):
            row = await model("boat").where(id=kept.id).with_related("owner").first()
            twin_row = None if not twin else await model("boat").find_or_fail(other.id)
            row.owner_id = port.theirs
            row.dock_id = dock.id
            if how == "del":
                del row.owner
            else:
                row.owner = None
            if dock is foreign:
                with pytest.raises(InvalidInput, match="dock_id: no Dock with"):
                    await row.save()
            else:
                if twin_row is not None:
                    row.twin = twin_row
                await row.save()
    async with context(actor=SYSTEM, org=None):
        row = await model("boat").find_or_fail(kept.id)
        assert (row.owner_id, row.dock_id) == (None, ours.id)


@pytest.mark.parametrize("twin", [False, True])
@pytest.mark.parametrize("how", ["none", "del"])
@pytest.mark.parametrize("seen", [True, False])
async def test_an_id_of_another_organization_set_after_the_link_is_cleared_is_refused(
    port: Port, seen: bool, how: str, twin: bool
) -> None:
    ours, hidden, foreign = [await stored("memo", org) for org in (port.mine, port.theirs, port.theirs)]
    row, other = await crane(port.mine), await crane(port.mine)
    before = ours.id if seen else hidden.id
    await forced(row, title="new", memo_id=before)
    async with context(actor=SYSTEM, org=port.mine):
        row = await model("crane").where(title="new").with_related("memo").first()
        other = await model("crane").find_or_fail(other.id)
        assert (row.memo is not None) == seen
        if how == "del":
            del row.memo
        else:
            row.memo = None
        row.memo_id = foreign.id
        if twin:
            row.twin = other
        with pytest.raises(InvalidInput, match="memo_id: no Memo with"):
            await row.save()
    assert await linked("crane", "memo_id") == [before]


async def test_an_owner_that_is_not_written_is_refused(port: Port) -> None:
    """SQLAlchemy writes no record that left the session, so the row would stay in its organization."""
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        kept = boat(owner_id=port.mine, dock_id=ours.id)
        await kept.save()
    async with context(actor=SYSTEM, org=None) as ctx:
        row = await model("boat").where(id=kept.id).with_related("owner").first()
        theirs = await Organization.find_or_fail(port.theirs)
        row.owner = theirs
        row.dock_id = foreign.id
        ctx.session.expunge(theirs)
        with pytest.raises(InvalidInput, match="owner_id and owner disagree"):
            await ctx.session.flush()
        ctx.session.expunge(row)  # else the context saves it again as it ends


async def test_an_owner_replaces_an_empty_id(port: Port) -> None:
    foreign = await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        row = boat(owner=await Organization.find_or_fail(port.theirs), owner_id=None, dock_id=foreign.id)
        await row.save()
        assert row.owner_id == port.theirs


async def test_a_deleted_owner_is_an_empty_one(port: Port) -> None:
    ours = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=None):
        kept = boat(owner_id=port.mine, dock_id=ours.id)
        await kept.save()
    async with context(actor=SYSTEM, org=None):
        row = await model("boat").where(id=kept.id).with_related("owner").first()
        del row.owner
        with pytest.raises(PolicyDenied):
            await row.save()


@pytest.mark.parametrize("twin", ["none", "theirs"])
async def test_a_deleted_owner_is_an_empty_one_when_a_link_to_its_own_model_changes(port: Port, twin: str) -> None:
    """SQLAlchemy then saves row by row, and by itself would skip the deletion and keep the old id."""
    foreign = await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        kept, other = boat(owner_id=port.mine), boat(owner_id=port.theirs)
        await kept.save()
        await other.save()
    async with context(actor=SYSTEM, org=port.theirs):
        row = await model("boat").where(id=kept.id).with_related("owner").first()
        row.twin = None if twin == "none" else await model("boat").find_or_fail(other.id)
        del row.owner
        row.dock_id = foreign.id
        await row.save()
    async with context(actor=SYSTEM, org=None):
        row = await model("boat").find_or_fail(kept.id)
        assert (row.owner_id, row.dock_id) == (None, foreign.id)


async def test_a_moved_row_loses_a_link_it_deletes_when_a_link_to_its_own_model_changes(port: Port) -> None:
    ours = await stored("memo", port.mine)
    twin = await crane(port.theirs)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo_id=ours.id).save()
    async with context(actor=SYSTEM, org=port.mine):
        row, other = await model("crane").where(title="new").with_related("memo").first(), await model("crane").find_or_fail(twin.id)
        row.organization_id = port.theirs
        row.twin = other
        del row.memo
        await row.save()
    assert await linked("crane", "memo_id") == [None]


async def test_a_row_moves_without_a_link_it_deletes(port: Port) -> None:
    ours = await stored("memo", port.mine)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo_id=ours.id).save()
    async with context(actor=SYSTEM, org=port.mine):
        row = await model("crane").where(title="new").with_related("memo").first()
        del row.memo
        row.organization_id = port.theirs
        await row.save()
        assert (row.organization_id, row.memo_id) == (port.theirs, None)


@pytest.mark.parametrize("twin", [False, True])
@pytest.mark.parametrize("moves", [False, True])
async def test_a_deleted_link_is_emptied_when_its_record_read_none(port: Port, moves: bool, twin: bool) -> None:
    """The call may not see the memo, so it reads None while the row has its id. With `twin`, SQLAlchemy saves row by row."""
    ours = await stored("memo", port.mine)
    owner = port.theirs if moves else port.mine
    other = await crane(owner)
    async with context(actor=SYSTEM, org=port.mine):
        await model("crane")(title="new", organization_id=port.mine, memo_id=ours.id).save()
    async with context(actor=SYSTEM, org=port.theirs):
        row = await model("crane").where(title="new").with_related("memo").first()
        assert (row.memo, row.memo_id) == (None, ours.id)
        if twin:
            row.twin = await model("crane").find_or_fail(other.id)
        row.organization_id = owner
        del row.memo
        await row.save()
    assert await linked("crane", "memo_id") == [None]
    assert await linked("crane", "organization_id") == [owner]


async def test_a_new_record_is_of_the_organization_it_is_saved_with(port: Port) -> None:
    """The owner of a record saved with the row that links to it is what the save writes, not what its id says."""
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="twin_id: no Boat with this id"):
            await boat(owner_id=port.mine, twin=boat(owner_id=port.mine, owner=None)).save()
        await boat(owner_id=port.mine, twin=boat(owner_id=port.mine)).save()
        await boat(owner_id=port.mine, twin=boat(owner=None, owner_id=port.mine)).save()  # the last one counts
    async with context(actor=SYSTEM, org=None) as ctx:
        mine = await Organization.find_or_fail(port.mine)
        row = boat(owner_id=port.mine, twin=boat(owner=mine))
        ctx.session.add(row)
        ctx.session.expunge(mine)
        with pytest.raises(InvalidInput, match="twin_id: no Boat with this id"):
            await ctx.session.flush()
        ctx.session.expunge(row.twin)
        ctx.session.expunge(row)


async def test_a_row_that_leaves_its_organization_follows_the_contexts(port: Port) -> None:
    ours = await stored("dock", port.mine)
    for org, refusal in ((None, PolicyDenied), (port.theirs, InvalidInput), (port.mine, None)):
        async with context(actor=SYSTEM, org=None):
            kept = boat(owner_id=port.mine, dock_id=ours.id)
            await kept.save()
        async with context(actor=SYSTEM, org=org):
            row = await model("boat").where(id=kept.id).with_related("owner").first()
            row.owner = None
            if refusal is None:
                await row.save()
                assert row.owner_id is None
            else:
                with pytest.raises(refusal):
                    await row.save()


async def test_update_of_many_rows_owned_through_a_relation(port: Port) -> None:
    ours, foreign = await stored("dock", port.mine), await stored("dock", port.theirs)
    async with context(actor=SYSTEM, org=None):
        await boat(owner_id=port.mine).save()
        assert await model("boat").where(owner_id=port.mine).update(dock_id=ours.id) == 1
        with pytest.raises(InvalidInput):
            await model("boat").where(owner_id=port.mine).update(dock_id=foreign.id)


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


async def test_update_says_that_the_rows_are_of_several_organizations(port: Port) -> None:
    ours = await stored("dock", port.mine)
    await crane(port.mine)
    await crane(port.theirs)
    async with context(actor=SYSTEM, org=None):
        with pytest.raises(InvalidInput, match="dock_id: .* more than one organization"):
            await model("crane").where(organization_id__in=[port.mine, port.theirs]).update(dock_id=ours.id)


async def test_update_that_finds_no_row_writes_none(port: Port) -> None:
    ours = await stored("dock", port.mine)
    async with context(actor=SYSTEM, org=None):
        assert await model("crane").where(organization_id=port.mine).update(dock_id=ours.id) == 0


async def test_update_never_reaches_a_row_of_no_organization(port: Port) -> None:
    ours = await stored("dock", port.mine)
    await crane(None)
    await crane(port.mine)
    Crane = model("crane")
    async with context(actor=SYSTEM, org=port.mine):
        for unheld in (Crane.where(organization_id=None), Crane.where(Q(organization_id=None) | Q(organization_id=port.mine))):
            with pytest.raises(ConfigurationError, match="needs the query to filter organization_id"):
                await unheld.update(dock_id=ours.id)
        assert await Crane.where(organization_id__in=[None]).update(dock_id=ours.id) == 0
        assert await Crane.where(organization_id__in=[port.mine, None]).update(dock_id=ours.id) == 1
        assert await Crane.where(organization_id=None, dock_id=None).count() == 1


async def test_update_leaves_a_row_that_joins_after_the_check(port: Port, monkeypatch: pytest.MonkeyPatch) -> None:
    ours = await stored("dock", port.mine)
    await crane(port.mine)
    real = persistence.check_reference

    async def joined(ctx: Any, *args: Any) -> None:
        await real(ctx, *args)
        table = model("crane").__table__
        await ctx.session.execute(insert(table).values(title="late", organization_id=port.theirs))

    monkeypatch.setattr(persistence, "check_reference", joined)
    async with context(actor=SYSTEM, org=None):
        rows = model("crane").where(organization_id__in=[port.mine, port.theirs])
        assert await rows.update(dock_id=ours.id) == 1
    assert await linked("crane", "dock_id", title="late") == [None]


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
