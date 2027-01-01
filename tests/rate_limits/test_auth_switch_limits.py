"""An app that turns Bast's built-in `login` off and serves its own under the same name keeps Bast's protections:
the built-in limits follow the name, an override names it, the audit log records it, and `sign_in` keeps only
Bast's own counters (design: auth-actions-off 17tnw2btzf1, goal 5)."""

import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Action, Bast, Context, RateLimit, Settings
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.rate_limits.table import BUILT_IN
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.views.support import BASE_URL, SECRET, sign_in

OWN_AUTH = "tests.apps.own_auth"
OWN_USERNAME = "tests.apps.own_auth_username"
OWN_LIMITED = "tests.apps.own_auth_username_limited"
OWN_OFF = {"login": False, "register": False, "logout": False}
LOGIN_OFF = {"login": False}
FEATURES = ("database", "auth", "audit", "rate_limits")
EMAIL = "ada@x.io"
PASSWORD = "correct horse battery"
WRONG = {"email": EMAIL, "password": "not the right password"}


def _app(
    settings: Settings,
    tmp_path: Path,
    modules: Sequence[str],
    *,
    features: Sequence[str] = FEATURES,
    auth_actions: Any = OWN_OFF,
    **kwargs: Any,
) -> Bast:
    for name in modules:
        sys.modules.pop(name, None)
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "rate_limit_store": "memory"}
    )
    return Bast(modules=list(modules), features=tuple(features), settings=configured, auth_actions=auth_actions, **kwargs)


def _table() -> dict[str, tuple[RateLimit, ...]]:
    limiter = get_hooks().rate_limiter
    assert limiter is not None
    return dict(limiter._config.table)  # pyright: ignore[reportPrivateUsage]


@asynccontextmanager
async def _serving(app: Bast) -> AsyncGenerator[httpx.AsyncClient]:
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with context(actor=system("test"), org=None):
            await User(email=EMAIL, password_hash=hash_password(PASSWORD), name="ada").save()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _write_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str, source: str) -> None:
    folder = tmp_path / package
    folder.mkdir()
    (folder / "__init__.py").write_text("")
    (folder / "rate_limits.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]


async def test_app_login_gets_builtin_limits(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, [OWN_AUTH])
    assert _table()["login"] == BUILT_IN["login"]
    async with _serving(app) as client:
        codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(5)]
        assert codes == [401] * 5
        refused = await client.post("/api/auth/login", json=WRONG)
        assert refused.status_code == 429, refused.text
        assert refused.json()["error"]["code"] == "rate_limited"
        other = await client.post("/api/auth/login", json={**WRONG, "email": "bo@x.io"})
        assert other.status_code == 401, other.text


def test_app_login_without_email_must_declare_limits(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path, [OWN_USERNAME], auth_actions=LOGIN_OFF)
    message = str(raised.value)
    assert message.startswith("Login takes the name of Bast's built-in 'login'")
    assert "takes the name of Bast's built-in 'login'" in message
    assert "input:email" in message
    assert "declare rate_limits" in message
    assert "config/rate_limits.py" in message


def test_app_login_without_email_declaring_limits_starts(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _app(settings, tmp_path, [OWN_LIMITED], auth_actions=LOGIN_OFF)
    assert _table()["login"] == (RateLimit("5/minute", by="input:username"),)


def test_sign_in_keeps_bast_counters_only(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _app(settings, tmp_path, [OWN_LIMITED], features=(*FEATURES, "views"), auth_actions=LOGIN_OFF)
    assert _table()["sign_in"] == BUILT_IN["sign_in"]
    assert _table()["login"] == (RateLimit("5/minute", by="input:username"),)


def test_override_names_app_login(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_overrides(
        tmp_path,
        monkeypatch,
        "rlcfg_own_login",
        "from bast import RateLimit\nlimits = {'login': (RateLimit('3/hour', by='ip'),)}\n",
    )
    _app(settings, tmp_path, [OWN_AUTH], config_package="rlcfg_own_login")
    assert _table()["login"] == (RateLimit("3/hour", by="ip"),)


def test_override_lets_username_login_start(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_overrides(
        tmp_path,
        monkeypatch,
        "rlcfg_own_username",
        "from bast import RateLimit\nlimits = {'login': (RateLimit('4/hour', by='input:username'),)}\n",
    )
    _app(settings, tmp_path, [OWN_USERNAME], auth_actions=LOGIN_OFF, config_package="rlcfg_own_username")
    assert _table()["login"] == (RateLimit("4/hour", by="input:username"),)


async def test_app_login_is_audited(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    app = _app(settings, tmp_path, [OWN_AUTH])
    async with _serving(app) as client:
        answered = await client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
        assert answered.status_code == 200, answered.text
        assert answered.json()["by"] == "own_auth"
        async with context(actor=system("test"), org=None):
            found = await AuditEntry.where(action="login").get()
        assert [entry.outcome for entry in found] == ["succeeded"]


def test_override_checked_against_the_served_login(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app `login` that does not run (its feature is off) leaves Bast's served: an override naming `login` is
    checked against Bast's inputs, so one by an input only the app's takes is refused, not left never counting."""

    class Login(Action):
        """The app's own sign-in by user name, not served yet (it needs mail)."""

        policy = "public"
        path = "/auth/login"
        requires = ("mail",)

        async def handle(self, ctx: Context, username: str, password: str) -> dict[str, Any]:
            return {}

    _write_overrides(
        tmp_path,
        monkeypatch,
        "rlcfg_gated_login",
        "from bast import RateLimit\nlimits = {'login': (RateLimit('5/hour', by='input:username'),)}\n",
    )
    with pytest.raises(ConfigurationError) as raised:
        _app(settings, tmp_path, [], auth_actions=None, config_package="rlcfg_gated_login")
    assert str(raised.value) == "rlcfg_gated_login/rate_limits.py: login has no input field named 'username'"
    del Login


def _shared() -> dict[str, str]:
    limiter = get_hooks().rate_limiter
    assert limiter is not None
    return dict(limiter._config.shared)  # pyright: ignore[reportPrivateUsage]


def test_sign_in_counts_under_bast_login(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _app(settings, tmp_path, [], features=(*FEATURES, "views"), auth_actions=None)
    assert _shared() == {"sign_in": "login"}


def test_sign_in_counts_on_its_own_beside_the_apps_login(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    _app(settings, tmp_path, [OWN_AUTH], features=(*FEATURES, "views"))
    assert _shared() == {}


def test_sign_in_counts_on_its_own_without_any_login(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    _app(settings, tmp_path, [], features=(*FEATURES, "views"), auth_actions=LOGIN_OFF)
    assert _shared() == {}
    assert _table()["sign_in"] == BUILT_IN["sign_in"]


async def test_guesses_through_the_apps_login_leave_sign_in_alone(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    app = _app(settings.model_copy(update={"app_key": SECRET}), tmp_path, [OWN_AUTH], features=(*FEATURES, "views"))
    async with _serving(app) as client:
        codes = [(await client.post("/api/auth/login", json=WRONG)).status_code for _ in range(5)]
        assert codes == [401] * 5
        assert (await client.post("/api/auth/login", json=WRONG)).status_code == 429
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as browser:
            signed_in = await sign_in(browser, EMAIL, PASSWORD)
        assert signed_in.status_code == 303, signed_in.text


def test_override_of_a_turned_off_built_in_is_accepted(
    settings: Settings, tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An override may name any registered action, served or not: one config file works whichever actions are off."""
    _write_overrides(
        tmp_path,
        monkeypatch,
        "rlcfg_refresh_off",
        "from bast import RateLimit\nlimits = {'refresh': (RateLimit('3/hour', by='ip'),)}\n",
    )
    _app(settings, tmp_path, [], auth_actions={"refresh": False}, config_package="rlcfg_refresh_off")
    assert "refresh" not in _table()
