"""The `realtime` feature: what turns it on, what it needs, and the door name it adds everywhere."""

import sys

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.middleware import DOORS, Middleware
from bast.modules import FEATURES, resolve
from bast.rate_limits.limits import RateLimit


def test_realtime_is_a_feature_installed_after_mcp_and_before_rate_limits() -> None:
    assert FEATURES.index("mcp") < FEATURES.index("realtime") < FEATURES.index("rate_limits")


def test_redis_broker_is_the_default_and_needs_redis_url() -> None:
    assert Settings().realtime_broker == "redis"
    with pytest.raises(ConfigurationError, match="'realtime' needs REDIS_URL"):
        resolve(["realtime"], Settings())


def test_redis_broker_needs_the_realtime_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"Bast\[realtime\]"):
        resolve(["realtime"], Settings(redis_url=SecretStr("redis://localhost:6379/0")))


def test_memory_broker_needs_no_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    assert resolve(["realtime"], Settings(realtime_broker="memory")) == frozenset({"realtime"})


def test_realtime_settings_have_safe_defaults() -> None:
    settings = Settings()
    assert settings.realtime_auth_timeout == 5
    assert settings.realtime_idle_timeout == 60
    assert settings.realtime_max_message_bytes == 65536
    assert settings.realtime_max_connections_per_user == 10
    assert settings.realtime_max_subscriptions == 100
    assert settings.realtime_max_pending_per_address == 10
    assert settings.realtime_max_pending == 1000
    assert settings.realtime_send_queue == 256
    assert settings.realtime_recheck_interval == 30
    assert settings.realtime_redis_channel == "bast:realtime"


@pytest.mark.parametrize(
    "name",
    [
        "realtime_auth_timeout",
        "realtime_idle_timeout",
        "realtime_max_message_bytes",
        "realtime_max_connections_per_user",
        "realtime_max_subscriptions",
        "realtime_max_pending_per_address",
        "realtime_max_pending",
        "realtime_send_queue",
        "realtime_recheck_interval",
    ],
)
def test_realtime_limits_must_be_positive(name: str) -> None:
    with pytest.raises(ConfigurationError, match=name.upper()):
        Settings.model_validate({name: 0})


def test_realtime_is_a_middleware_door() -> None:
    assert "realtime" in DOORS
    Middleware(object, doors=("realtime",))  # pyright: ignore[reportArgumentType]


def test_rate_limits_apply_over_websocket_by_default() -> None:
    assert "websocket" in RateLimit("1/second").doors
    assert RateLimit("1/second", doors=("websocket",)).doors == ("websocket",)


def test_app_without_realtime_serves_no_realtime_route(fresh_process: None) -> None:
    app = Bast(features=[], settings=Settings())
    assert all(getattr(route, "path", None) != "/realtime" for route in app.routes)


def test_middleware_for_the_realtime_door_needs_the_feature(fresh_process: None) -> None:
    class Passthrough:
        def __init__(self, app: object) -> None:
            self.app = app

    with pytest.raises(ConfigurationError, match="realtime"):
        Bast(features=[], settings=Settings(), middleware=[Middleware(Passthrough, doors=("realtime",))])  # pyright: ignore[reportArgumentType]


async def test_a_realtime_door_middleware_sees_http_and_websocket_requests_to_realtime_only() -> None:
    from bast.middleware import wrap

    seen: list[tuple[str, str]] = []

    class Record:
        def __init__(self, app: object) -> None:
            self.app = app

        async def __call__(self, scope: dict[str, object], receive: object, send: object) -> None:
            seen.append((str(scope["type"]), str(scope["path"])))

    async def inner(scope: object, receive: object, send: object) -> None:
        pass

    app = wrap(inner, Middleware(Record, doors=("realtime",)))  # pyright: ignore[reportArgumentType]
    for kind, path in [("websocket", "/realtime"), ("http", "/realtime"), ("websocket", "/api/x"), ("http", "/api/x")]:
        await app({"type": kind, "path": path}, None, None)  # pyright: ignore[reportArgumentType]
    assert seen == [("websocket", "/realtime"), ("http", "/realtime")]


def test_websocket_is_a_door_for_storage_scoping() -> None:
    from bast.storage.disks import DOORS as STORAGE_DOORS

    assert "websocket" in STORAGE_DOORS
