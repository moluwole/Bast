"""A record parameter of a global model whose rows belong to an organization (17tnw2bvq8r): another organization's row,
a row of none, and any row in a call with no organization answer exactly as an id that names nothing, on every door and
in jobs, unless the action names the parameter in `across_organizations` (tests/apps/owned_records.py)."""

import logging
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from bast import Settings, run_action
from bast._context import Actor, context, system
from bast.actions import registry
from bast.actors import ref_of
from bast.audit import AuditEntry
from bast.auth.models import User
from bast.errors import InvalidInput, NotFound
from bast.jobs import run_pending
from bast.jobs.job import queue_as
from bast.jobs.runtime import runtime
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.models.ids import load_record
from bast.models.query import Query
from bast.testing import ALL_DOORS, TestClient, Via
from tests.support.caller_counts import count_request_queries
from tests.testing.conftest import built_app

MODULE = "tests.apps.owned_records"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail", "jobs")
SYSTEM = system("test")
UNKNOWN = 987654
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
KEYS = ("depot", "allowance", "permit", "membership", "invitation", "api_key")
EVERY_MODEL = pytest.mark.parametrize("key", KEYS)


@dataclass
class Town:
    """Two organizations: `ann` acts in `mine`; each organization has a row of every model, by `KEYS`."""

    client: TestClient
    ann: TestClient
    ann_id: int
    mine: int
    theirs: int
    own: dict[str, Any]
    foreign: dict[str, Any]
    shared: Any

    def actor(self) -> Actor:
        return Actor(type="user", id=str(self.ann_id), roles=frozenset({"owner"}))


def app_module() -> Any:
    return sys.modules[MODULE]


def named(key: str, record: Any) -> Any:
    """The id a client names `record` by."""
    return str(record.uid) if key == "permit" else record.id


def nothing(key: str) -> Any:
    return str(uuid4()) if key == "permit" else UNKNOWN


async def _rows(client: TestClient, org: Any, user: Any) -> dict[str, Any]:
    m = app_module()
    key = (await client.api_keys.create(org=org)).model
    async with context(actor=SYSTEM, org=None):
        rows = {
            "depot": m.Depot(title="d", home_id=org.id),
            "allowance": m.Allowance(title="a", organization_id=org.id),
            "permit": m.Permit(title="p", organization_id=org.id),
            "invitation": m.Invitation(organization_id=org.id, email="new@x.io", role="member", token_hash=f"h{org.id}"),
        }
        for row in rows.values():
            await row.save()
        member = await m.Membership.where(user_id=user.id, organization_id=org.id).first()
    return {**rows, "membership": member, "api_key": key}


@pytest.fixture
async def town(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Town]:
    configured = settings.model_copy(
        update={"queue_driver": "memory", "realtime_broker": "memory", "rate_limit_store": "memory"}
    )
    async with built_app(MODULE, FEATURES, tmp_path, configured) as built, TestClient(built) as client:
        app_module().RAN.clear()
        mine, theirs = await client.orgs.create("Acme"), await client.orgs.create("Beta")
        ann = await client.users.create(org=mine, role="owner")
        bob = await client.users.create(org=theirs, role="owner")
        own, foreign = await _rows(client, mine, ann), await _rows(client, theirs, bob)
        async with context(actor=SYSTEM, org=None):
            shared = app_module().Allowance(title="everyone", organization_id=None)
            await shared.save()
        yield Town(client, client.as_user(ann, org=mine), ann.id, mine.id, theirs.id, own, foreign, shared)


def same_refusal(refused: Any, unknown: Any) -> None:
    """Both failed as not found, with nothing between them to tell which id exists."""
    assert refused.failed_with("not_found"), refused
    assert (refused.status, refused.error, refused.message, refused.details) == (
        unknown.status, unknown.error, unknown.message, unknown.details,
    )  # fmt: skip


# --- refused by default ------------------------------------------------------------------------------


@EVERY_DOOR
@EVERY_MODEL
@pytest.mark.parametrize("verb", ["read", "touch"])
async def test_another_organizations_row_answers_as_an_unknown_id(town: Town, via: Via, key: str, verb: str) -> None:
    action = f"{verb}_{key}"
    refused = await town.ann.call(action, {"target_id": named(key, town.foreign[key])}, via=via)
    same_refusal(refused, await town.ann.call(action, {"target_id": nothing(key)}, via=via))
    assert app_module().RAN == []
    own = town.own[key]
    assert (await town.ann.call(action, {"target_id": named(key, own)}, via=via)).ok() == {"id": own.id}


@EVERY_DOOR
async def test_a_row_of_no_organization_answers_as_an_unknown_id(town: Town, via: Via) -> None:
    refused = await town.ann.call("read_allowance", {"target_id": town.shared.id}, via=via)
    same_refusal(refused, await town.ann.call("read_allowance", {"target_id": UNKNOWN}, via=via))


@EVERY_DOOR
@pytest.mark.parametrize("operation", ["get", "update", "delete"])
async def test_the_generated_actions_refuse_another_organizations_row(town: Town, via: Via, operation: str) -> None:
    extra = {"title": "changed"} if operation == "update" else {}
    theirs = town.foreign["depot"].id
    refused = await town.ann.call(f"{operation}_depot", {"depot_id": theirs, **extra}, via=via)
    same_refusal(refused, await town.ann.call(f"{operation}_depot", {"depot_id": UNKNOWN, **extra}, via=via))
    async with context(actor=SYSTEM, org=None):
        assert (await app_module().Depot.find_or_fail(theirs)).title == "d"
    (await town.ann.call(f"{operation}_depot", {"depot_id": town.own["depot"].id, **extra}, via=via)).ok()


async def test_with_no_organization_no_row_loads_not_even_one_of_none(town: Town) -> None:
    nowhere = town.client.as_system()
    for key, record in (("allowance", town.shared), ("allowance", town.own["allowance"]), ("depot", town.own["depot"])):
        refused = await nowhere.call(f"read_{key}", {"target_id": record.id}, via="internal")
        same_refusal(refused, await nowhere.call(f"read_{key}", {"target_id": UNKNOWN}, via="internal"))


async def test_a_soft_deleted_membership_of_the_callers_organization_is_still_not_found(town: Town) -> None:
    user = await town.client.users.create(org=None)
    m = app_module()
    async with context(actor=SYSTEM, org=None):
        member = m.Membership(user_id=user.id, organization_id=town.mine, role="member")
        await member.save()
        await member.soft_delete()
    for verb in ("read", "reach"):
        assert (await town.ann.call(f"{verb}_membership", {"target_id": member.id})).failed_with("not_found")


# --- indistinguishable -------------------------------------------------------------------------------


@EVERY_MODEL
async def test_a_refused_row_costs_and_leaves_what_an_unknown_id_does(
    town: Town, key: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def told(id_: Any) -> tuple[int, dict[str, int], list[str], list[Any]]:
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="bast"), count_request_queries(town.client.app.database.engine) as counts:
            await town.ann.call(f"touch_{key}", {"target_id": id_})
        async with context(actor=SYSTEM, org=None):
            entries = await AuditEntry.where(action=f"touch_{key}").order_by("id").get()
        shown = [(e.outcome, e.error, e.record_id == id_, e.organization_id) for e in entries]
        logged = [r.getMessage().replace(str(id_), "<id>") for r in caplog.records if r.name.startswith("bast")]
        async with context(actor=SYSTEM, org=None):
            for entry in entries:
                await entry.delete()
        return counts.statements, counts.by_label, logged, shown

    refused = await told(named(key, town.foreign[key]))
    assert refused == await told(nothing(key))
    assert refused[1][f"touch_{key}"] == 1  # one query for the record


@pytest.mark.parametrize("static", [False, True])
async def test_a_models_own_find_or_fail_still_decides_what_the_rule_lets_through(
    town: Town, monkeypatch: pytest.MonkeyPatch, static: bool
) -> None:
    """An app's override hides more (an archived row, say). It is asked only about a row of the caller's organization, so
    it can never tell another organization's row from an unknown id."""
    m = app_module()
    asked: list[int] = []
    hidden = town.own["depot"].id

    async def find_or_fail(id: int) -> Any:
        asked.append(id)
        if id == hidden:
            raise NotFound("Archived")
        return await m.Depot.find(id)

    async def on_the_class(cls: Any, id: int) -> Any:
        return await find_or_fail(id)

    monkeypatch.setattr(m.Depot, "find_or_fail", staticmethod(find_or_fail) if static else classmethod(on_the_class))
    async with context(actor=SYSTEM, org=None):
        shown = m.Depot(title="shown", home_id=town.mine)
        await shown.save()
    archived = await town.ann.call("read_depot", {"target_id": hidden})
    assert archived.failed_with("not_found") and archived.message == "Archived"
    assert (await town.ann.call("read_depot", {"target_id": shown.id})).ok() == {"id": shown.id}
    refused = await town.ann.call("read_depot", {"target_id": town.foreign["depot"].id})
    same_refusal(refused, await town.ann.call("read_depot", {"target_id": UNKNOWN}))
    assert asked == [hidden, shown.id]


async def test_a_record_is_loaded_with_the_filters_it_needs_and_no_others(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model the rule does not hold builds its query once (17tnw2bx7vp); one it holds keeps its organization's filter."""
    m, built = app_module(), list[str]()
    condition = cast(Any, Query)._filter_condition

    def noted(self: Query[Any], key: str, value: Any) -> Any:
        built.append(key)
        return condition(self, key, value)

    monkeypatch.setattr(Query, "_filter_condition", noted)

    async def filters(model: Any, id_: int, *, across: bool = False) -> list[str]:
        built.clear()
        assert (await load_record(model, id_, across=across)).id == id_
        return list(built)

    async with context(actor=SYSTEM, org=town.mine):
        assert await filters(User, town.ann_id) == ["id"]
        assert await filters(m.Depot, town.foreign["depot"].id, across=True) == ["id"]
        assert await filters(m.Depot, town.own["depot"].id) == ["id", "home_id"]
        with pytest.raises(NotFound):
            await load_record(m.Depot, town.foreign["depot"].id)


async def test_a_model_the_rule_does_not_hold_is_loaded_by_its_own_find_or_fail(
    town: Town, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It answers for an id with no row too: Bast does not look first. An id no column can hold never reaches it."""
    asked: list[int] = []

    async def find_or_fail(cls: Any, id: int) -> Any:
        asked.append(id)
        return "its own answer"

    monkeypatch.setattr(User, "find_or_fail", classmethod(find_or_fail))
    async with context(actor=SYSTEM, org=town.mine):
        assert await load_record(User, UNKNOWN) == "its own answer"
        for impossible in (2**63, 2**70):
            with pytest.raises(InvalidInput):
                await load_record(User, impossible)
    assert asked == [UNKNOWN]


async def test_a_models_own_where_may_still_refuse_to_load_it(town: Town, monkeypatch: pytest.MonkeyPatch) -> None:
    def where(cls: Any, *groups: Any, **filters: Any) -> Any:
        raise NotFound("Not from here")

    monkeypatch.setattr(User, "where", classmethod(where))
    async with context(actor=SYSTEM, org=town.mine):
        with pytest.raises(NotFound, match="Not from here"):
            await load_record(User, town.ann_id)


# --- the opt-out -------------------------------------------------------------------------------------


@EVERY_DOOR
@EVERY_MODEL
async def test_an_opted_out_parameter_takes_any_organizations_row(town: Town, via: Via, key: str) -> None:
    record = town.foreign[key]
    assert (await town.ann.call(f"reach_{key}", {"target_id": named(key, record)}, via=via)).ok() == {"id": record.id}
    assert (await town.ann.call(f"reach_{key}", {"target_id": nothing(key)}, via=via)).failed_with("not_found")


@EVERY_DOOR
async def test_an_opted_out_parameter_takes_a_row_of_no_organization(town: Town, via: Via) -> None:
    assert (await town.ann.call("reach_allowance", {"target_id": town.shared.id}, via=via)).ok() == {"id": town.shared.id}


@EVERY_DOOR
async def test_only_the_named_parameter_is_opted_out(town: Town, via: Via) -> None:
    depot, allowance = town.own["depot"].id, town.foreign["allowance"].id
    both = {"depot_id": depot, "allowance_id": allowance}
    assert (await town.ann.call("pair_up", both, via=via)).ok() == {"depot": depot, "allowance": allowance}
    assert (await town.ann.call("pair_up", {}, via=via)).ok() == {"depot": None, "allowance": None}
    held = {"depot_id": town.foreign["depot"].id, "allowance_id": allowance}
    assert (await town.ann.call("pair_up", held, via=via)).failed_with("not_found")


@pytest.mark.parametrize("via", ["rest", "graphql", "internal"])
async def test_an_opted_out_public_action_takes_any_row_in_no_organization(town: Town, via: Via) -> None:
    depot = town.foreign["depot"].id
    for caller in (town.client, town.ann):
        assert (await caller.call("public_reach", {"depot_id": depot}, via=via)).ok() == {"id": depot, "organization": None}


@EVERY_DOOR
async def test_a_subclass_of_an_action_that_opts_out_refuses_as_any_other(town: Town, via: Via) -> None:
    refused = await town.ann.call("heir_reach", {"target_id": town.foreign["depot"].id}, via=via)
    same_refusal(refused, await town.ann.call("heir_reach", {"target_id": UNKNOWN}, via=via))
    assert app_module().RAN == []
    own = town.own["depot"].id
    assert (await town.ann.call("heir_reach", {"target_id": own}, via=via)).ok() == {"id": own}


async def test_a_public_internal_action_refuses_another_organizations_row(town: Town) -> None:
    """It starts with no opt-out (the app has one), and runs in the organization of the code that calls it."""
    m = app_module()
    foreign, own = town.foreign["membership"].id, town.own["membership"].id
    spec = registry["public_inside"]
    with pytest.raises(NotFound, match="Membership not found"):
        await run_action(spec, {"member_id": foreign}, actor=town.actor(), organization_id=town.mine, via="internal")
    assert m.RAN == []
    await run_action(spec, {"member_id": own}, actor=town.actor(), organization_id=town.mine, via="internal")
    assert m.RAN == [("public_inside", own)]


# --- jobs --------------------------------------------------------------------------------------------


async def test_a_job_refuses_another_organizations_row_when_it_is_dispatched(town: Town) -> None:
    m = app_module()
    async with context(actor=town.actor(), org=town.mine):
        with pytest.raises(NotFound, match="Membership not found"):
            await m.SeeMember.dispatch(member_id=town.foreign["membership"].id)
        await m.SeeMember.dispatch(member_id=town.own["membership"].id)
        await m.ReachMember.dispatch(member_id=town.foreign["membership"].id)
    assert await run_pending() == 2
    assert sorted(m.RAN) == [
        ("reach_member", town.foreign["membership"].id), ("see_member", town.own["membership"].id),
    ]  # fmt: skip


async def test_a_public_job_refuses_another_organizations_row(town: Town) -> None:
    """When it is dispatched, and when one already queued runs."""
    m = app_module()
    foreign, own = town.foreign["membership"].id, town.own["membership"].id
    async with context(actor=town.actor(), org=town.mine):
        with pytest.raises(NotFound, match="Membership not found"):
            await m.PublicSeeMember.dispatch(member_id=foreign)
        await m.PublicSeeMember.dispatch(member_id=own)
    await queue_as(m.PublicSeeMember, {"member_id": foreign}, ref_of(town.actor(), town.mine))
    assert await run_pending() == 2
    assert m.RAN == [("public_see_member", own)]


@pytest.mark.parametrize("queued_in", ["mine", None])
async def test_a_job_queued_earlier_for_another_organizations_row_fails_when_it_runs(town: Town, queued_in: str | None) -> None:
    """As one queued before the upgrade (past `dispatch`'s own check), or in no organization: it is parked as failed with
    NotFound at its first run, and `handle` never runs."""
    m = app_module()
    organization = None if queued_in is None else town.mine
    actor = SYSTEM if queued_in is None else town.actor()
    queued = await queue_as(m.SeeMember, {"member_id": town.foreign["membership"].id}, ref_of(actor, organization))
    assert await run_pending() == 1
    assert m.RAN == []
    [parked] = await runtime().driver.parked(10)
    assert (parked.id, parked.state, parked.attempts) == (queued.job_id, "failed", 1)
    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="see_member").get()
    assert (entry.outcome, entry.error) == ("failed", "NotFound")


# --- realtime ----------------------------------------------------------------------------------------


async def test_a_record_channel_is_refused_as_get_is(town: Town) -> None:
    async with town.ann.websocket() as socket:
        for key, plural in (("depot", "depots"), ("permit", "permits")):
            refused = await socket.subscribe(f"{plural}.{named(key, town.foreign[key])}")
            unknown = await socket.subscribe(f"{plural}.{nothing(key)}")
            assert refused["type"] == "error"
            assert refused["error"] == unknown["error"]
            assert (await socket.subscribe(f"{plural}.{named(key, town.own[key])}"))["type"] == "subscribed"


async def test_a_change_to_another_organizations_row_is_not_delivered(town: Town) -> None:
    from bast.realtime import publish_record

    m = app_module()
    async with town.ann.websocket() as socket:
        own, foreign = town.own["depot"], town.foreign["depot"]
        await socket.subscribe(f"depots.{foreign.id}")
        await socket.subscribe(f"depots.{own.id}")
        for org in (town.theirs, town.mine, None):  # whichever organization the change was made in
            async with context(actor=SYSTEM, org=org):
                publish_record(await m.Depot.find_or_fail(foreign.id), event="updated")
        await socket.no_message(wait=0.3)
        async with context(actor=SYSTEM, org=town.mine):
            publish_record(await m.Depot.find_or_fail(own.id), event="updated")
        assert (await socket.next_message())["data"]["id"] == own.id


async def test_a_change_to_a_row_that_moved_to_another_organization_is_not_delivered(town: Town) -> None:
    """The subscriber was let in while the row was their organization's: each delivery reads it again."""
    from bast.realtime import publish_record

    m = app_module()
    own = town.own["depot"].id
    async with town.ann.websocket() as socket:
        assert (await socket.subscribe(f"depots.{own}"))["type"] == "subscribed"
        async with context(actor=SYSTEM, org=None):
            moved = await m.Depot.find_or_fail(own)
            moved.home_id = town.theirs
            await moved.save()
        async with context(actor=SYSTEM, org=town.mine):
            publish_record(await m.Depot.find_or_fail(own), event="updated")
        await socket.no_message(wait=0.3)


@pytest.mark.parametrize("key", ["depot", "permit"])
async def test_a_graphql_subscription_naming_another_organizations_row_is_refused(town: Town, key: str) -> None:
    async def answer(id_: Any) -> Any:
        shown = f'"{id_}"' if key == "permit" else id_
        async with town.ann.subscribe(f"subscription {{ {key}Updated(id: {shown}) {{ id }} }}") as changes:
            return (await changes.next())["errors"][0]

    refused, unknown = await answer(named(key, town.foreign[key])), await answer(nothing(key))
    assert refused["extensions"]["code"] == "not_found"
    assert (refused["message"], refused["extensions"]) == (unknown["message"], unknown["extensions"])


@pytest.mark.parametrize("key", ["depot", "permit"])
async def test_a_graphql_subscription_to_every_change_skips_another_organizations_row(town: Town, key: str) -> None:
    model = getattr(app_module(), key.title())
    async with town.ann.subscribe(f"subscription {{ {key}Updated {{ title }} }}") as changes:
        async with context(actor=SYSTEM, org=town.mine):  # changed by code acting in the subscriber's organization
            for record, title in ((town.foreign[key], "theirs"), (town.own[key], "mine")):
                found = await model.find_or_fail(record.id)
                found.title = title
                await found.save()
        assert (await changes.next())["data"][f"{key}Updated"] == {"title": "mine"}


# --- without organizations ---------------------------------------------------------------------------


@EVERY_DOOR
async def test_without_organizations_every_row_loads(
    tmp_path: Path, settings: Settings, fresh_process: None, via: Via
) -> None:
    module = "tests.apps.owned_without_organizations"
    async with built_app(module, ("database", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as client:
        async with context(actor=SYSTEM, org=None):
            parcels = [sys.modules[module].Parcel(title="p", organization_id=of) for of in (None, 7)]
            for parcel in parcels:
                await parcel.save()
        for parcel in parcels:
            for action in ("open_parcel", "open_any_parcel"):
                assert (await client.call(action, {"parcel_id": parcel.id}, via=via)).ok() == {"id": parcel.id}
