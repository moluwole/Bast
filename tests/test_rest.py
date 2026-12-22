"""The Bast app and its generated REST door (tests/apps/minishop.py)."""

import logging
import os
import sys
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from bast import Action, Bast, Context, Settings, _json
from bast.database import engine as bast_db
from bast.auth import User, hash_password, issue_access_token
from bast._context import context, system
from bast.errors import ConfigurationError, RateLimited
from bast.models import registry
from bast.models.query import Page

from bast.serialization import dumps, to_jsonable
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.support.log_output import log_output
from tests.support.shop_models import Customer, Order

SYSTEM = system("test")
SECRET = SecretStr("rest-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/rest.db"
    return Settings(database_url=url, app_key=overrides.pop("app_key", SECRET), **overrides)


def _fresh_import() -> None:
    """Make the next build import the test app again, inside this test's registry snapshot."""
    sys.modules.pop(APP_MODULE, None)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    _fresh_import()
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def make_member(email: str, role: str = "owner") -> tuple[int, dict[str, str]]:
    """An organization and a member of it; returns (organization id, auth headers)."""
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=email, slug=email.split("@")[0])
        await org.save()
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role=role).save()
    token = issue_access_token(user.id)
    return org.id, {"Authorization": f"Bearer {token}", "X-Organization": str(org.id)}


async def make_order(org: int, total: str = "12.50") -> int:
    async with context(actor=SYSTEM, org=org):
        customer = Customer(name="Ada", email="ada@x.io")
        await customer.save()
        order = Order(customer_id=customer.id, total=Decimal(total))
        await order.save()
        return order.id


def error(code: str, message: str, details: Any = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


# --- routes ---------------------------------------------------------------------------------------


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["content-type"] == "application/json"


async def test_without_the_cache_feature_reads_carry_no_cache_headers(client: httpx.AsyncClient) -> None:
    _, auth = await make_member("owner@shop.io")
    response = await client.get("/api/customers", headers=auth)
    assert response.status_code == 200
    assert "etag" not in response.headers
    assert "cache-control" not in response.headers


async def test_crud_routes(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")

    created = await client.post("/api/customers", json={"name": "Ada", "email": "ada@x.io"}, headers=auth)
    assert created.status_code == 201, created.text
    body = created.json()
    customer_id = body["id"]
    assert body["name"] == "Ada" and body["organization_id"] == org and body["nickname"] is None
    assert body["created_at"].endswith("Z")  # UTC, ISO-8601

    await client.post("/api/customers", json={"name": "Bob", "email": "bob@x.io"}, headers=auth)
    listed = await client.get("/api/customers", headers=auth)
    assert listed.status_code == 200
    assert [c["name"] for c in listed.json()["items"]] == ["Ada", "Bob"]
    assert listed.json()["next_cursor"] is None

    paged = await client.get("/api/customers", params={"first": "1"}, headers=auth)
    assert [c["name"] for c in paged.json()["items"]] == ["Ada"]
    cursor = paged.json()["next_cursor"]
    assert isinstance(cursor, str)
    rest = await client.get("/api/customers", params={"first": "1", "after": cursor}, headers=auth)
    assert [c["name"] for c in rest.json()["items"]] == ["Bob"]

    filtered = await client.get("/api/customers", params={"name": "Bob"}, headers=auth)
    assert [c["name"] for c in filtered.json()["items"]] == ["Bob"]

    fetched = await client.get(f"/api/customers/{customer_id}", headers=auth)
    assert fetched.status_code == 200 and fetched.json()["email"] == "ada@x.io"

    patched = await client.patch(f"/api/customers/{customer_id}", json={"nickname": "Countess"}, headers=auth)
    assert patched.status_code == 200, patched.text
    assert patched.json()["nickname"] == "Countess" and patched.json()["name"] == "Ada"
    again = await client.patch(f"/api/customers/{customer_id}", json={"customer_id": customer_id, "nickname": "X"}, headers=auth)
    assert again.status_code == 422
    assert again.json()["error"]["details"] == {"customer_id": [{"code": "given_by_url", "message": "Given by the URL"}]}

    deleted = await client.delete(f"/api/customers/{customer_id}", headers=auth)
    assert deleted.status_code == 204
    assert deleted.content == b""

    gone = await client.get(f"/api/customers/{customer_id}", headers=auth)
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "not_found"


async def test_decimal_output_and_read_only_model(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    order_id = await make_order(org, "12.5")
    listed = await client.get("/api/orders", headers=auth)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["total"] == "12.50"
    assert (await client.get(f"/api/orders/{order_id}", headers=auth)).json()["status"] == "pending"

    # Order exposes list and get only: other methods on its paths are 405, unknown paths 404.
    not_allowed = await client.post("/api/orders", json={}, headers=auth)
    assert not_allowed.status_code == 405
    assert not_allowed.json() == error("method_not_allowed", "Method not allowed")
    assert (await client.delete(f"/api/orders/{order_id}", headers=auth)).status_code == 405
    unknown = await client.get("/api/countries", headers=auth)
    assert unknown.status_code == 404
    assert unknown.json() == error("not_found", "Not found")


async def test_non_integer_id_is_not_found(client: httpx.AsyncClient) -> None:
    _, auth = await make_member("owner@shop.io")
    for bad in ("abc", "1.5", "-1", "0x10", "9" * 19):
        response = await client.get(f"/api/customers/{bad}", headers=auth)
        assert response.status_code == 404, bad
        assert response.json() == error("not_found", "Not found")


async def test_other_organizations_record_is_not_found(client: httpx.AsyncClient) -> None:
    other_org, _ = await make_member("other@shop.io")
    _, auth = await make_member("owner@shop.io")
    theirs = await make_order(other_org)
    response = await client.get(f"/api/orders/{theirs}", headers=auth)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_resource_action_route(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    order_id = await make_order(org)

    approved = await client.post(f"/api/orders/{order_id}/approve", json={"note": "fine"}, headers=auth)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved" and approved.json()["id"] == order_id

    no_body = await client.post(f"/api/orders/{order_id}/approve", headers=auth)
    assert no_body.status_code == 200

    # The URL names the record; the body may not name another one.
    smuggled = await client.post(f"/api/orders/{order_id}/approve", json={"order_id": order_id + 1}, headers=auth)
    assert smuggled.status_code == 422
    assert smuggled.json()["error"]["code"] == "validation_error"

    note = await client.post(f"/api/orders/{order_id}/create-note", json={"text": "hi"}, headers=auth)
    assert note.status_code == 200 and note.json() == "hi"

    async with context(actor=SYSTEM, org=org):
        customer = await Customer.where(name="Ada").first()
        assert customer is not None
    checkout = await client.post(f"/api/customers/{customer.id}/checkout", json={"total": "3.10"}, headers=auth)
    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["total"] == "3.10"


async def test_resource_action_policy_denied(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("viewer@shop.io", role="viewer")
    order_id = await make_order(org)
    denied = await client.post(f"/api/orders/{order_id}/approve", json={}, headers=auth)
    assert denied.status_code == 403
    assert denied.json() == error("forbidden", "You are not allowed to do this")


async def test_standalone_action_route(client: httpx.AsyncClient) -> None:
    ping = await client.post("/api/ping", json={"message": "hello"})
    assert ping.status_code == 200
    assert ping.json() == {"reply": "hello", "organization_id": None, "actor": "anonymous"}

    org, auth = await make_member("owner@shop.io")
    await make_order(org)
    counted = await client.post("/api/count-orders", headers=auth)
    assert counted.status_code == 200 and counted.json() == 1


async def test_public_action_ignores_org_header(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    # Anonymous with an organization header: a public action still runs, in no organization.
    anon = await client.post("/api/ping", json={}, headers={"X-Organization": str(org)})
    assert anon.status_code == 200 and anon.json()["organization_id"] is None
    # Signed in: the user is resolved, the organization is not.
    signed = await client.post("/api/ping", json={}, headers=auth)
    assert signed.json() == {"reply": "pong", "organization_id": None, "actor": "user"}
    # Bad credentials are still refused on a public action.
    bad = await client.post("/api/ping", json={}, headers={"Authorization": "Bearer nope"})
    assert bad.status_code == 401


async def test_auth_path_actions(client: httpx.AsyncClient) -> None:
    await make_member("owner@shop.io")
    login = await client.post(
        "/api/auth/login",
        json={"email": "owner@shop.io", "password": "correct horse battery"},
        headers={"X-Organization": "999"},
    )
    assert login.status_code == 200, login.text
    assert set(login.json()) >= {"access_token", "refresh_token"}
    wrong = await client.post("/api/auth/login", json={"email": "owner@shop.io", "password": "wrong password!"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "unauthenticated"


# --- errors ---------------------------------------------------------------------------------------


async def test_error_format_unauthenticated_and_validation(client: httpx.AsyncClient) -> None:
    bad_token = await client.get("/api/customers", headers={"Authorization": "Bearer not-a-token"})
    assert bad_token.status_code == 401
    assert bad_token.json() == error("unauthenticated", "Invalid or expired access token")

    anonymous = await client.get("/api/customers")
    assert anonymous.status_code == 403
    assert anonymous.json()["error"]["code"] == "forbidden"

    _, auth = await make_member("owner@shop.io")
    missing = await client.post("/api/customers", json={"name": "Ada"}, headers=auth)
    assert missing.status_code == 422
    body = missing.json()["error"]
    assert body["code"] == "validation_error" and body["message"] == "Invalid input"
    assert list(body["details"]) == ["email"]

    unknown_field = await client.post("/api/customers", json={"name": "A", "email": "a@x", "x": 1}, headers=auth)
    assert unknown_field.status_code == 422

    for raw in (b"{not json", b"[1, 2]", b'"text"', b"null"):
        response = await client.post(
            "/api/customers", content=raw, headers={**auth, "Content-Type": "application/json"}
        )
        assert response.status_code == 422, raw
        assert response.json()["error"]["code"] == "validation_error"

    repeated = await client.get("/api/customers?name=a&name=b", headers=auth)
    assert repeated.status_code == 422
    assert repeated.json()["error"]["details"] == {"name": [{"code": "sent_more_than_once", "message": "Sent more than once"}]}
    secret = await client.get("/api/customers?owner%40tenant.example=a&owner%40tenant.example=b", headers=auth)
    assert secret.status_code == 422  # a key the caller chose is named only when it is a name (17tnw2bu3tv)
    assert "owner@tenant.example" not in secret.text
    assert secret.json()["error"]["message"] == "A query parameter was sent more than once"
    assert secret.json()["error"]["details"] == {"__root__": [{"code": "sent_more_than_once", "message": "Sent more than once"}]}
    unknown_param = await client.get("/api/customers", params={"colour": "red"}, headers=auth)
    assert unknown_param.status_code == 422
    bad_page = await client.get("/api/customers", params={"first": "many"}, headers=auth)
    assert bad_page.status_code == 422


async def test_duplicate_org_header_is_rejected(client: httpx.AsyncClient) -> None:
    org, auth = await make_member("owner@shop.io")
    headers = [("Authorization", auth["Authorization"]), ("X-Organization", str(org)), ("x-organization", str(org))]
    response = await client.get("/api/customers", headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_unhandled_exception_is_500_without_traceback_in_body(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="bast.rest"):
        response = await client.post("/api/explode", json={})
    assert response.status_code == 500
    assert response.json() == error("internal_error", "Internal server error")
    assert "secret-detail" not in response.text and "Traceback" not in response.text
    logged = [r for r in caplog.records if r.name == "bast.rest"]
    assert logged and logged[0].exc_info is not None
    assert "secret-detail-1234" in str(logged[0].exc_info[1])


# --- building the app -----------------------------------------------------------------------------


def test_missing_policy_fails_app_build(tmp_path: Path) -> None:
    _fresh_import()

    class Unguarded(Action):
        """Do something nobody wrote a policy for."""

        policy = "nobody.wrote.this"

        async def handle(self, ctx: Context) -> None:
            return None

    with pytest.raises(ConfigurationError, match="nobody.wrote.this"):
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))


def test_missing_crud_policy_fails_app_build(tmp_path: Path) -> None:
    # Building without the test app: the exposed shop models still get CRUD, whose policies are missing.
    with pytest.raises(ConfigurationError, match=r"customers\.create.*orders\.list"):
        Bast(modules=[], features=ALL_FEATURES, settings=_settings(tmp_path))


def test_route_collision_fails_app_build(tmp_path: Path) -> None:
    _fresh_import()

    class Customers(Action):
        """Clash with the generated create route."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            return None

    with pytest.raises(ConfigurationError, match="POST /api/customers"):
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))


def test_short_secret_key_fails_app_build(tmp_path: Path) -> None:
    _fresh_import()
    with pytest.raises(ConfigurationError, match="32 bytes"):
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path, app_key=SecretStr("too-short")))


def test_app_exposes_its_specs(tmp_path: Path) -> None:
    _fresh_import()
    built = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path))
    names = {spec.name for spec in built.specs}
    assert {"list_customers", "get_order", "approve_order", "ping", "login"} <= names
    assert "create_order" not in names
    bast_db.reset()


# --- serialization --------------------------------------------------------------------------------


class _Payload(BaseModel):
    when: datetime
    amount: Decimal


def test_to_jsonable() -> None:
    aware = datetime(2026, 12, 3, 10, 30, tzinfo=timezone(timedelta(hours=1)))
    assert to_jsonable(aware) == "2026-12-03T10:30:00+01:00"
    assert to_jsonable(datetime(2026, 12, 3, 10, 30)) == "2026-12-03T10:30:00Z"  # naive: UTC
    assert to_jsonable(datetime(2026, 12, 3, tzinfo=UTC)) == "2026-12-03T00:00:00Z"
    assert to_jsonable(date(2026, 12, 3)) == "2026-12-03"
    assert to_jsonable(Decimal("1.50")) == "1.50"
    assert to_jsonable({"a": [Decimal("1"), (2, None)], "b": True}) == {"a": ["1", [2, None]], "b": True}
    assert to_jsonable(Page(items=[], next_cursor="abc")) == {"items": [], "next_cursor": "abc"}
    dumped = to_jsonable(_Payload(when=datetime(2026, 1, 1, tzinfo=UTC), amount=Decimal("2")))
    assert dumped == {"when": "2026-01-01T00:00:00Z", "amount": "2"}
    with pytest.raises(TypeError):
        to_jsonable(object())
    with pytest.raises(TypeError):
        to_jsonable({1: "non-string key"})


async def test_dumps_writes_the_bytes_to_jsonable_would(app: Bast) -> None:
    """The REST door writes a record or a page of records straight to JSON (one validation, one
    dump); the bytes are those of `_json.dumps(to_jsonable(...))`: Decimal as a string, UTC as
    `Z`, nulls, non-ASCII text, hidden fields left out."""
    async with context(actor=SYSTEM, org=None):
        organization = Organization(name="Ünïcode Ltd", slug="unicode")
        await organization.save()
        user = User(email="u@x.io", password_hash=hash_password("secret-password"), name="U")
        await user.save()
    async with context(actor=SYSTEM, org=organization.id):
        ada = Customer(name="Ada “Countess” Lovelace", email="ada@x.io")
        bob = Customer(name="Bob", email="bob@x.io", nickname="b")
        await ada.save()
        await bob.save()
        order = Order(customer=ada, total=Decimal("12.5"))
        await order.save()
        customers = await Customer.query().order_by("id").get()
        page = await Customer.query().paginate(first=1)
        values: list[object] = [
            ada,
            order,
            page,
            Page(items=customers, next_cursor=None),
            Page(items=[], next_cursor="abc"),
            Page(items=[ada, order], next_cursor=None),  # two models: item by item
            user,
            {"plain": [Decimal("1.50"), None]},
        ]
        for value in values:
            assert dumps(value) == _json.dumps(to_jsonable(value)), value
        assert b"password" not in dumps(user)


def test_page_built_by_hand_is_written_item_by_item() -> None:
    """A `Page` of plain values (not records) is written as before: item by item."""
    page = Page(items=[{"a": Decimal("1.50")}, {"b": None}], next_cursor="c")  # pyright: ignore[reportArgumentType]
    expected = {"items": [{"a": "1.50"}, {"b": None}], "next_cursor": "c"}
    assert to_jsonable(page) == expected
    assert dumps(page) == _json.dumps(expected)


async def test_returned_user_never_includes_its_password_hash(client: httpx.AsyncClient) -> None:
    """I-4: an action returning a built-in auth model serves no hidden field."""
    _, headers = await make_member("me@x.io")
    response = await client.post("/api/me", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["email"] == "me@x.io"
    assert "password_hash" not in body and "argon2" not in response.text


async def test_crud_create_and_update_enforce_max_length(client: httpx.AsyncClient) -> None:
    """`field(max_length=...)` bounds the generated create and update input, not only the column:
    one character over is a 422 validation_error on both, and exactly the limit is accepted."""
    _, auth = await make_member("owner@shop.io")
    too_long, at_limit = "x" * 201, "x" * 200

    refused = await client.post("/api/customers", json={"name": too_long, "email": "a@x.io"}, headers=auth)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "validation_error"
    assert list(refused.json()["error"]["details"]) == ["name"]

    created = await client.post("/api/customers", json={"name": at_limit, "email": "a@x.io"}, headers=auth)
    assert created.status_code == 201, created.text
    customer_id = created.json()["id"]

    patched = await client.patch(f"/api/customers/{customer_id}", json={"name": too_long}, headers=auth)
    assert patched.status_code == 422, patched.text
    assert patched.json()["error"]["code"] == "validation_error"
    assert list(patched.json()["error"]["details"]) == ["name"]

    unchanged = await client.get(f"/api/customers/{customer_id}", headers=auth)
    assert unchanged.json()["name"] == at_limit


async def test_rate_limited_is_a_429_with_retry_after(app: Bast) -> None:
    """Any retryable refusal (an int `retry_after`) tells the client when to come back, not only Busy."""

    class Throttled(Action):
        """Refuse as the limiter would."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            raise RateLimited(7)

    assert RateLimited(0).retry_after == 1
    rebuilt = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=app.settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rebuilt), base_url="http://test") as c:
        response = await c.post("/api/throttled", json={})
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "7"
    assert response.json() == {
        "error": {"code": "rate_limited", "message": "Too many requests", "details": {"retry_after": 7}}
    }
    await rebuilt.database.engine.dispose()


async def test_an_unhandled_action_error_is_logged_without_its_message(client: httpx.AsyncClient) -> None:
    """LOG_EXCEPTION_MESSAGES is off by default: the class and the raising frame are logged, the message is not."""
    with log_output() as out:
        response = await client.post("/api/explode", json={})
    assert response.status_code == 500
    out.assert_withheld("secret-detail-1234", "RuntimeError", 'minishop.py", line')
