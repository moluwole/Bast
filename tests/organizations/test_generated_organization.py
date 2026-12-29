"""The generated create and update of a global model whose rows belong to an organization (17tnw2bwxpk): the organization
is the call's, on every door, as for a tenant model, and is not something a client sends
(tests/apps/generated_organization.py, tests/apps/generated_at_import.py)."""

import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import graphql
import pytest

from bast import Settings, run_action
from bast._context import context, system
from bast.actions import registry
from bast.errors import PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registered once, outside any `fresh_process`
from bast.testing import ALL_DOORS, TestClient, Via
from tests.support.public_ids import http_client, make_member, public_shop
from tests.testing.conftest import built_app

MODULE = "tests.apps.generated_organization"
AT_IMPORT = "tests.apps.generated_at_import"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime", "audit", "mail")
SYSTEM = system("test")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
DOORS_OUTSIDE = pytest.mark.parametrize("via", [via for via in ALL_DOORS if via != "internal"])
COLUMNS = {"depot": "home_id", "permit": "organization_id", "locker": "organization_id"}
EVERY_MODEL = pytest.mark.parametrize("name", COLUMNS)


@dataclass
class Town:
    """`ann` owns the organization `mine` and is no member of `theirs`; `nowhere` is `ann` naming no organization."""

    client: TestClient
    ann: TestClient
    nowhere: TestClient
    mine: int
    theirs: int


def model(name: str) -> Any:
    return getattr(sys.modules[MODULE], name.title())


async def rows(name: str) -> list[Any]:
    async with context(actor=SYSTEM, org=None):
        return await model(name).query().order_by("id").get()


async def stored(name: str, organization_id: int, **values: Any) -> Any:
    """A row of `organization_id`, saved by the app's own code."""
    row = model(name)(title="old", **{COLUMNS.get(name, "seller_id"): organization_id}, **values)
    async with context(actor=SYSTEM, org=None):
        await row.save()
    return row


def named(name: str, row: Any) -> Any:
    """The id a client names `row` by."""
    return str(row.uid) if name == "permit" else row.id


async def refusal(client: TestClient, action: str, sent: dict[str, Any], via: Via) -> tuple[Any, ...]:
    """What `sent` is refused with; the GraphQL client writes its document from the schema, so there an input the
    schema does not have is refused before it is sent."""
    if via == "graphql":
        with pytest.raises(ValueError, match="has no GraphQL argument for the input"):
            await client.call(action, sent, via=via)
        return ()
    refused = await client.call(action, sent, via=via)
    assert refused.error is not None, refused
    return refused.status, refused.error


@asynccontextmanager
async def running(module: str, tmp_path: Path, settings: Settings) -> AsyncGenerator[Town]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(module, FEATURES, tmp_path, configured) as built, TestClient(built) as client:
        mine, theirs = await client.orgs.create("Acme"), await client.orgs.create("Beta")
        ann = client.as_user(await client.users.create(org=mine, role="owner"), org=mine)
        token = {key: value for key, value in (await ann._headers()).items() if key.lower() == "authorization"}  # pyright: ignore[reportPrivateUsage]
        yield Town(client, ann, client.with_headers(token), mine.id, theirs.id)


@pytest.fixture
async def town(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Town]:
    async with running(MODULE, tmp_path, settings) as built:
        yield built


# --- create ------------------------------------------------------------------------------------------


@EVERY_DOOR
@EVERY_MODEL
async def test_a_created_row_is_of_the_calls_organization(town: Town, via: Via, name: str) -> None:
    answer = (await town.ann.call(f"create_{name}", {"title": "new"}, via=via)).ok()
    assert answer[COLUMNS[name]] == town.mine
    assert [(row.title, getattr(row, COLUMNS[name])) for row in await rows(name)] == [("new", town.mine)]


@EVERY_DOOR
@EVERY_MODEL
@pytest.mark.parametrize("whose", ["mine", "theirs"])
async def test_create_takes_no_organization_from_the_client(town: Town, via: Via, name: str, whose: str) -> None:
    sent = {"title": "new", COLUMNS[name]: getattr(town, whose)}
    unknown = {"title": "new", "no_such_field": 1}
    assert await refusal(town.ann, f"create_{name}", sent, via) == await refusal(town.ann, f"create_{name}", unknown, via)
    assert await rows(name) == []


@DOORS_OUTSIDE
@EVERY_MODEL
async def test_create_with_no_organization_is_refused_as_a_tenant_models_is(town: Town, via: Via, name: str) -> None:
    refused = await town.nowhere.call(f"create_{name}", {"title": "new"}, via=via)
    tenant = await town.nowhere.call("create_memo", {"title": "new"}, via=via)
    assert refused.error == "organization_required"
    assert (refused.status, refused.error, refused.message) == (tenant.status, tenant.error, tenant.message)
    assert await rows(name) == []


@DOORS_OUTSIDE
async def test_a_signed_out_create_is_refused_as_a_tenant_models_is(town: Town, via: Via) -> None:
    refused = await town.client.anonymous().call("create_depot", {"title": "new"}, via=via)
    tenant = await town.client.anonymous().call("create_memo", {"title": "new"}, via=via)
    assert refused.error == "unauthenticated"
    assert (refused.status, refused.error, refused.message) == (tenant.status, tenant.error, tenant.message)
    assert await rows("depot") == []


async def test_a_script_with_no_organization_cannot_run_create(town: Town) -> None:
    with pytest.raises(PolicyDenied, match="A Depot belongs to an organization, and this context has none"):
        await run_action(registry["create_depot"], {"title": "new"}, actor=SYSTEM, organization_id=None, via="internal")
    assert await rows("depot") == []


async def test_an_api_key_creates_in_its_own_organization(town: Town) -> None:
    key = await town.client.api_keys.create(org=town.theirs)
    (await town.client.as_api_key(key).call("create_depot", {"title": "new"})).ok()
    assert [row.home_id for row in await rows("depot")] == [town.theirs]


async def test_with_public_ids_the_row_is_of_the_calls_organization_and_shows_its_public_id(tmp_path: Path, fresh_process: None) -> None:
    async with public_shop(
        tmp_path, FEATURES, module=MODULE, realtime_broker="memory", rate_limit_store="memory"
    ) as built, http_client(built) as http:
        member, other = await make_member("ann@x.io"), await make_member("bob@x.io")
        made = await http.post("/api/depots", json={"title": "new"}, headers=member.headers)
        assert (made.status_code, made.json()["home_id"]) == (201, member.org_uid), made.text
        sent = {"title": "new", "home_id": other.org_uid}
        assert (await http.post("/api/depots", json=sent, headers=member.headers)).status_code == 422
        assert [row.home_id for row in await rows("depot")] == [member.org.id]


# --- update ------------------------------------------------------------------------------------------


@EVERY_DOOR
@EVERY_MODEL
@pytest.mark.parametrize("whose", ["mine", "theirs"])
async def test_update_takes_no_organization_from_the_client(town: Town, via: Via, name: str, whose: str) -> None:
    row = await stored(name, town.mine)
    target = {f"{name}_id": named(name, row), "title": "new"}
    sent, unknown = {**target, COLUMNS[name]: getattr(town, whose)}, {**target, "no_such_field": 1}
    assert await refusal(town.ann, f"update_{name}", sent, via) == await refusal(town.ann, f"update_{name}", unknown, via)
    assert [(each.title, getattr(each, COLUMNS[name])) for each in await rows(name)] == [("old", town.mine)]


@EVERY_DOOR
@EVERY_MODEL
async def test_update_keeps_the_rows_organization(town: Town, via: Via, name: str) -> None:
    row = await stored(name, town.mine)
    answer = (await town.ann.call(f"update_{name}", {f"{name}_id": named(name, row), "title": "new"}, via=via)).ok()
    assert (answer["title"], answer[COLUMNS[name]]) == ("new", town.mine)


# --- what stays --------------------------------------------------------------------------------------


@EVERY_DOOR
async def test_a_second_organization_is_still_the_clients_to_send(town: Town, via: Via) -> None:
    answer = (await town.ann.call("create_trade", {"title": "new", "buyer_id": town.theirs}, via=via)).ok()
    assert (answer["seller_id"], answer["buyer_id"]) == (town.mine, town.theirs)
    changed = {"trade_id": answer["id"], "buyer_id": town.mine}
    assert (await town.ann.call("update_trade", changed, via=via)).ok()["buyer_id"] == town.mine


@EVERY_DOOR
async def test_the_list_filter_keeps_the_column(town: Town, via: Via) -> None:
    row = await stored("depot", town.mine)
    page = (await town.ann.call("list_depots", {"home_id": town.mine}, via=via)).ok()
    assert [item["id"] for item in page["items"]] == [row.id]


async def test_the_apps_own_code_still_sets_any_organization(town: Town) -> None:
    row = await stored("depot", town.theirs)
    async with context(actor=SYSTEM, org=town.mine):
        row.home_id = town.mine
        await row.save()
    assert [each.home_id for each in await rows("depot")] == [town.mine]


# --- the schemas -------------------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize(
    ("name", "column", "shown"), [("depot", "home_id", "homeId"), ("permit", "organization_id", "organizationId")]
)
async def test_no_schema_offers_the_column_as_an_input(town: Town, operation: str, name: str, column: str, shown: str) -> None:
    action = f"{operation}_{name}"
    tool = next(each for each in await town.ann.tools() if each["name"] == action)
    assert "title" in tool["inputSchema"]["properties"] and column not in tool["inputSchema"]["properties"]
    mutations = graphql.build_schema(town.client.app.graphql_schema.as_str()).mutation_type
    assert mutations is not None
    mutation = mutations.fields[f"{operation}{name.title()}"]
    answered = cast("Any", graphql.get_named_type(mutation.type))
    assert "title" in mutation.args and shown not in mutation.args
    assert shown in answered.fields


@pytest.mark.parametrize("partial", [False, True])
async def test_the_models_own_input_model_leaves_the_column_out(town: Town, partial: bool) -> None:
    assert list(model("depot").input_model(partial=partial).model_fields) == ["title"]
    assert list(model("trade").input_model(partial=partial).model_fields) == ["title", "buyer_id"]
    assert "home_id" in model("depot").output_model().model_fields


# --- before the features are known, and with one off -------------------------------------------------


@pytest.fixture
async def early(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Town]:
    """tests/apps/generated_at_import.py, with the callers of `town`."""
    async with running(AT_IMPORT, tmp_path, settings) as built:
        yield built


async def saved(name: str) -> list[Any]:
    async with context(actor=SYSTEM, org=None):
        return await getattr(sys.modules[AT_IMPORT], name).query().order_by("id").get()


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    ("name", "inputs"),
    [
        ("Crate", ["title"]),
        ("Dock", ["title"]),
        ("Quay", ["title", "operator_id"]),
        ("Berth", ["title", "operator_id"]),
        ("Lease", ["title", "broker_id"]),
        ("Referral", ["title", "partner_id"]),
    ],
)
async def test_an_input_model_built_while_the_app_is_imported_leaves_the_column_out(
    early: Town, name: str, inputs: list[str], partial: bool
) -> None:
    module = sys.modules[AT_IMPORT]
    assert list(module.EARLY[name, partial].model_fields) == inputs
    assert list(getattr(module, name).input_model(partial=partial).model_fields) == inputs


@EVERY_DOOR
async def test_an_action_that_takes_that_input_model_takes_no_organization(early: Town, via: Via) -> None:
    named, unknown = ({"crate": {"title": "new", key: early.theirs}} for key in ("organization_id", "no_such_field"))
    if via == "graphql":
        assert (await early.ann.call("store_crate", named, via=via)).error is not None
    else:
        assert await refusal(early.ann, "store_crate", named, via) == await refusal(early.ann, "store_crate", unknown, via)
    assert await saved("Crate") == []
    (await early.ann.call("store_crate", {"crate": {"title": "new"}}, via=via)).ok()
    assert [row.organization_id for row in await saved("Crate")] == [early.mine]


async def test_a_belongs_to_that_does_not_exist_holds_no_row(early: Town) -> None:
    made = (await early.ann.call("create_bay", {"title": "new"})).ok()
    assert (await early.ann.call("get_bay", {"bay_id": made["id"]})).ok()["title"] == "new"


async def test_the_first_organization_that_exists_is_the_rows(early: Town) -> None:
    assert (await early.ann.call("create_dock", {"title": "new", "operator_id": early.theirs})).error is not None
    assert (await early.ann.call("create_dock", {"title": "new"})).ok()["operator_id"] == early.mine


async def test_organization_id_is_the_owner_before_any_relation(early: Town) -> None:
    made = (await early.ann.call("create_lease", {"title": "new", "broker_id": early.theirs})).ok()
    assert (made["organization_id"], made["broker_id"]) == (early.mine, early.theirs)


async def test_a_column_kept_without_its_relation_is_still_the_rows_organization(early: Town) -> None:
    assert (await early.ann.call("create_pier", {"title": "new", "home_id": early.theirs})).error is not None
    assert (await early.ann.call("create_pier", {"title": "new"})).ok()["home_id"] == early.mine


@DOORS_OUTSIDE
async def test_a_missing_organization_is_said_before_the_policy_is_asked(early: Town, via: Via) -> None:
    refused = await early.nowhere.call("create_vault", {"title": "new"}, via=via)
    tenant = await early.nowhere.call("create_chest", {"title": "new"}, via=via)
    assert refused.error == "organization_required"
    assert (refused.status, refused.error, refused.message) == (tenant.status, tenant.error, tenant.message)


# --- without organizations ---------------------------------------------------------------------------


@EVERY_DOOR
async def test_without_organizations_the_column_is_a_field_like_any_other(
    tmp_path: Path, settings: Settings, fresh_process: None, via: Via
) -> None:
    module = "tests.apps.generated_without_organizations"
    async with built_app(module, ("database", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as client:
        made = (await client.call("create_parcel", {"title": "p", "organization_id": 7}, via=via)).ok()
        assert made["organization_id"] == 7
        moved = await client.call("update_parcel", {"parcel_id": made["id"], "organization_id": 8}, via=via)
        assert moved.ok()["organization_id"] == 8


async def test_without_organizations_only_an_input_model_built_early_leaves_the_column_out(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    """Before `Bast(...)` knows the features the column is always left out, whatever the import order."""
    name = "tests.apps.generated_without_organizations"
    async with built_app(name, ("database",), tmp_path, settings):
        module = sys.modules[name]
        early, later = (module.EarlyInput, module.EarlyPatch), [module.Parcel.input_model(partial=partial) for partial in (False, True)]
        assert [list(each.model_fields) for each in early] == [["title"], ["title"]]
        assert [list(each.model_fields) for each in later] == [["title", "organization_id"], ["title", "organization_id"]]
