"""Acting as a user, an API key, a system actor or no one, in an organization (`as_user`, `as_api_key`,
`as_system`, `anonymous`, `in_org`), and the seed helpers (`users`, `orgs`, `api_keys`), on
tests/apps/testing_auth_app.py."""

import dataclasses

import pytest

from bast import Bast, Settings, context, system
from bast.auth.models import ApiKey, User
from bast.auth.passwords import verify_password
from bast.auth.request import API_KEY_HEADER
from bast.auth.tokens import hash_token
from bast.errors import ConfigurationError
from bast.organizations.models import Membership, Organization
from bast.testing import ALL_DOORS, TestApiKey, TestClient, Via
from bast.testing.acting import Acting, caller_headers
from bast.testing.doors import rest_routes

BARE = "tests.apps.bare"
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)


async def add_membership(user: User, org: Organization, role: str = "member") -> None:
    async with context(actor=system("seed"), org=None):
        await Membership(user_id=user.id, organization_id=org.id, role=role).save()


# --- acting through every door ---------------------------------------------------------------------


@EVERY_DOOR
async def test_as_user_is_authenticated_on_every_door(auth_client: TestClient, via: Via) -> None:
    acme = await auth_client.orgs.create("Acme")
    ada = await auth_client.users.create(email="ada@example.test", org=acme, role="admin")

    who = (await auth_client.as_user(ada).call("who_am_i", via=via)).ok()

    assert who == {"type": "user", "id": str(ada.id), "roles": ["admin"], "organization_id": acme.id}


@EVERY_DOOR
async def test_anonymous_is_refused_unauthenticated_on_every_door(auth_client: TestClient, via: Via) -> None:
    """No credentials: the `authenticated` policy refuses (Bast answers `forbidden` for it), and acting
    in an organization is `unauthenticated` (the organization step), the same through every door."""
    acme = await auth_client.orgs.create("Acme")

    assert (await auth_client.anonymous().call("who_am_i", via=via)).failed_with("forbidden")
    assert (await auth_client.anonymous().in_org(acme).call("who_am_i", via=via)).failed_with("unauthenticated")


@EVERY_DOOR
async def test_as_api_key_resolves_on_every_door(auth_client: TestClient, via: Via) -> None:
    acme = await auth_client.orgs.create("Acme")
    key = await auth_client.api_keys.create(org=acme, role="member")

    who = (await auth_client.as_api_key(key).call("who_am_i", via=via)).ok()

    assert who == {"type": "api_key", "id": str(key.model.id), "roles": ["member"], "organization_id": acme.id}


@pytest.mark.parametrize("written_via", ALL_DOORS)
async def test_the_actor_id_is_the_same_through_every_door(auth_client: TestClient, written_via: Via) -> None:
    """`memos.get` lets only the memo's owner read it, comparing the actor's id with `owner_id`: a door
    whose actor id is spelled differently (internal's included) fails it."""
    ada = await auth_client.users.create(email="ada@example.test", org="Acme")
    as_ada = auth_client.as_user(ada)
    memo = (await as_ada.call("write_memo", {"text": "hello"}, via=written_via)).ok()
    assert memo["owner_id"] == ada.id

    for via in ALL_DOORS:
        assert (await as_ada.call("get_memo", {"memo_id": memo["id"]}, via=via)).ok()["text"] == "hello", via


async def test_in_org_switches_organization_and_isolates_rows(auth_client: TestClient) -> None:
    org_a = await auth_client.orgs.create("A")
    org_b = await auth_client.orgs.create("B")
    ada = await auth_client.users.create(email="ada@example.test", org=org_a, role="owner")
    await add_membership(ada, org_b, role="member")
    in_a = auth_client.as_user(ada, org=org_a)
    in_b = in_a.in_org(org_b.id)

    memo = (await in_a.call("write_memo", {"text": "in A"})).ok()

    for via in ALL_DOORS:
        assert (await in_b.call("who_am_i", via=via)).ok()["organization_id"] == org_b.id, via
        assert (await in_b.call("who_am_i", via=via)).ok()["roles"] == ["member"], via
        assert (await in_b.call("get_memo", {"memo_id": memo["id"]}, via=via)).failed_with("not_found"), via
        assert (await in_a.call("get_memo", {"memo_id": memo["id"]}, via=via)).ok()["text"] == "in A", via


async def test_as_user_with_two_memberships_and_no_org_raises(auth_client: TestClient) -> None:
    org_a = await auth_client.orgs.create("A")
    org_b = await auth_client.orgs.create("B")
    ada = await auth_client.users.create(email="ada@example.test", org=org_a)
    await add_membership(ada, org_b)
    as_ada = auth_client.as_user(ada)

    for via in ALL_DOORS:
        with pytest.raises(ValueError, match="2 memberships") as raised:
            await as_ada.call("who_am_i", via=via)
        assert f"organizations {org_a.id}, {org_b.id}" in str(raised.value)
    with pytest.raises(ValueError, match="2 memberships"):
        await as_ada.rest.get("/anything")
    # Naming the organization settles it.
    assert (await as_ada.in_org(org_b).call("who_am_i")).ok()["organization_id"] == org_b.id


async def test_as_user_with_no_membership_raises(auth_client: TestClient) -> None:
    ada = await auth_client.users.create(email="ada@example.test", org="Acme")
    async with context(actor=system("seed"), org=None):
        membership = await Membership.where(user_id=ada.id).first()
        assert membership is not None
        await membership.delete()

    with pytest.raises(ValueError, match="no membership"):
        await auth_client.as_user(ada).call("who_am_i")


async def test_as_system_only_internal(auth_client: TestClient) -> None:
    acme = await auth_client.orgs.create("Acme")
    ops = auth_client.as_system("ops")

    who = (await ops.call("who_am_i", via="internal")).ok()
    assert who == {"type": "system", "id": "ops", "roles": ["*"], "organization_id": None}
    assert (await ops.in_org(acme).call("who_am_i", via="internal")).ok()["organization_id"] == acme.id
    for via in ("rest", "graphql", "tool"):
        with pytest.raises(ValueError, match=r"^A system actor can only call via='internal'$"):
            await ops.call("who_am_i", via=via)
    with pytest.raises(ValueError, match=r"^A system actor can only call via='internal'$"):
        ops.rest
    with pytest.raises(ValueError, match=r"^A system actor can only call via='internal'$"):
        await ops.tools()


async def test_views_do_not_share_caller(auth_client: TestClient) -> None:
    ada = await auth_client.users.create(email="ada@example.test", org="Ada's")
    bob = await auth_client.users.create(email="bob@example.test", org="Bob's")
    as_ada = auth_client.as_user(ada)
    as_bob = auth_client.as_user(bob)

    for via in ALL_DOORS:
        assert (await as_ada.call("who_am_i", via=via)).ok()["id"] == str(ada.id)
        assert (await as_bob.call("who_am_i", via=via)).ok()["id"] == str(bob.id)
        assert (await as_ada.call("who_am_i", via=via)).ok()["id"] == str(ada.id)
    memo = (await as_ada.call("write_memo", {"text": "Ada's"})).ok()
    for via in ALL_DOORS:
        assert (await as_bob.call("get_memo", {"memo_id": memo["id"]}, via=via)).failed_with("not_found"), via
        assert (await as_ada.call("get_memo", {"memo_id": memo["id"]}, via=via)).ok()["text"] == "Ada's", via
    get_memo = rest_routes(auth_client.app)["get_memo"]
    path = get_memo.path.replace("{id}", str(memo["id"]))
    assert (await as_bob.rest.request(get_memo.method, path)).status_code == 404
    assert (await as_ada.rest.request(get_memo.method, path)).status_code == 200
    # The client itself is unchanged: anonymous over HTTP, the system actor "test" inside.
    assert (await auth_client.call("who_am_i")).failed_with("forbidden")
    assert (await auth_client.call("who_am_i", via="internal")).ok()["id"] == "test"


async def test_a_header_given_on_one_request_wins_over_the_callers(auth_client: TestClient) -> None:
    ada = await auth_client.users.create(email="ada@example.test", org="Acme")
    route = rest_routes(auth_client.app)["who_am_i"]
    as_ada = auth_client.as_user(ada)

    assert (await as_ada.rest.request(route.method, route.path)).status_code == 200
    refused = await as_ada.rest.request(route.method, route.path, headers={"authorization": "Bearer not-a-token"})
    assert refused.status_code == 401
    assert refused.request.headers["Authorization"] == "Bearer not-a-token"


async def test_a_view_shares_the_running_client_and_never_runs_it(auth_client: TestClient) -> None:
    ada = await auth_client.users.create(email="ada@example.test", org="Acme")
    as_ada = auth_client.as_user(ada)

    with pytest.raises(RuntimeError, match="view"):
        async with as_ada:
            pass
    assert (await as_ada.call("who_am_i")).ok()["id"] == str(ada.id)  # still running
    with pytest.raises(AttributeError, match="never changes"):
        as_ada.base_url = "http://elsewhere"


async def test_a_view_of_a_closed_client_refuses(settings: Settings, fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=settings.model_copy(update={"database_url": None, "app_key": None}))
    client = TestClient(app)
    view = client.anonymous()

    with pytest.raises(RuntimeError, match="not running"):
        view.rest
    async with client:
        assert (await view.rest.get("/nowhere")).status_code == 404
    with pytest.raises(RuntimeError, match="not running"):
        view.rest


# --- seed helpers ----------------------------------------------------------------------------------


async def test_seeded_user_can_log_in_over_rest(auth_client: TestClient) -> None:
    ada = await auth_client.users.create(email="Ada@Example.test", name="Ada")

    assert ada.email == "ada@example.test" and ada.name == "Ada"
    assert ada.password_hash != "password-for-tests" and verify_password("password-for-tests", ada.password_hash)
    login = rest_routes(auth_client.app)["login"]
    response = await auth_client.rest.request(
        login.method, login.path, json={"email": "ada@example.test", "password": "password-for-tests"}
    )
    assert response.status_code == 200, response.text
    token = response.json()["access_token"]
    me = await auth_client.rest.request(
        rest_routes(auth_client.app)["who_am_i"].method,
        rest_routes(auth_client.app)["who_am_i"].path,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me.json()["id"] == str(ada.id)


async def test_users_create_makes_an_organization_and_membership(auth_client: TestClient) -> None:
    first = await auth_client.users.create(name="Ada")
    second = await auth_client.users.create(name="Ada", org="Acme", role="member")

    assert first.email != second.email  # a fresh address each time
    async with context(actor=system("test"), org=None):
        orgs = {org.name: org for org in await Organization.query().get()}
        assert set(orgs) == {"Ada's organization", "Acme"}
        roles = {(m.user_id, m.organization_id, m.role) for m in await Membership.query().get()}
    assert roles == {(first.id, orgs["Ada's organization"].id, "owner"), (second.id, orgs["Acme"].id, "member")}


async def test_users_create_joining_an_existing_organization_is_a_member_by_default(auth_client: TestClient) -> None:
    acme = await auth_client.orgs.create("Acme")
    founder = await auth_client.users.create(email="founder@example.test", org="Beta")  # creates the org: owner
    joiner = await auth_client.users.create(email="joiner@example.test", org=acme)
    boss = await auth_client.users.create(email="boss@example.test", org=acme, role="owner")  # asked for

    async with context(actor=system("test"), org=None):
        roles = {m.user_id: m.role for m in await Membership.query().get()}
    assert roles == {founder.id: "owner", joiner.id: "member", boss.id: "owner"}


async def test_api_keys_create_stores_only_the_hash(auth_client: TestClient) -> None:
    acme = await auth_client.orgs.create("Acme")
    key = await auth_client.api_keys.create(org=acme.id, role="admin", name="ci")

    assert isinstance(key, TestApiKey) and isinstance(key.model, ApiKey)
    assert (key.model.name, key.model.role, key.model.organization_id) == ("ci", "admin", acme.id)  # pyright: ignore[reportAttributeAccessIssue]
    assert key.model.secret_hash == hash_token(key.secret) and key.secret not in key.model.secret_hash
    with pytest.raises(dataclasses.FrozenInstanceError):
        key.secret = "x"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValueError, match="org="):
        await auth_client.api_keys.create()


async def test_no_secret_or_token_in_any_repr(auth_client: TestClient) -> None:
    """pytest prints reprs in failures, and CI keeps them: the key's secret and the user's access token stay out."""
    acme = await auth_client.orgs.create("Acme")
    key = await auth_client.api_keys.create(org=acme)
    ada = await auth_client.users.create(email="ada@example.test", org=acme)
    as_key, as_ada = auth_client.as_api_key(key), auth_client.as_user(ada)
    token = (await caller_headers(auth_client.app, Acting(kind="user", user=ada)))["Authorization"].removeprefix("Bearer ")
    sent = (await as_ada.rest.get("/nowhere")).request.headers["authorization"]

    assert sent.startswith("Bearer ")
    for shown in (repr(key), repr(Acting(kind="api_key", key=key)), repr(as_key), repr(as_key.in_org(acme))):
        assert key.secret not in shown
    for shown in (repr(Acting(kind="user", user=ada)), repr(as_ada), repr(as_ada.in_org(acme))):
        assert token not in shown and sent.removeprefix("Bearer ") not in shown
        assert ada.password_hash not in shown


async def test_api_key_view_sends_the_key_header(auth_client: TestClient) -> None:
    key = await auth_client.api_keys.create(org=await auth_client.orgs.create("Acme"))
    response = await auth_client.as_api_key(key).rest.get("/nowhere")

    assert response.request.headers[API_KEY_HEADER] == key.secret
    assert "authorization" not in response.request.headers


async def test_seed_helpers_need_the_auth_feature(client: TestClient) -> None:
    with pytest.raises(ConfigurationError, match="'auth'"):
        await client.users.create()
    with pytest.raises(ConfigurationError, match="'auth'"):
        await client.api_keys.create()
    with pytest.raises(ConfigurationError, match="'organizations'"):
        await client.orgs.create("Acme")


async def test_seed_helpers_need_the_organizations_feature(plain_auth_client: TestClient) -> None:
    with pytest.raises(ConfigurationError, match="'organizations'"):
        await plain_auth_client.orgs.create("Acme")
    with pytest.raises(ConfigurationError, match="'organizations'"):
        await plain_auth_client.users.create(org="Acme")
    with pytest.raises(ConfigurationError, match="'organizations'"):
        await plain_auth_client.api_keys.create(org=1)


async def test_roles_are_app_wide_without_organizations(plain_auth_client: TestClient) -> None:
    ada = await plain_auth_client.users.create(email="ada@example.test", roles=["admin", "editor"])
    key = await plain_auth_client.api_keys.create(role="reader")

    for via in ALL_DOORS:
        assert (await plain_auth_client.as_user(ada).call("who_am_i", via=via)).ok() == {
            "type": "user", "id": str(ada.id), "roles": ["admin", "editor"], "organization_id": None,
        }
        assert (await plain_auth_client.as_api_key(key).call("who_am_i", via=via)).ok()["roles"] == ["reader"]


async def test_app_wide_roles_are_refused_with_organizations(auth_client: TestClient) -> None:
    with pytest.raises(ConfigurationError, match="role="):
        await auth_client.users.create(roles=["admin"])


# --- exactly these headers ---------------------------------------------------------------------------


@EVERY_DOOR
async def test_with_headers_sends_a_forged_credential_through_every_door(auth_client: TestClient, via: Via) -> None:
    """A deliberately bad credential, for a test of what the doors do with one: it reaches every door
    (internal included) as it is, and each refuses it as unauthenticated."""
    acme = await auth_client.orgs.create("Acme")
    org_header = auth_client.app.settings.organization_header

    forged_token = auth_client.with_headers({"Authorization": "Bearer not-a-token", org_header: str(acme.id)})
    forged_key = auth_client.with_headers({API_KEY_HEADER: "bast_nope_nope"})

    assert (await forged_token.call("who_am_i", via=via)).failed_with("unauthenticated")
    assert (await forged_key.call("who_am_i", via=via)).failed_with("unauthenticated")


@EVERY_DOOR
async def test_with_headers_sends_nothing_else(auth_client: TestClient, via: Via) -> None:
    """The view does not add a user's or key's credentials of its own: with only an organization
    header, the caller has no credentials."""
    acme = await auth_client.orgs.create("Acme")
    only_org = auth_client.with_headers({auth_client.app.settings.organization_header: str(acme.id)})

    assert (await only_org.call("who_am_i", via=via)).failed_with("unauthenticated")


async def test_with_headers_is_a_view_that_never_changes(auth_client: TestClient) -> None:
    view = auth_client.with_headers({"X-Test": "1"})
    assert (await view._headers()) == {"X-Test": "1"}  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(AttributeError):
        view.base_url = "http://elsewhere"
    assert (await auth_client.with_headers({})._headers()) == {}  # pyright: ignore[reportPrivateUsage]
    ada = await auth_client.users.create(email="ada@example.test", org="Acme")
    assert "Authorization" in await auth_client.as_user(ada)._headers()  # pyright: ignore[reportPrivateUsage]


async def test_with_headers_is_sent_on_raw_http_too(auth_client: TestClient) -> None:
    route = rest_routes(auth_client.app)["who_am_i"]
    response = await auth_client.with_headers({"X-Test": "1"}).rest.request(route.method, route.path)
    assert response.request.headers["X-Test"] == "1"


async def test_in_org_on_a_with_headers_view_is_refused(auth_client: TestClient) -> None:
    acme = await auth_client.orgs.create("Acme")
    with pytest.raises(ConfigurationError, match="with_headers"):
        auth_client.with_headers({"X-Test": "1"}).in_org(acme)
