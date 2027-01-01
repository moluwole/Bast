"""`Bast(auth_actions=...)` (or `auth_actions` in `config/app.py`): an app turns Bast's built-in auth actions off,
one by one or all, keeping users, sessions and token verification, and may serve its own actions with the same
names (tests/apps/own_auth.py, as Mayventory does). A turned-off action is gone from every door; start-up refuses
a switch that leaves no way to sign in, or mails that would link to an action the app does not serve."""

import re
import sys
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import Route

from bast import Action, Bast, Context, Settings
from bast._context import context, system
from bast.auth import BUILTIN_CREDENTIALS, Credential, User, issue_access_token
from bast.auth.switch import AUTH_ACTIONS, checked_auth_actions
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.support.mcp import error, mcp_client, running

OWN_AUTH = "tests.apps.own_auth"
WHO = "tests.apps.testing_auth_app"
FEATURES = ("database", "auth", "audit")
OWN_OFF = {"login": False, "register": False, "logout": False}
SERVED_BY_DEFAULT = {
    "assign_role",
    "change_password",
    "create_api_key",
    "list_api_keys",
    "login",
    "logout",
    "refresh",
    "register_without_organizations",
    "revoke_api_key",
    "rotate_api_key",
    "sign_out_everywhere",
}
"""What an app with `FEATURES` serves when nothing is switched off (as before the switch existed)."""


def _names(app: Bast) -> set[str]:
    return {spec.name for spec in app.specs}


def _rest_paths(app: Bast) -> set[str]:
    return {route.path for route in app.routes if isinstance(route, Route)}


def _mutations(app: Bast) -> set[str]:
    sdl = str(app.graphql_schema)
    block = re.search(r"type Mutation \{(.*?)\n\}", sdl, re.S)
    assert block is not None, sdl
    return set(re.findall(r"^\s+(\w+)[(:]", block.group(1), re.M))


@asynccontextmanager
async def _running(app: Bast) -> AsyncGenerator[TestClient]:
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as client:
            yield client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _app(
    settings: Settings,
    tmp_path: Path,
    *,
    modules: Sequence[str] = (),
    features: Sequence[str] = FEATURES,
    **kwargs: Any,
) -> Bast:
    for name in modules:
        sys.modules.pop(name, None)
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "rate_limit_store": "memory"}
    )
    return Bast(modules=list(modules), features=tuple(features), settings=configured, **kwargs)


# --- the switch's values --------------------------------------------------------------------------------


def test_names_are_the_switchable_built_ins() -> None:
    assert AUTH_ACTIONS == (
        "register",
        "login",
        "refresh",
        "logout",
        "request_password_reset",
        "reset_password",
        "change_password",
        "sign_out_everywhere",
        "create_api_key",
        "list_api_keys",
        "revoke_api_key",
        "rotate_api_key",
        "assign_role",
        "confirm_email",
        "request_email_verification",
        "change_email",
    )


@pytest.mark.parametrize(
    ("value", "fragments"),
    [
        ("login", ["Bast(auth_actions=...): auth_actions must be True, False or a dict", "'login'"]),
        (["login"], ["auth_actions must be True, False or a dict", "['login']"]),
        ({"nope": False}, ["Bast(auth_actions=...)", "'nope'", "register", "change_email"]),
        ({"login": 0}, ["Bast(auth_actions=...)", "'login'", "True or False", "0"]),
        ({1: False}, ["Bast(auth_actions=...)", "1"]),
    ],
)
def test_bad_values_refused(value: object, fragments: list[str]) -> None:
    with pytest.raises(ConfigurationError) as raised:
        checked_auth_actions(value, "Bast(auth_actions=...)")
    message = str(raised.value)
    assert message.startswith("Bast(auth_actions=...)")
    for fragment in fragments:
        assert fragment in message


@pytest.mark.parametrize("value", [True, None, {}, {"login": True}])
def test_nothing_off(value: object) -> None:
    assert checked_auth_actions(value, "here") == frozenset()


def test_false_turns_every_one_off() -> None:
    assert checked_auth_actions(False, "here") == frozenset(AUTH_ACTIONS)


def test_a_dict_turns_its_false_names_off() -> None:
    assert checked_auth_actions({"logout": False, "login": True, "refresh": False}, "here") == {"logout", "refresh"}


# --- what is served ---------------------------------------------------------------------------------------


def test_default_unchanged(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path)
    assert app.auth_actions_off == frozenset()
    assert _names(app) == SERVED_BY_DEFAULT


def test_default_unchanged_with_true(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, auth_actions=True)
    assert app.auth_actions_off == frozenset()
    assert _names(app) == SERVED_BY_DEFAULT


async def test_switched_off_vanish_from_every_door(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    off = {"register": False, "logout": False, "refresh": False}
    app = _app(settings, tmp_path, features=(*FEATURES, "mcp", "realtime"), auth_actions=off)
    assert app.auth_actions_off == {"register", "logout", "refresh"}
    mcp_tokens = {"create_mcp_token", "list_mcp_tokens", "revoke_mcp_token"}
    assert _names(app) == (SERVED_BY_DEFAULT | mcp_tokens) - {"register_without_organizations", "logout", "refresh"}
    paths = _rest_paths(app)
    assert "/api/auth/login" in paths
    assert not {"/api/auth/register", "/api/auth/logout", "/api/auth/refresh"} & paths
    mutations = _mutations(app)
    assert "login" in mutations
    assert not {"register", "logout", "refresh"} & mutations
    async with _running(app) as client:
        user = await client.users.create(password="a-long-password-1")
        async with client.as_user(user).websocket() as ws:
            refused = await ws.call("logout", {"refresh_token": "x"})
            assert refused["type"] == "error" and refused["error"]["code"] == "not_found", refused
            answered = await ws.call("login", {"email": user.email, "password": "a-long-password-1"})
            assert answered["type"] == "result", answered
        with pytest.raises(LookupError):
            await client.call("logout", {"refresh_token": "x"})
        assert (await client.rest.post("/api/auth/logout", json={"refresh_token": "x"})).status_code == 404


def _sdl_types(app: Bast) -> set[str]:
    return set(re.findall(r"^(?:type|input|enum|scalar|union|interface) (\w+)", str(app.graphql_schema), re.M))


def test_switched_off_result_types_leave_the_schema(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    """A type only turned-off actions used goes with them, and with all of Bast's auth actions off (and `views`, so
    something still signs in) no mutation is left either."""
    features = (*FEATURES, "views")
    served = _sdl_types(_app(settings, tmp_path, features=features))
    switched_off = _sdl_types(_app(settings, tmp_path, features=features, auth_actions=False))
    assert served - switched_off == {
        "Mutation", "DateTime", "OkResult", "AuthTokens", "RegisterResult", "IssuedApiKey", "ApiKeyOut", "AssignRoleResult",
    }  # fmt: skip
    assert switched_off <= served


async def test_all_off_keeps_users_and_tokens(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, modules=[WHO], features=(*FEATURES, "views"), auth_actions=False)
    assert app.auth_actions_off == frozenset(AUTH_ACTIONS)
    assert not [spec.name for spec in app.specs if spec.switch is not None]
    assert not [path for path in _rest_paths(app) if path.startswith("/api/auth/")]
    async with _running(app) as client:
        async with context(actor=system("seed"), org=None):
            user = User(email="kept@example.com", password_hash="x", name="Kept")
            await user.save()
        token = issue_access_token(user.id)
        answer = await client.rest.post("/api/who-am-i", json={}, headers={"Authorization": f"Bearer {token}"})
        assert answer.status_code == 200, answer.text
        assert answer.json()["id"] == str(user.id)
        forged = await client.rest.post("/api/who-am-i", json={}, headers={"Authorization": "Bearer not-a-token"})
        assert forged.status_code == 401, forged.text  # Bast's token verification still runs
        assert (await client.rest.post("/api/who-am-i", json={})).status_code == 403  # anonymous: the policy refuses


# --- the app's own actions with the built-ins' names --------------------------------------------------


def test_app_action_import_does_not_fail(fresh_process: None) -> None:
    import bast.auth  # noqa: F401  # pyright: ignore[reportUnusedImport]

    sys.modules.pop(OWN_AUTH, None)
    __import__(OWN_AUTH)


async def test_app_login_served_when_builtin_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, modules=[OWN_AUTH], auth_actions=OWN_OFF)
    login = next(spec for spec in app.specs if spec.name == "login")
    assert login.switch is None and login.action_cls.__module__ == OWN_AUTH
    async with _running(app) as client:
        await client.rest.post(
            "/api/auth/register", json={"email": "own@example.com", "password": "pw-of-mine", "name": "Own"}
        )
        over_rest = await client.rest.post("/api/auth/login", json={"email": "own@example.com", "password": "pw-of-mine"})
        assert over_rest.status_code == 200, over_rest.text
        assert over_rest.json()["by"] == "own_auth"
        over_graphql = await client.graphql(
            'mutation { login(email: "own@example.com", password: "pw-of-mine") }'
        )
        assert over_graphql.get("errors") is None, over_graphql
        tokens = over_graphql["data"]["login"]
        assert tokens["by"] == "own_auth"
        whoami = await client.rest.post(
            "/api/whoami", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        assert whoami.status_code == 200, whoami.text
        assert whoami.json()["by"] == "own_auth"
        logout = await client.rest.post(
            "/api/auth/logout", json={}, headers={"Authorization": f"Bearer {over_rest.json()['access_token']}"}
        )
        assert logout.status_code == 200 and logout.json()["by"] == "own_auth", logout.text


def test_app_login_refused_while_builtin_on(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError) as raised:  # its `register` and `logout` are served: only `login` clashes
        _app(settings, tmp_path, modules=[OWN_AUTH], auth_actions={"register": False, "logout": False})
    message = str(raised.value)
    assert "auth_actions={'login': False}" in message
    assert "(tests.apps.own_auth.Login)" in message  # the app's class, never to be confused with Bast's `Login`
    assert "has the name of Bast's built-in 'login' action" in message


def _own_register() -> None:
    """Declare an app `register` on a path and GraphQL field of its own (as an invite-only sign-up would be)."""

    class Register(Action):
        """Sign up the app's own way."""

        policy = "public"
        path = "/accounts/sign-up"
        graphql_name = "signUp"

        async def handle(self, ctx: Context, email: str) -> str:
            return email

    del Register


def test_app_register_refused_while_builtin_on_without_organizations(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    _own_register()
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "has the name of Bast's built-in 'register' action" in message
    assert "auth_actions={'register': False}" in message
    assert "(tests.auth.test_auth_actions_switch." in message


def test_app_register_served_when_builtin_off_without_organizations(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    _own_register()
    app = _app(settings, tmp_path, auth_actions={"register": False})
    register = next(spec for spec in app.specs if spec.name == "register")
    assert register.switch is None
    assert "register_without_organizations" not in _names(app)
    paths = _rest_paths(app)
    assert "/api/accounts/sign-up" in paths and "/api/auth/register" not in paths
    assert "register" not in _mutations(app) and "signUp" in _mutations(app)


ORGANIZATIONS = (*FEATURES, "organizations")


def test_app_register_refused_while_builtin_on_with_organizations(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    _own_register()
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path, features=ORGANIZATIONS)
    message = str(raised.value)
    assert "has the name of Bast's built-in 'register' action" in message
    assert "auth_actions={'register': False}" in message


def test_app_register_served_when_builtin_off_with_organizations(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    _own_register()
    app = _app(settings, tmp_path, features=ORGANIZATIONS, auth_actions={"register": False})
    register = next(spec for spec in app.specs if spec.name == "register")
    assert register.switch is None
    assert "register_without_organizations" not in _names(app)
    assert "/api/auth/register" not in _rest_paths(app)


def test_clash_hint_names_the_switch(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class SignUp(Action):
        """Another sign-up, on Bast's GraphQL field."""

        graphql_name = "register"
        path = "/accounts/sign-up"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "GraphQL field name clash" in message
    assert "; Bast's register can be turned off with auth_actions={'register': False}" in message
    del SignUp


def test_graphql_clash_hint(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AppLogin(Action):
        """Another sign-in, on Bast's GraphQL field."""

        name = "app_login"
        graphql_name = "login"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "GraphQL field name clash" in message
    assert "auth_actions={'login': False}" in message
    del AppLogin


def test_rest_clash_hint(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class AppLogout(Action):
        """Another sign-out, on Bast's REST path."""

        name = "app_logout"
        path = "/auth/logout"
        policy = "public"

        async def handle(self, ctx: Context, code: str) -> str:
            return code

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    message = str(raised.value)
    assert "REST route clash" in message
    assert "auth_actions={'logout': False}" in message
    del AppLogout


def test_clash_without_a_built_in_has_no_hint(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    class First(Action):
        """One."""

        policy = "public"
        graphql_name = "same"

        async def handle(self, ctx: Context) -> str:
            return "1"

    class Second(Action):
        """Two."""

        policy = "public"
        graphql_name = "same"

        async def handle(self, ctx: Context) -> str:
            return "2"

    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path)
    assert "auth_actions" not in str(raised.value)
    del First, Second


# --- no way to sign in --------------------------------------------------------------------------------


class AppStep:
    """An app's own credential step (it signs nobody in here)."""

    async def authenticate(self, headers: Mapping[str, str]) -> Credential | None:
        return None


def test_login_off_alone_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="nothing else signs anyone in") as raised:
        _app(settings, tmp_path, auth_actions={"login": False})
    assert str(raised.value).startswith("Bast(auth_actions=...)")


def test_login_off_with_views(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=(*FEATURES, "views"), auth_actions={"login": False})
    assert "login" not in _names(app)


def test_login_off_with_an_app_credential_step(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, auth_actions={"login": False}, credential_steps=[AppStep(), BUILTIN_CREDENTIALS])
    assert "login" not in _names(app)


def test_login_off_with_only_bast_credentials_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="nothing else signs anyone in"):
        _app(settings, tmp_path, auth_actions={"login": False}, credential_steps=[BUILTIN_CREDENTIALS])


def test_login_off_with_the_apps_login(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, modules=[OWN_AUTH], auth_actions=OWN_OFF)
    assert "login" in _names(app)


# --- mails that would link to an action the app does not serve -----------------------------------------


def test_reset_off_with_request_on_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path, features=(*FEATURES, "mail"), auth_actions={"reset_password": False})
    message = str(raised.value)
    assert "request_password_reset" in message and "reset_password" in message


def test_reset_and_request_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(
        settings,
        tmp_path,
        features=(*FEATURES, "mail"),
        auth_actions={"reset_password": False, "request_password_reset": False},
    )
    assert not {"reset_password", "request_password_reset"} & _names(app)


def test_confirm_off_with_verification_on_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    verifying = settings.model_copy(update={"email_verification": "optional"})
    with pytest.raises(ConfigurationError) as raised:
        _app(verifying, tmp_path, features=(*FEATURES, "mail"), auth_actions={"confirm_email": False})
    message = str(raised.value)
    assert "confirm_email" in message and "EMAIL_VERIFICATION" in message


def test_confirm_off_with_every_verification_mail_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    verifying = settings.model_copy(update={"email_verification": "optional"})
    off = {"confirm_email": False, "register": False, "request_email_verification": False, "change_email": False}
    app = _app(verifying, tmp_path, features=(*FEATURES, "mail"), auth_actions=off)
    assert not {"confirm_email", "request_email_verification", "change_email"} & _names(app)


def test_confirm_off_with_verification_off(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=(*FEATURES, "mail"), auth_actions={"confirm_email": False})
    assert "confirm_email" not in _names(app)


# --- where the switch is given --------------------------------------------------------------------------


@pytest.mark.parametrize("value", [False, True, {}, {"login": True}])
def test_switch_needs_auth(value: object, settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    """Any value given is refused without `auth`, `True` (the default) too: the switch means nothing without it."""
    with pytest.raises(ConfigurationError, match="needs the 'auth' feature"):
        _app(settings, tmp_path, features=("database",), auth_actions=value)


def test_no_auth_no_switch(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, features=("database",))
    assert app.auth_actions_off == frozenset()


@pytest.fixture
def switch_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A `switchconfig` package whose `app.py` turns Bast's logout off; never outlives the test."""
    package = tmp_path / "switchconfig"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["database", "auth", "audit"]\nauth_actions = {"logout": False}\n')
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        yield package
    finally:
        for name in [n for n in sys.modules if n == "switchconfig" or n.startswith("switchconfig.")]:
            del sys.modules[name]


def test_config_file(switch_config: Path, settings: Settings, fresh_process: None) -> None:
    app = Bast(settings=settings, config_package="switchconfig")
    assert app.auth_actions_off == {"logout"}
    assert "logout" not in _names(app)
    given = Bast(settings=settings, config_package="switchconfig", auth_actions={"refresh": False})
    assert given.auth_actions_off == {"refresh"}
    assert "logout" in _names(given)


def test_bad_config_file_names_the_file(switch_config: Path, settings: Settings, fresh_process: None) -> None:
    (switch_config / "app.py").write_text('features = ["database", "auth"]\nauth_actions = {"logout": "no"}\n')
    with pytest.raises(ConfigurationError) as raised:
        Bast(settings=settings, config_package="switchconfig")
    assert str(raised.value).startswith("switchconfig/app.py")


@pytest.mark.parametrize("value", ["False", "True"])
def test_config_file_switch_needs_auth(
    value: str, switch_config: Path, settings: Settings, fresh_process: None
) -> None:
    (switch_config / "app.py").write_text(f'features = ["database"]\nauth_actions = {value}\n')
    with pytest.raises(ConfigurationError, match="needs the 'auth' feature"):
        Bast(settings=settings, config_package="switchconfig")


# --- the MCP door ---------------------------------------------------------------------------------------


def _fake_switchable_tool() -> None:
    """Declare a built-in-looking (module `bast.`) tool that `logout` switches off: no built-in is a tool today."""

    class FakeBuiltinTool(Action):
        """A switchable built-in offered as an MCP tool."""

        __module__ = "bast.auth.fake"
        __bast_switch__ = "logout"
        name = "fake_builtin_tool"
        policy = "public"
        tool = True
        mutates = False

        async def handle(self, ctx: Context) -> str:
            return "served"

    del FakeBuiltinTool


async def _tools(app: Bast) -> set[str]:
    async with running(app), mcp_client(app) as client:
        return {tool.name for tool in (await client.list_tools()).tools}


async def test_switched_off_tool_not_offered(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _fake_switchable_tool()
    app = _app(settings, tmp_path, features=(*FEATURES, "mcp"), auth_actions={"logout": False})
    assert "fake_builtin_tool" not in await _tools(app)
    async with running(app), mcp_client(app) as client:
        assert error(await client.call_tool("fake_builtin_tool", {}))["code"] == "not_found"


async def test_switchable_tool_offered_while_on(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _fake_switchable_tool()
    app = _app(settings, tmp_path, features=(*FEATURES, "mcp"))
    assert "fake_builtin_tool" in await _tools(app)
