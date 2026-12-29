"""Who made a change to a global record is shown by `ChangeEntry.for_record()` to the organization they acted in only
(17tnw2bwjaj): everyone else reads the change without the person (tests/apps/change_log_people.py)."""

import inspect
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

from bast import Q, Related, Settings, scope
from bast._context import Actor, context, system
from bast.auth import issue_access_token
from bast.change_log import ChangeEntry, record_event
from bast.errors import ConfigurationError, InvalidInput
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.models.aggregate import Count
from bast.models.changes import permit_insert
from bast.models.query import Query
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

MODULE: Final = "tests.apps.change_log_people"
FEATURES: Final = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket")
SYSTEM: Final = system("billing")
AGENT: Final = "browser/1"
STAMPS: Final = {"created_by_id", "updated_by_id"}


@dataclass
class Shop:
    client: TestClient
    acme: int
    globex: int
    ann: int
    bob: int
    in_acme: TestClient
    in_globex: TestClient
    nowhere: TestClient
    """`ann`, a member of Acme, naming no organization."""
    plan: Any

    def person(self) -> Actor:
        return Actor(type="user", id=str(self.ann))


def app_module() -> Any:
    return sys.modules[MODULE]


async def _rename(actor: Actor, org: int | None, plan_id: int, name: str) -> None:
    async with context(actor=actor, org=org) as ctx:
        ctx.client_address, ctx.user_agent = "203.0.113.9", AGENT
        plan = await app_module().Plan.find_or_fail(plan_id)
        plan.name = name
        await plan.save()


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Shop]:
    """A plan changed by the system, by Ann in Acme, and by Ann in no organization."""
    drivers = {"realtime_broker": "memory", "rate_limit_store": "memory"}
    configured = settings.model_copy(update=drivers)
    async with built_app(MODULE, FEATURES, tmp_path, configured) as built, TestClient(built) as client:
        acme, globex = await client.orgs.create("Acme"), await client.orgs.create("Globex")
        ann, bob = await client.users.create(org=acme, role="owner"), await client.users.create(org=globex, role="owner")
        async with context(actor=SYSTEM, org=None):
            plan = app_module().Plan(name="new")
            await plan.save()
        person = Actor(type="user", id=str(ann.id))
        await _rename(person, acme.id, plan.id, "in acme")
        await _rename(person, None, plan.id, "in none")
        yield Shop(
            client=client, acme=acme.id, globex=globex.id, ann=ann.id, bob=bob.id,
            in_acme=client.as_user(ann, acme), in_globex=client.as_user(bob, globex),
            nowhere=client.with_headers({"Authorization": f"Bearer {issue_access_token(ann.id)}"}), plan=plan,
        )  # fmt: skip


def person_of(entry: ChangeEntry) -> tuple[Any, ...]:
    return (entry.actor_id, entry.client_address, entry.user_agent, entry.acting_organization_id)


NOBODY: Final = (None, None, None, None)


# --- what is stored ----------------------------------------------------------------------------------------------


async def test_an_entry_records_the_organization_its_actor_acted_in(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        event = await record_event("plan.read", shop.plan, organization=None)
        assert (event.organization_id, event.acting_organization_id) == (None, shop.acme)
        mine = await record_event("plan.read", shop.plan)
        assert (mine.organization_id, mine.acting_organization_id) == (shop.acme, shop.acme)
        entries = await ChangeEntry.where(target_type="plans", action="updated").order_by("id").get()
    assert [(entry.organization_id, entry.acting_organization_id) for entry in entries] == [(None, shop.acme), (None, None)]


# --- who sees the person -----------------------------------------------------------------------------------------


async def test_the_organization_the_person_acted_in_reads_the_whole_entry(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        _, in_acme, in_none = await ChangeEntry.for_record(shop.plan).get()
    assert person_of(in_acme) == (str(shop.ann), "203.0.113.0", AGENT, shop.acme)
    assert in_acme.changes == {"before": {"name": "new"}, "after": {"name": "in acme"}}  # `actor_id` names the person
    assert person_of(in_none) == NOBODY  # Ann acted in no organization: nobody's, Acme's neither


@pytest.mark.parametrize("reader", ["globex", None])
async def test_everyone_else_reads_the_change_without_the_person(shop: Shop, reader: str | None) -> None:
    async with context(actor=SYSTEM, org=getattr(shop, reader) if reader else None):
        created, in_acme, in_none = await ChangeEntry.for_record(shop.plan).get()
    for entry, name, before in ((in_acme, "in acme", "new"), (in_none, "in none", "in acme")):
        assert person_of(entry) == NOBODY
        assert (entry.action, entry.actor_type, entry.via, entry.target_id) == ("updated", "user", "internal", shop.plan.id)
        assert (entry.changes["before"]["name"], entry.changes["after"]["name"]) == (before, name)
        assert entry.id and entry.created_at
    assert (created.actor_type, created.actor_id) == ("system", "billing")
    # Left out, not masked: a stamp is recorded only when it changes, so one missing beside a mask would tell that two
    # changes were made by the same person.
    assert not any(STAMPS & entry.changes[side].keys() for entry in (created, in_acme, in_none) for side in entry.changes)


async def test_a_whole_entry_does_not_tell_who_changed_the_record_before(shop: Shop) -> None:
    """Not another organization's user by id, nor, by a stamp that is or is not there, that it was the same person."""
    bob = Actor(type="user", id=str(shop.bob))
    seen: list[Any] = []
    for before in (bob, shop.person()):
        async with context(actor=bob, org=shop.globex):
            plan = app_module().Plan(name="new")
            await plan.save()
        await _rename(before, shop.acme, plan.id, "hidden")
        await _rename(bob, shop.globex, plan.id, "shown")
        for via in DOORS:
            rows = (await shop.in_globex.call("plan_history", {"plan_id": plan.id}, via=via)).ok()
            seen.append([row["changes"] for row in rows])
        async with context(actor=bob, org=shop.globex):
            await (await app_module().Plan.find_or_fail(plan.id)).delete()
            deleted = (await ChangeEntry.for_record(plan).get())[-1]
        assert (deleted.action, deleted.actor_id, deleted.changes["before"]["name"]) == ("deleted", str(shop.bob), "shown")
        assert not STAMPS & deleted.changes["before"].keys()
    assert all(changes == {"before": {"name": "hidden"}, "after": {"name": "shown"}} for *_, changes in seen)
    assert not any(STAMPS & side.keys() for entries in seen for changes in entries for side in changes.values())


async def test_an_organizations_own_record_keeps_its_stamps(shop: Shop) -> None:
    async with context(actor=shop.person(), org=shop.acme):
        note = app_module().Note(name="n")
        await note.save()
    async with context(actor=Actor(type="user", id=str(shop.bob)), org=shop.acme):
        note = await app_module().Note.find_or_fail(note.id)
        note.name = "m"
        await note.save()
        edited = (await ChangeEntry.for_record(note).get())[-1]
    assert (edited.changes["before"]["updated_by_id"], edited.changes["after"]["updated_by_id"]) == (shop.ann, shop.bob)


async def test_an_organizations_entry_from_before_the_column_is_whole_to_it(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        old = ChangeEntry(
            action="plan.old", target_type="plans", target_id=shop.plan.id, organization_id=shop.acme,
            acting_organization_id=None, actor_type="user", actor_id="5", via="rest", changes={}, metadata={},
            client_address="203.0.113.0", user_agent=AGENT,
        )  # fmt: skip
        permit_insert(old)
        await old.save()
        [found] = await ChangeEntry.for_record(shop.plan).where(actor_id="5").get()
        assert person_of(found) == ("5", "203.0.113.0", AGENT, None)
        assert person_of((await ChangeEntry.for_record(shop.plan).get())[-1]) == person_of(found)


async def test_a_systems_name_stays_and_its_address_does_not(shop: Shop) -> None:
    await _rename(SYSTEM, shop.acme, shop.plan.id, "by the system")
    async with context(actor=SYSTEM, org=shop.globex):
        entry = (await ChangeEntry.for_record(shop.plan).get())[-1]
    assert person_of(entry) == ("billing", None, None, None)


@pytest.mark.parametrize("kind", ["api_key", "agent"])
async def test_an_api_key_and_an_agent_are_hidden_as_a_user_is(shop: Shop, kind: Any) -> None:
    async with context(actor=Actor(type=kind, id="77"), org=shop.acme):
        await record_event("plan.read", shop.plan, organization=None)
    for org, seen in ((shop.acme, "77"), (shop.globex, None), (None, None)):
        async with context(actor=SYSTEM, org=org):
            entry = (await ChangeEntry.for_record(shop.plan).get())[-1]
            assert (entry.actor_type, entry.actor_id) == (kind, seen)
            assert await ChangeEntry.for_record(shop.plan).where(actor_id="77").count() == (1 if seen else 0)


async def test_a_column_only_named_like_a_stamp_is_kept(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        sheet = app_module().Sheet(name="s", updated_by_id=77)
        await sheet.save()
    async with context(actor=SYSTEM, org=shop.globex):
        [entry] = await ChangeEntry.for_record(sheet).get()
    assert entry.changes["after"]["updated_by_id"] == 77


async def test_an_event_of_the_readers_organization_is_whole(shop: Shop) -> None:
    async with context(actor=shop.person(), org=shop.acme):
        await record_event("plan.discussed", shop.plan)
        assert (await ChangeEntry.for_record(shop.plan).get())[-1].actor_id == str(shop.ann)
    async with context(actor=SYSTEM, org=shop.globex):
        assert "plan.discussed" not in [entry.action for entry in await ChangeEntry.for_record(shop.plan).get()]


async def test_where_reads_whole_entries_before_and_after_for_record(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=None):
        whole = ChangeEntry.where(target_type="plans", action="updated").order_by("id")
        first = [person_of(entry) for entry in await whole.get()]
        assert [person_of(entry) for entry in (await ChangeEntry.for_record(shop.plan).get())[1:]] == [NOBODY, NOBODY]
        assert [person_of(entry) for entry in await whole.get()] == first
    assert first == [(str(shop.ann), "203.0.113.0", AGENT, shop.acme), (str(shop.ann), "203.0.113.0", AGENT, None)]


# --- the doors ---------------------------------------------------------------------------------------------------


def _sent(data: Any) -> list[dict[str, Any]]:
    return data["items"] if isinstance(data, dict) else data


@pytest.mark.parametrize(
    ("reader", "action"),
    [
        ("in_globex", "plan_history"),
        ("in_globex", "plan_history_page"),
        ("in_globex", "plan_history_numbered"),
        ("nowhere", "plan_history_either_way"),
        ("anonymous", "plan_history_public"),
        ("in_acme", "plan_history_public"),  # a public action runs in no organization
    ],
)
async def test_no_door_sends_the_person_to_anyone_else(shop: Shop, reader: str, action: str) -> None:
    caller = shop.client.anonymous() if reader == "anonymous" else getattr(shop, reader)
    for via in DOORS:
        rows = _sent((await caller.call(action, {"plan_id": shop.plan.id}, via=via)).ok())
        assert len(rows) == 3, via
        for row in rows[1:]:
            values = {key.replace("_", "").lower(): value for key, value in row.items()}
            assert [values[key] for key in ("actorid", "clientaddress", "useragent", "actingorganizationid")] == [None] * 4, via
            assert values["actortype"] == "user", via
            assert not any(STAMPS & side.keys() for side in values["changes"].values()), via


@pytest.mark.parametrize("action", ["plan_history", "plan_history_page", "plan_history_numbered"])
async def test_every_door_sends_the_person_to_their_organization(shop: Shop, action: str) -> None:
    for via in DOORS:
        rows = _sent((await shop.in_acme.call(action, {"plan_id": shop.plan.id}, via=via)).ok())
        values = {key.replace("_", "").lower(): value for key, value in rows[1].items()}
        assert (values["actorid"], values["useragent"], values["actingorganizationid"]) == (str(shop.ann), AGENT, shop.acme), via


# --- every way to read the query ---------------------------------------------------------------------------------

ANSWERED: Final = {"model", "where", "order_by", "limit", "offset", "get", "first", "first_or_fail", "count", "paginate", "page"}
REFUSED: Final[dict[str, tuple[Any, ...]]] = {
    "with_deleted": (), "only_deleted": (), "alive": (), "for_update": (), "aggregate": (), "update": (),
    "scoped_select": (None,), "filter_value": ("actor_id", "1"), "with_related": ("organization",),
}  # fmt: skip


def test_every_public_way_to_read_a_query_is_answered_or_refused() -> None:
    """A new public method of `Query` fails here until it hides the person or is refused."""
    public = {name for name in dir(Query) if not name.startswith("_")}
    assert public == ANSWERED | REFUSED.keys()


@pytest.mark.parametrize("name", REFUSED)
async def test_the_other_ways_are_refused(shop: Shop, name: str) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        for query in (ChangeEntry.for_record(shop.plan), ChangeEntry.for_record(shop.plan).where(action="updated").limit(2)):
            with pytest.raises(ConfigurationError, match=r"ChangeEntry\.where\(\.\.\.\)"):
                answer = getattr(query, name)(*REFUSED[name])
                if inspect.isawaitable(answer):
                    await answer


async def test_every_read_hides_the_person(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        query = ChangeEntry.for_record(shop.plan).where(action="updated")
        chained = query.order_by("-id").offset(0).limit(5)
        read = [
            *await query.get(), *await chained.get(), await query.first(), await query.first_or_fail(),
            *(await query.paginate(1)).items, *(await query.paginate(5)).items, *(await query.page(1, 5)).items,
            *(await query.page(2, 1)).items,
        ]  # fmt: skip
        assert await query.count() == 2
    assert [person_of(entry) for entry in read if entry is not None] == [NOBODY] * 12


async def test_pages_follow_one_another(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        query = ChangeEntry.for_record(shop.plan).order_by("-created_at")
        names: list[str] = []
        after: str | None = None
        for _ in range(3):
            page = await query.paginate(1, after)
            names += [entry.changes["after"]["name"] for entry in page.items]
            after = page.next_cursor
    assert (names, after) == (["in none", "in acme", "new"], None)


# --- no way round by asking --------------------------------------------------------------------------------------


def _guesses(shop: Shop) -> dict[str, Any]:
    """Filters that would each confirm the person, were they asked of the stored values."""
    entry = {"actor_id": str(shop.ann), "client_address": "203.0.113.0", "user_agent": AGENT, "acting_organization_id": shop.acme}
    guesses: dict[str, Any] = {name: Q(**{name: value}) for name, value in entry.items()}
    guesses |= {f"{name} in": Q(**{f"{name}__in": [value]}) for name, value in entry.items()}
    guesses |= {f"{name} is set": Q(**{f"{name}__isnull": False}) for name in entry}
    guesses |= {f"{name} is null": Q(**{f"{name}__isnull": True}) for name in entry}
    guesses |= {f"{name} above": Q(**{f"{name}__gte": value}) for name, value in entry.items()}
    guesses |= {f"{name} contains": Q(**{f"{name}__contains": str(value)[:3]}) for name, value in entry.items() if isinstance(value, str)}
    guesses["or"] = Q(actor_id=str(shop.ann)) | Q(actor_id="0")
    guesses["or, nested"] = Q(action="none") | (Q(action="updated") & (Q(user_agent=AGENT) | Q(client_address="x")))
    guesses["changes is set"] = Q(changes__isnull=False)
    return guesses


async def test_a_filter_on_the_person_matches_only_entries_shown_whole(shop: Shop) -> None:
    for name, guess in _guesses(shop).items():
        for org in (shop.globex, None):
            async with context(actor=SYSTEM, org=org):
                query = ChangeEntry.for_record(shop.plan).where(actor_type="user")
                assert await query.where(guess).count() == 0, (name, org)
                assert await query.where(guess).get() == [], (name, org)


async def test_a_hidden_entry_matches_an_or_only_by_what_is_shown(shop: Shop) -> None:
    hidden = [Q(actor_id=str(shop.ann)), Q(changes__isnull=False), Q(user_agent__isnull=True), Q(acting_organization_id__isnull=True)]
    async with context(actor=SYSTEM, org=shop.globex):
        query = ChangeEntry.for_record(shop.plan)
        for left in hidden:
            for right in hidden:
                found = await query.where(left | right).get()
                assert [entry.actor_type for entry in found if entry.actor_type == "user"] == []
                assert await query.where(left | right).count() == len(found)
            both = await query.where(left | Q(action="updated")).get()  # the shown side matches, and still hides
            assert [person_of(entry) for entry in both if entry.actor_type == "user"] == [NOBODY, NOBODY]


async def test_a_policy_scope_on_the_person_confirms_nobody(shop: Shop) -> None:
    guess = str(shop.ann)
    scope(ChangeEntry)(lambda actor, query: query.where(actor_id=guess))
    async with context(actor=Actor(type="user", id=str(shop.bob)), org=shop.globex):  # no scope binds the system
        query = ChangeEntry.for_record(shop.plan)
        page = await query.page()
        assert (page.total_count, page.items, await query.count(), await query.get()) == (0, [], 0, [])


async def test_narrowing_it_in_basts_own_code_still_hides(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        narrowed = ChangeEntry.for_record(shop.plan)._and(ChangeEntry.__table__.c.action == "updated")  # pyright: ignore[reportPrivateUsage]
        assert [person_of(entry) for entry in await narrowed.get()] == [NOBODY, NOBODY]


async def test_the_persons_organization_filters_by_them(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        found = await ChangeEntry.for_record(shop.plan).where(actor_id=str(shop.ann)).get()
        assert [entry.changes["after"]["name"] for entry in found] == ["in acme"]
        assert await ChangeEntry.where(target_type="plans", actor_id=str(shop.ann)).count() == 2


async def test_a_systems_name_is_filtered_on_by_anyone(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        assert await ChangeEntry.for_record(shop.plan).where(actor_id="billing").count() == 1


@pytest.mark.parametrize("value", [{"after": {"updated_by_id": 1}}, "1", 1])
async def test_changes_cannot_be_searched(shop: Shop, value: Any) -> None:
    async with context(actor=SYSTEM, org=shop.globex):
        query = ChangeEntry.for_record(shop.plan).where(actor_type="user")
        for key in ("changes", "changes__contains", "changes__updated_by_id", "changes__after__updated_by_id"):
            try:
                found = await query.where(**{key: value}).count()
            except InvalidInput:
                continue
            assert found == 0, key


@pytest.mark.parametrize("name", ["actor_id", "client_address", "user_agent", "acting_organization_id", "changes"])
async def test_ordering_by_the_person_is_refused(shop: Shop, name: str) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        for spec in (name, f"-{name}"):
            with pytest.raises(ConfigurationError, match=r"ChangeEntry\.where\(\.\.\.\)"):
                ChangeEntry.for_record(shop.plan).order_by("action", spec)


async def test_ordering_by_something_related_is_refused(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        for spec in (Related("organization", "name"), -Related("anything", Count())):
            with pytest.raises(ConfigurationError, match=r"ChangeEntry\.where\(\.\.\.\)"):
                ChangeEntry.for_record(shop.plan).order_by(spec)


# --- the copies --------------------------------------------------------------------------------------------------


async def test_an_entry_without_its_person_cannot_be_saved_or_deleted(shop: Shop) -> None:
    for write in ("save", "delete"):
        async with context(actor=SYSTEM, org=shop.globex):
            entry = (await ChangeEntry.for_record(shop.plan).get())[-1]
            entry.action = "forged"
            with pytest.raises(ConfigurationError):
                await getattr(entry, write)()
    with pytest.raises(ConfigurationError):
        async with context(actor=SYSTEM, org=shop.globex) as ctx:
            ctx.session.add((await ChangeEntry.for_record(shop.plan).get())[-1])
            await ctx.session.flush()
    async with context(actor=SYSTEM, org=None):
        assert await ChangeEntry.where(target_type="plans").count() == 3
        assert await ChangeEntry.where(action="forged").count() == 0


async def test_changing_a_copy_leaves_the_loaded_entry_alone(shop: Shop) -> None:
    async with context(actor=SYSTEM, org=shop.acme):
        await record_event("plan.read", shop.plan, organization=None, after={"tags": ["a"]}, metadata={"tags": ["a"]})
    async with context(actor=SYSTEM, org=shop.globex):
        whole = await ChangeEntry.where(action="plan.read").first_or_fail()
        [copy] = await ChangeEntry.for_record(shop.plan).where(action="plan.read").get()
        copy.changes["after"]["tags"].append("b")
        copy.metadata["tags"].append("b")
        assert (whole.changes["after"], whole.metadata) == ({"tags": ["a"]}, {"tags": ["a"]})
