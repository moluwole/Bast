"""A call that needs an organization and names none (17tnw2bwj59): refused with `organization_required` on every door,
while what works without an organization keeps working; `ORGANIZATION_MISSING=empty` answers as Bast did before
(tests/apps/no_organization.py)."""

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest

from bast import Action, Bast, ConfigurationError, Context, Settings, run_action
from bast._context import Actor, context, system
from bast.actions import registry
from bast.audit import AuditEntry
from bast.auth import issue_access_token
from bast.errors import BAST_ERROR_CODES, OrganizationRequired, PolicyDenied
from bast.jobs import run_pending
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.search.tables import create_search_tables, drop_search_tables
from bast.testing import TestClient, Via
from tests.testing.conftest import built_app

MODULE: Final = "tests.apps.no_organization"
FEATURES: Final = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail", "jobs", "cache", "search")
SYSTEM: Final = system("test")
UNKNOWN: Final = 987654
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket")
"""The doors a client calls; `internal` is code running an action, which is answered as before."""

REQUIRED: Final = ("organization_required", "This action needs an organization: send the X-Organization header")
REQUIRED_ON_SOCKET: Final = (
    "organization_required",
    "This action needs an organization: name it when the connection authenticates",
)
SIGN_IN: Final = ("unauthenticated", "Authentication is required to act in an organization")
DENIED: Final = ("forbidden", "You are not allowed to do this")


@dataclass
class Shop:
    client: TestClient
    nowhere: TestClient
    """`ann`, a member of one organization, naming none."""
    ann: TestClient
    """`ann` in her organization."""
    key: TestClient
    nobody: TestClient
    ann_id: int
    mine: int
    swatch: int
    palette: int
    hue: int
    locker: int

    def actor(self) -> Actor:
        return Actor(type="user", id=str(self.ann_id))


def app_module() -> Any:
    return sys.modules[MODULE]


@asynccontextmanager
async def search_tables(built: Bast) -> AsyncIterator[None]:
    engine = built.database.engine
    async with engine.begin() as conn:
        await create_search_tables(conn, "english")
    try:
        yield
    finally:
        async with engine.begin() as conn:
            await drop_search_tables(conn)


@asynccontextmanager
async def opened(tmp_path: Path, settings: Settings, **values: Any) -> AsyncIterator[Shop]:
    drivers = {"queue_driver": "memory", "realtime_broker": "memory", "rate_limit_store": "memory", "cache_store": "memory"}
    configured = settings.model_copy(update={**drivers, **values})
    async with built_app(MODULE, FEATURES, tmp_path, configured) as built, search_tables(built), TestClient(built) as client:
        app = app_module()
        app.COUNTED.clear()
        mine = await client.orgs.create("Acme")
        ann = await client.users.create(org=mine, role="owner")
        key = await client.api_keys.create(org=mine)
        async with context(actor=SYSTEM, org=None):
            hue = app.Hue(name="red")
            await hue.save()
            locker = app.Locker(label="A1", organization_id=mine.id)
            await locker.save()
        async with context(actor=SYSTEM, org=mine.id):
            swatch = app.Swatch(text="t", hue_id=hue.id)
            await swatch.save()
            palette = app.Palette(text="t")
            await palette.save()
        yield Shop(
            client=client,
            nowhere=client.with_headers({"Authorization": f"Bearer {issue_access_token(ann.id)}"}),
            ann=client.as_user(ann, mine),
            key=client.as_api_key(key),
            nobody=client.anonymous(),
            ann_id=ann.id, mine=mine.id, swatch=swatch.id, palette=palette.id, hue=hue.id, locker=locker.id,
        )  # fmt: skip


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Shop]:
    async with opened(tmp_path, settings) as built:
        yield built


@pytest.fixture
async def lenient(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Shop]:
    async with opened(tmp_path, settings, organization_missing="empty") as built:
        yield built


def shown(result: Any) -> Any:
    """What a call answered: (code, message), a list's number of items, or the data."""
    if result.error is not None:
        return (result.error, result.message)
    data = result.data
    return len(data["items"]) if isinstance(data, dict) and "items" in data else data


def required(via: Via) -> tuple[str, str]:
    return REQUIRED_ON_SOCKET if via == "websocket" else REQUIRED


async def everywhere(caller: TestClient, action: str, inputs: dict[str, Any]) -> dict[str, Any]:
    return {via: shown(await caller.call(action, inputs, via=via)) for via in DOORS}


NO_SWATCH: Final = "A Swatch belongs to an organization, and this context has none"
NO_PALETTE: Final = "A Palette belongs to an organization, and this context has none"

BEFORE: Final[dict[str, tuple[str, dict[str, Any], Any]]] = {
    "list": ("list_swatches", {}, 0),
    "list, unknown filter": ("list_swatches", {"hue_id": UNKNOWN}, 0),
    "list for a role": ("list_palettes", {}, DENIED),
    "get": ("get_swatch", {"swatch_id": 1}, ("not_found", "Swatch not found")),
    "get, unknown": ("get_swatch", {"swatch_id": UNKNOWN}, ("not_found", "Swatch not found")),
    "get for a role": ("get_palette", {"palette_id": 1}, ("not_found", "Palette not found")),
    "create": ("create_swatch", {"text": "n"}, ("forbidden", NO_SWATCH)),
    "create for a role": ("create_palette", {"text": "n"}, DENIED),
    "delete": ("delete_palette", {"palette_id": 1}, ("not_found", "Palette not found")),
    "custom": ("count_swatches", {}, 0),
    "custom for a role": ("count_for_members", {}, DENIED),
    "custom for anyone": ("count_for_anyone", {}, 0),
    "both": ("count_both", {}, [1, 0]),
    "nested": ("count_nested", {}, 0),
    "write": ("write_swatch", {}, ("forbidden", NO_SWATCH)),
    "bulk update": ("rename_palettes", {}, ("forbidden", NO_PALETTE)),
    "search": ("find_swatches", {}, []),
    "search across models": ("find_across", {}, 0),
    "change log": ("note_event", {}, ("forbidden", NO_SWATCH)),
    "owned record": ("open_locker", {"locker_id": 1}, ("not_found", "Locker not found")),
    "owned record, unknown": ("open_locker", {"locker_id": UNKNOWN}, ("not_found", "Locker not found")),
    "optional record": ("peek_swatch", {"swatch_id": 1}, ("not_found", "Swatch not found")),
}
"""What a signed-in caller naming no organization got before, by case: each now refused."""

UNCHANGED: Final[dict[str, tuple[str, dict[str, Any], Any]]] = {
    "global list": ("list_hues", {}, 1),
    "global custom": ("count_hues", {}, 1),
    "public": ("count_public", {}, 0),
    "public, nested": ("count_public_nested", {}, 0),
    "my organizations": ("my_organizations", {}, 1),
    "reads the organization": ("read_organization", {}, None),
    "either way": ("count_either_way", {}, 0),
    "either way, nested": ("count_either_way_nested", {}, 0),
    "staff only": ("staff_only", {}, DENIED),
    "own context": ("count_in_own_context", {}, 0),
    "any locker": ("open_any_locker", {"locker_id": 1}, "A1"),
    "optional record, absent": ("peek_swatch", {}, "none"),
    "policy's own error": ("own_error", {}, ("sign_in_first", "Ask the desk")),
    "policy's own message": ("own_message", {}, ("forbidden", "The desk is closed")),
}
"""What the same caller gets whatever the setting."""


# --- a signed-in user --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", BEFORE)
async def test_a_call_that_needs_an_organization_is_refused_on_every_door(shop: Shop, case: str) -> None:
    action, inputs, _ = BEFORE[case]
    assert await everywhere(shop.nowhere, action, inputs) == {via: required(via) for via in DOORS}


@pytest.mark.parametrize("case", BEFORE)
async def test_code_running_the_action_is_answered_as_before(shop: Shop, case: str) -> None:
    action, inputs, answer = BEFORE[case]
    assert shown(await shop.nowhere.call(action, inputs, via="internal")) == answer


async def test_over_rest_it_is_a_403_with_no_details(shop: Shop) -> None:
    result = await shop.nowhere.call("list_swatches", {}, via="rest")
    assert (result.status, result.details) == (403, None)


@pytest.mark.parametrize("case", UNCHANGED)
async def test_a_call_that_needs_none_is_answered_as_before(shop: Shop, case: str) -> None:
    action, inputs, answer = UNCHANGED[case]
    assert await everywhere(shop.nowhere, action, inputs) == dict.fromkeys(DOORS, answer)


@pytest.mark.parametrize("case", BEFORE | UNCHANGED)
async def test_empty_answers_as_before_on_every_door(lenient: Shop, case: str) -> None:
    action, inputs, answer = (BEFORE | UNCHANGED)[case]
    assert await everywhere(lenient.nowhere, action, inputs) == dict.fromkeys(DOORS, answer)


@pytest.mark.parametrize("action", ["name_organization", "name_nested"])
async def test_an_action_that_declares_it_needs_one_is_refused(shop: Shop, action: str) -> None:
    assert await everywhere(shop.nowhere, action, {}) == {via: required(via) for via in DOORS}


@pytest.mark.parametrize("action", ["name_organization", "name_nested"])
async def test_an_action_that_declares_it_needs_one_is_refused_under_empty_too(lenient: Shop, action: str) -> None:
    assert await everywhere(lenient.nowhere, action, {}) == {via: required(via) for via in DOORS}


@pytest.mark.parametrize("action", ["list_members", "list_api_keys"])
async def test_basts_own_organization_actions_answer_the_same_error(shop: Shop, action: str) -> None:
    for via in ("rest", "graphql", "websocket"):
        assert shown(await shop.nowhere.call(action, {}, via=via)) == required(via)


@pytest.mark.parametrize("action", ["list_members", "list_api_keys"])
async def test_basts_own_organization_actions_answer_as_before_under_empty(lenient: Shop, action: str) -> None:
    for via in ("rest", "graphql", "websocket"):
        assert shown(await lenient.nowhere.call(action, {}, via=via)) == DENIED


async def test_the_message_names_the_configured_header(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with opened(tmp_path, settings, organization_header="X-Team") as shop:
        result = await shop.nowhere.call("list_swatches", {}, via="rest")
    assert result.message == "This action needs an organization: send the X-Team header"


# --- everyone else -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["ann", "key"])
async def test_a_caller_in_an_organization_is_answered_as_before(shop: Shop, who: str) -> None:
    caller: TestClient = getattr(shop, who)
    for action, answer in {"list_swatches": 1, "count_swatches": 1, "count_nested": 1, "name_organization": shop.mine}.items():
        assert await everywhere(caller, action, {}) == dict.fromkeys(DOORS, answer)
    assert await everywhere(caller, "open_locker", {"locker_id": shop.locker}) == dict.fromkeys(DOORS, "A1")


ANONYMOUS: Final[dict[str, tuple[str, dict[str, Any], Any, Any]]] = {
    "list": ("list_swatches", {}, DENIED, DENIED),
    "custom for a role": ("count_for_members", {}, DENIED, DENIED),
    "create": ("create_swatch", {"text": "n"}, DENIED, DENIED),
    "custom for anyone": ("count_for_anyone", {}, 0, SIGN_IN),
    "get": ("get_swatch", {"swatch_id": 1}, ("not_found", "Swatch not found"), SIGN_IN),
    "get, unknown": ("get_swatch", {"swatch_id": UNKNOWN}, ("not_found", "Swatch not found"), SIGN_IN),
    "owned record": ("open_locker", {"locker_id": 1}, ("not_found", "Locker not found"), SIGN_IN),
    "global list": ("list_hues", {}, 1, 1),
    "public": ("count_public", {}, 0, 0),
}
"""An anonymous caller's answers, before and now: the policy's own first, then a 401."""


@pytest.mark.parametrize("case", ANONYMOUS)
async def test_an_anonymous_caller_is_asked_to_sign_in(shop: Shop, case: str) -> None:
    action, inputs, _, now = ANONYMOUS[case]
    assert await everywhere(shop.nobody, action, inputs) == dict.fromkeys(DOORS, now)


@pytest.mark.parametrize("case", ANONYMOUS)
async def test_empty_answers_an_anonymous_caller_as_before(lenient: Shop, case: str) -> None:
    action, inputs, before, _ = ANONYMOUS[case]
    assert await everywhere(lenient.nobody, action, inputs) == dict.fromkeys(DOORS, before)


@pytest.mark.parametrize("missing", ["refuse", "empty"])
async def test_an_anonymous_caller_of_an_action_that_needs_one_is_asked_to_sign_in(
    tmp_path: Path, settings: Settings, fresh_process: None, missing: str
) -> None:
    async with opened(tmp_path, settings, organization_missing=missing) as shop:
        assert await everywhere(shop.nobody, "name_organization_for_anyone", {}) == dict.fromkeys(DOORS, SIGN_IN)
        assert await everywhere(shop.nobody, "name_organization", {}) == dict.fromkeys(DOORS, DENIED)


async def test_a_header_naming_another_organization_is_answered_as_before(shop: Shop) -> None:
    theirs = await shop.client.orgs.create("Theirs")
    token = {"Authorization": f"Bearer {issue_access_token(shop.ann_id)}"}
    for named in (theirs.id, UNKNOWN):
        result = await shop.client.with_headers({**token, "X-Organization": str(named)}).call("list_swatches", {}, via="rest")
        assert (result.status, result.error, result.message) == (403, "forbidden", "You are not a member of this organization")


async def test_code_that_is_not_a_call_finds_nothing_as_before(shop: Shop) -> None:
    app = app_module()
    for actor in (SYSTEM, shop.actor()):
        async with context(actor=actor, org=None):
            assert await app.Swatch.query().count() == 0
            assert await app.Swatch.query().first() is None
            with pytest.raises(PolicyDenied, match=NO_SWATCH) as denied:
                await app.Swatch(text="x").save()
            assert type(denied.value) is PolicyDenied
    for action, answer in {"count_swatches": 0, "name_organization": None}.items():  # a script running an action
        ran = await run_action(registry[action], {}, actor=shop.actor(), organization_id=None, via="internal")
        assert ran == answer


async def test_a_job_queued_with_no_organization_finds_nothing_as_before(shop: Shop) -> None:
    assert (await shop.nowhere.call("queue_count", {}, via="rest")).ok() == "queued"
    assert await run_pending() == 1
    assert app_module().COUNTED == [("user", None, 0)]


async def test_a_refused_change_is_audited_as_denied_and_a_read_is_not(shop: Shop) -> None:
    await shop.nowhere.call("create_swatch", {"text": "n"}, via="rest")
    await shop.nowhere.call("delete_palette", {"palette_id": shop.palette}, via="rest")
    await shop.nowhere.call("list_swatches", {}, via="rest")
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(via="rest").order_by("id").get()
    assert [(e.action, e.outcome, e.error, e.organization_id, e.actor_id) for e in entries] == [
        (action, "denied", "OrganizationRequired", None, str(shop.ann_id)) for action in ("create_swatch", "delete_palette")
    ]


async def test_an_anonymous_caller_asked_to_sign_in_leaves_no_audit_entry(shop: Shop) -> None:
    """As a record that is not found leaves none: anyone could otherwise fill the log."""
    result = await shop.nobody.call("delete_palette", {"palette_id": shop.palette}, via="rest")
    assert shown(result) == SIGN_IN
    async with context(actor=SYSTEM, org=None):
        assert await AuditEntry.where(via="rest").count() == 0


async def test_an_answer_cached_outside_a_call_is_not_served_to_one(shop: Shop) -> None:
    ran = await run_action(registry["count_cached"], {}, actor=shop.actor(), organization_id=None, via="internal")
    assert ran == 0
    assert shown(await shop.nowhere.call("count_cached", {}, via="rest")) == REQUIRED


async def test_a_search_on_an_external_backend_is_refused(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with opened(tmp_path, settings, search_backend="memory") as shop:
        for action in ("find_swatches", "find_across"):
            assert await everywhere(shop.nowhere, action, {}) == {via: required(via) for via in DOORS}


async def test_a_search_on_an_external_backend_is_empty_as_before_under_empty(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    async with opened(tmp_path, settings, search_backend="memory", organization_missing="empty") as shop:
        assert await everywhere(shop.nowhere, "find_swatches", {}) == dict.fromkeys(DOORS, [])


# --- GraphQL and the WebSocket ------------------------------------------------------------------------------------

RELATION: Final = "{ listHues: hues { items { name swatches { text } } } }"


def graphql_error(answer: dict[str, Any]) -> tuple[str, str]:
    (error,) = answer["errors"]
    return error["extensions"]["code"], error["message"]


async def test_a_graphql_relation_to_an_organizations_records_is_refused(shop: Shop) -> None:
    assert graphql_error(await shop.nowhere.graphql(RELATION)) == REQUIRED
    assert graphql_error(await shop.nobody.graphql(RELATION)) == SIGN_IN
    hues = (await shop.ann.graphql(RELATION))["data"]["listHues"]["items"]
    assert hues == [{"name": "red", "swatches": [{"text": "t"}]}]


async def test_a_graphql_relation_is_empty_as_before_under_empty(lenient: Shop) -> None:
    answer = await lenient.nowhere.graphql(RELATION)
    assert answer == {"data": {"listHues": {"items": [{"name": "red", "swatches": []}]}}}


async def test_the_other_fields_of_a_graphql_query_still_answer(shop: Shop) -> None:
    answer = await shop.nowhere.graphql("{ hues { items { name } } swatches { items { text } } }")
    assert answer["data"] == {"hues": {"items": [{"name": "red"}]}, "swatches": None}
    assert graphql_error(answer) == REQUIRED


SUBSCRIPTIONS: Final = {
    "created": "subscription { swatchCreated { id } }",
    "by id": "subscription { swatchUpdated(id: 1) { id } }",
    "by an unknown id": "subscription { swatchUpdated(id: 987654) { id } }",
    "deleted": "subscription { swatchDeleted(id: 1) }",
}


@pytest.mark.parametrize("case", SUBSCRIPTIONS)
async def test_a_graphql_subscription_to_an_organizations_records_is_refused(shop: Shop, case: str) -> None:
    async with shop.nowhere.subscribe(SUBSCRIPTIONS[case]) as events:
        assert graphql_error(await events.next()) == REQUIRED_ON_SOCKET


async def test_a_graphql_subscription_answers_as_before_under_empty(lenient: Shop) -> None:
    for case in ("by id", "by an unknown id", "deleted"):
        async with lenient.nowhere.subscribe(SUBSCRIPTIONS[case]) as events:
            assert graphql_error(await events.next()) == ("not_found", "Swatch not found")


@pytest.mark.parametrize("record", [1, UNKNOWN])
async def test_a_record_channel_is_refused_the_same_for_any_record(shop: Shop, record: int) -> None:
    async with shop.nowhere.websocket() as socket:
        frame = await socket.subscribe(f"swatches.{record}")
    assert (frame["error"]["code"], frame["error"]["message"]) == REQUIRED_ON_SOCKET


async def test_a_record_channel_answers_as_before_under_empty(lenient: Shop) -> None:
    async with lenient.nowhere.websocket() as socket:
        frame = await socket.subscribe("swatches.1")
    assert (frame["error"]["code"], frame["error"]["message"]) == ("not_found", "Not found")


# --- the declaration and the setting -------------------------------------------------------------------------------


def test_the_code_may_be_renamed() -> None:
    assert OrganizationRequired.code in BAST_ERROR_CODES
    assert issubclass(OrganizationRequired, PolicyDenied)


def test_refusing_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(_env_file=None).organization_missing == "refuse"  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("ORGANIZATION_MISSING", "empty")
    assert Settings(_env_file=None).organization_missing == "empty"  # pyright: ignore[reportCallIssue]


def _declare(value: Any, named: str = "authenticated") -> None:
    async def handle(self: Any, ctx: Context) -> None:
        """Nothing."""

    body = {"__module__": __name__, "__doc__": "Declared.", "policy": named, "needs_organization": value, "handle": handle}
    type("Declared", (Action,), body)


def test_a_public_action_cannot_need_an_organization(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="needs_organization: a public action runs in no organization"):
        _declare(True, "public")


@pytest.mark.parametrize("value", ["yes", 1])
def test_the_declaration_is_a_bool(fresh_process: None, value: Any) -> None:
    with pytest.raises(ConfigurationError, match="needs_organization must be True, False or None"):
        _declare(value)
