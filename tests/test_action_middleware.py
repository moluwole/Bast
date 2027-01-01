"""Action-layer middleware: async functions run around each action a door runs (each REST request, each
GraphQL root field, each MCP tool call), after the caller is resolved and before the pipeline."""

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import ActionCall, Bast, BastError, ConfigurationError, PolicyDenied, Settings
from bast import actions
from bast import app as bast_app
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password, issue_access_token
from bast.database import engine as bast_db
from bast.hooks import Hooks, get_hooks
from bast.middleware import ActionMiddleware, CallNext, run_chain
from bast.models import registry
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from tests.support.shop_models import Customer

SYSTEM = system("test")
SECRET = SecretStr("action-middleware-tests-secret-key-at-least-32-bytes")
APP_MODULE = "tests.apps.minishop"
NEW_CUSTOMER = {"name": "Ada", "email": "ada@x.io"}

calls: list[ActionCall] = []
"""Every call `record` saw, in order."""
entered: list[str] = []
"""The name of each `tagged` middleware a call passed through, in the order it entered them."""


async def record(call: ActionCall, call_next: CallNext) -> Any:
    calls.append(call)
    return await call_next()


def tagged(name: str) -> ActionMiddleware:
    async def tag(call: ActionCall, call_next: CallNext) -> Any:
        entered.append(name)
        return await call_next()

    return tag


@pytest.fixture(autouse=True)
def _cleared() -> Iterator[None]:
    calls.clear()
    entered.clear()
    yield
    calls.clear()
    entered.clear()


def _settings(tmp_path: Path) -> Settings:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/action_middleware.db"
    return Settings(database_url=url, app_key=SECRET)


@pytest.fixture
def build(tmp_path: Path) -> Iterator[Any]:
    """Builds the minishop (every feature) with the given action middleware; its tables made and dropped."""
    built: list[Bast] = []

    def make(*entries: object, **kwargs: Any) -> Bast:
        sys.modules.pop(APP_MODULE, None)
        app = Bast(
            modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path), action_middleware=entries, **kwargs
        )
        built.append(app)
        return app

    yield make
    bast_db.reset()


@pytest.fixture
async def shop(build: Any) -> AsyncIterator[Any]:
    """`shop(*entries)`: the built app with its tables created, and a client for it."""
    apps: list[Bast] = []

    async def make(*entries: object) -> tuple[Bast, httpx.AsyncClient]:
        app: Bast = build(*entries)
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        apps.append(app)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return app, client

    clients: list[httpx.AsyncClient] = []
    try:
        yield make
    finally:
        for client in clients:
            await client.aclose()
        for app in apps:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()


async def make_member(email: str = "owner@shop.io") -> tuple[int, int, dict[str, str]]:
    """An organization and its owner; (user id, organization id, auth headers)."""
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=email, slug=email.split("@")[0])
        await org.save()
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Member")
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role="owner").save()
    token = issue_access_token(user.id)
    return user.id, org.id, {"Authorization": f"Bearer {token}", "X-Organization": str(org.id)}


async def customers(org: int) -> list[Customer]:
    async with context(actor=SYSTEM, org=org):
        return await Customer.query().get()


async def audited() -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        found = await AuditEntry.query().order_by("id").get()
    return [entry for entry in found if entry.action != "context"]


# --- what a middleware sees -------------------------------------------------------------------------


async def test_sees_the_call(shop: Any) -> None:
    _, client = await shop(record)
    user_id, org, auth = await make_member()
    response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 201, response.text
    [call] = calls
    assert call.action == "create_customer"
    assert call.via == "rest"
    assert call.actor.id == str(user_id)
    assert call.organization_id == org
    assert call.headers["authorization"] == auth["Authorization"]
    assert call.client == "127.0.0.1"
    assert call.input == NEW_CUSTOMER
    with pytest.raises(TypeError):
        call.input["x"] = 1  # type: ignore[index]  # pyright: ignore[reportIndexIssue]


def test_repr_hides_headers_and_input() -> None:
    call = ActionCall(
        action="create_customer",
        via="rest",
        actor=SYSTEM,
        organization_id=None,
        headers=MappingProxyType({"authorization": "Bearer tok-SECRET-123"}),
        client=None,
        client_address=None,
        input=MappingProxyType({"password": "hunter2-SECRET"}),
    )
    shown = repr(call)
    assert "create_customer" in shown
    assert "tok-SECRET-123" not in shown and "hunter2-SECRET" not in shown


async def test_first_listed_is_outermost(shop: Any) -> None:
    _, client = await shop(tagged("a"), tagged("b"))
    _, _, auth = await make_member()
    assert (await client.get("/api/customers", headers=auth)).status_code == 200
    assert entered == ["a", "b"]


async def test_feature_action_middleware_is_outside_the_apps(shop: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    feature = tagged("feature")
    install = bast_app.install_modules

    def installing(features: frozenset[str], app: Bast) -> Hooks:
        hooks = install(features, app)
        hooks.action_middleware = (*hooks.action_middleware, feature)
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)
    app_entry = tagged("app")
    _, client = await shop(app_entry)
    _, _, auth = await make_member()
    assert (await client.get("/api/customers", headers=auth)).status_code == 200
    assert entered == ["feature", "app"]
    assert get_hooks().action_middleware == (feature, app_entry)


async def test_graphql_runs_per_root_field(shop: Any) -> None:
    _, client = await shop(record)
    _, org, auth = await make_member()
    response = await client.post("/graphql", json={"query": "{ customers { items { id } } orders { items { id } } }"}, headers=auth)
    assert response.status_code == 200 and "errors" not in response.json(), response.text
    assert sorted(call.action for call in calls) == ["list_customers", "list_orders"]
    assert {call.via for call in calls} == {"graphql"}
    assert {call.organization_id for call in calls} == {org}
    assert {call.client for call in calls} == {"127.0.0.1"}


# --- refusing, and errors ---------------------------------------------------------------------------


async def test_refusal_is_answered_and_not_audited(shop: Any) -> None:
    async def refuse(call: ActionCall, call_next: CallNext) -> Any:
        raise PolicyDenied("no")

    _, client = await shop(refuse)
    _, org, auth = await make_member()
    response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 403
    assert response.json() == {"error": {"code": "forbidden", "message": "no", "details": None}}
    assert await audited() == []
    assert await customers(org) == []


async def test_refusal_over_graphql_is_forbidden(shop: Any) -> None:
    async def refuse(call: ActionCall, call_next: CallNext) -> Any:
        raise PolicyDenied("no")

    _, client = await shop(refuse)
    _, _, auth = await make_member()
    response = await client.post("/graphql", json={"query": "{ customers { items { id } } }"}, headers=auth)
    assert response.status_code == 200, response.text
    [found] = response.json()["errors"]
    assert found["extensions"] == {"code": "forbidden"}


async def test_pipeline_errors_pass_through(shop: Any) -> None:
    seen: list[str] = []

    async def observe(call: ActionCall, call_next: CallNext) -> Any:
        try:
            return await call_next()
        except BastError as exc:
            seen.append(type(exc).__name__)
            raise

    _, client = await shop(observe)
    _, _, auth = await make_member()
    response = await client.get("/api/customers/999", headers=auth)
    assert response.status_code == 404
    assert seen == ["NotFound"]


# --- misuse -----------------------------------------------------------------------------------------


async def test_second_call_next_is_refused_before_rerun(shop: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The second call_next() raises before the action runs again; that error escapes the middleware after
    the action succeeded, so it is logged and the action's committed result answered."""

    async def twice(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        return await call_next()

    _, client = await shop(twice)
    _, org, auth = await make_member()
    with caplog.at_level(logging.ERROR):
        response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Ada"
    assert len(await customers(org)) == 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("twice" in r.getMessage() for r in errors), [r.getMessage() for r in errors]


async def test_error_after_success_answers_the_result(shop: Any, caplog: pytest.LogCaptureFixture) -> None:
    async def refuse_late(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        raise PolicyDenied("too late")

    _, client = await shop(refuse_late)
    user_id, org, auth = await make_member()
    with caplog.at_level(logging.ERROR):
        response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Ada"
    assert len(await customers(org)) == 1
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(
        "refuse_late" in m and "create_customer" in m and "user" in m and str(user_id) in m for m in errors
    ), errors


async def test_late_refusal_on_read_is_answered(shop: Any, caplog: pytest.LogCaptureFixture) -> None:
    """On a read (`mutates = False`) nothing was committed, so a refusal raised after call_next() fails
    closed: it is answered as the refusal."""

    async def refuse_late(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        raise PolicyDenied("too late")

    _, client = await shop(refuse_late)
    _, _, auth = await make_member()
    response = await client.get("/api/customers", headers=auth)
    assert response.status_code == 403, response.text
    assert response.json() == {"error": {"code": "forbidden", "message": "too late", "details": None}}


async def test_late_unexpected_error_on_read_answers_the_result(shop: Any, caplog: pytest.LogCaptureFixture) -> None:
    async def break_late(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        raise RuntimeError("log sink down")

    _, client = await shop(break_late)
    _, _, auth = await make_member()
    with caplog.at_level(logging.ERROR):
        response = await client.get("/api/customers", headers=auth)
    assert response.status_code == 200, response.text
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("break_late" in m and "list_customers" in m for m in errors), errors


async def test_cancellation_after_success_propagates() -> None:
    """Only an `Exception` after a successful call_next() is logged away: a cancellation still propagates."""

    async def cancelled(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        raise asyncio.CancelledError

    async def action() -> Any:
        return "done"

    call = ActionCall(
        action="a", via="rest", actor=SYSTEM, organization_id=None, headers={}, client=None, client_address=None, input=MappingProxyType({})
    )
    with pytest.raises(asyncio.CancelledError):
        await run_chain((cancelled,), call, action, mutates=True)


async def test_never_calling_is_a_500_and_nothing_ran(shop: Any) -> None:
    async def skip(call: ActionCall, call_next: CallNext) -> Any:
        return b"{}"

    _, client = await shop(skip)
    _, org, auth = await make_member()
    response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 500
    assert await customers(org) == []
    assert await audited() == []


async def test_swallowed_error_is_a_500(shop: Any) -> None:
    async def swallow(call: ActionCall, call_next: CallNext) -> Any:
        try:
            return await call_next()
        except BastError:
            return b"{}"

    _, client = await shop(swallow)
    _, _, auth = await make_member()
    response = await client.get("/api/customers/999", headers=auth)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"


async def test_substituted_result_is_logged_and_ignored(shop: Any, caplog: pytest.LogCaptureFixture) -> None:
    async def substitute(call: ActionCall, call_next: CallNext) -> Any:
        await call_next()
        return b"{}"

    _, client = await shop(substitute)
    _, _, auth = await make_member()
    with caplog.at_level(logging.ERROR):
        response = await client.post("/api/customers", json=NEW_CUSTOMER, headers=auth)
    assert response.status_code == 201
    assert response.json()["name"] == "Ada"
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("substitute" in r.getMessage() for r in errors), [r.getMessage() for r in errors]


async def test_not_run_for_jobs_or_internal(shop: Any) -> None:
    await shop(record)
    _, org, _ = await make_member()
    for via in ("internal", "job"):
        await run_action(
            actions.registry["create_customer"], {"name": via, "email": f"{via}@x.io"},
            actor=SYSTEM, organization_id=org, via=via,
        )
    assert calls == []
    assert len(await customers(org)) == 2


# --- checks at build --------------------------------------------------------------------------------


def _sync(call: ActionCall, call_next: CallNext) -> Any:
    return None


async def _one_param(call: ActionCall) -> Any:
    return None


class _AsyncCallable:
    async def __call__(self, call: ActionCall, call_next: CallNext) -> Any:
        return await call_next()


@pytest.mark.parametrize("entry", [_sync, _one_param, "record", object()])
def test_non_async_entry_is_refused(build: Any, entry: object) -> None:
    with pytest.raises(ConfigurationError, match="action middleware"):
        build(entry)


def test_generator_of_entries_is_installed(tmp_path: Path) -> None:
    sys.modules.pop(APP_MODULE, None)
    try:
        Bast(
            modules=[APP_MODULE],
            features=ALL_FEATURES,
            settings=_settings(tmp_path),
            action_middleware=(entry for entry in (record,)),
        )
        assert get_hooks().action_middleware == (record,)
    finally:
        bast_db.reset()


@pytest.mark.parametrize("entries", [record, _AsyncCallable(), _AsyncCallable, 42])
def test_single_entry_not_in_a_list_is_refused(tmp_path: Path, entries: Any) -> None:
    sys.modules.pop(APP_MODULE, None)
    try:
        with pytest.raises(ConfigurationError, match="action_middleware must be a list"):
            Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path), action_middleware=entries)
    finally:
        bast_db.reset()


def test_async_callable_object_is_accepted(build: Any) -> None:
    instance = _AsyncCallable()
    build(instance)
    assert get_hooks().action_middleware == (instance,)


def test_refused_before_any_side_effect(build: Any) -> None:
    """A bad entry is refused before the modules install their hooks."""
    before = get_hooks()
    with pytest.raises(ConfigurationError):
        build(_sync)
    assert get_hooks() is before


def test_no_action_middleware_means_none_installed(build: Any) -> None:
    build()
    assert get_hooks().action_middleware == ()


# --- from config ------------------------------------------------------------------------------------

CONFIG_APP = '''
from typing import Any

seen: list[str] = []


async def from_config(call: Any, call_next: Any) -> Any:
    seen.append(call.action)
    return await call_next()


action_middleware = [from_config]
'''


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`config/app.py` in a temporary working directory; `config` modules never outlive the test."""
    saved = {name: m for name, m in sys.modules.items() if name == "config" or name.startswith("config.")}
    for name in saved:
        del sys.modules[name]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text(CONFIG_APP)
    monkeypatch.chdir(tmp_path)
    try:
        yield
    finally:
        for name in [n for n in sys.modules if n == "config" or n.startswith("config.")]:
            del sys.modules[name]
        sys.modules.update(saved)


def test_config_action_middleware_is_read(config: None, tmp_path: Path) -> None:
    sys.modules.pop(APP_MODULE, None)
    try:
        Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=_settings(tmp_path), config_package="config")
        [entry] = get_hooks().action_middleware
        assert getattr(entry, "__name__", None) == "from_config"
    finally:
        bast_db.reset()
