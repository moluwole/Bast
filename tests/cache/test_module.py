"""The `cache` feature: what turns it on, what it needs, the stores it builds from the settings or
`config/cache.py`, and what it installs."""

import hashlib
import hmac
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast.cache.store import MemoryStore
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

KEY = SecretStr("k" * 40)


def config_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> str:
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "cache.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def test_feature_off_installs_nothing(fresh_process: None) -> None:
    Bast(features=[], settings=Settings())
    assert get_hooks().cache is None


def test_the_memory_store_needs_no_redis(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    Bast(features=["cache"], settings=Settings(cache_store="memory", app_key=KEY))
    runtime = get_hooks().cache
    assert runtime is not None
    assert runtime.default == "memory"
    assert isinstance(runtime.stores["memory"], MemoryStore)


def test_the_default_store_is_redis_and_needs_redis_url(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="REDIS_URL"):
        Bast(features=["cache"], settings=Settings())


def test_the_redis_store_needs_the_redis_package(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"Bast\[cache\]"):
        Bast(features=["cache"], settings=Settings(redis_url=SecretStr("redis://localhost:6379/0")))


def test_the_redis_store_from_the_settings(fresh_process: None) -> None:
    from bast.cache.redis_store import RedisStore

    Bast(
        features=["cache"],
        settings=Settings(redis_url=SecretStr("redis://localhost:6379/0"), cache_prefix="shop:", app_key=KEY),
    )
    runtime = get_hooks().cache
    assert runtime is not None
    store = runtime.stores["redis"]
    assert isinstance(store, RedisStore)
    assert store._prefix == "shop:"  # pyright: ignore[reportPrivateUsage]


def test_an_unknown_store_name_without_config_is_refused(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="CACHE_STORE"):
        Bast(features=["cache"], settings=Settings(cache_store="nope"))


def test_settings_reach_the_runtime(fresh_process: None) -> None:
    Bast(
        features=["cache"],
        settings=Settings(cache_store="memory", cache_max_value_bytes=500, cache_lock_timeout=3, app_key=KEY),
    )
    runtime = get_hooks().cache
    assert runtime is not None
    assert (runtime.max_value_bytes, runtime.lock_timeout) == (500, 3)


@pytest.mark.parametrize(
    ("name", "value"),
    [("cache_max_value_bytes", 0), ("cache_lock_timeout", 0), ("cache_timeout", 0), ("cache_memory_max_entries", 0)],
)
def test_settings_must_be_positive(name: str, value: int) -> None:
    with pytest.raises(ConfigurationError, match=name.upper()):
        Settings(**{name: value})  # pyright: ignore[reportArgumentType]


def test_keys_are_digested_with_a_key_derived_from_app_key(fresh_process: None) -> None:
    Bast(features=["cache"], settings=Settings(cache_store="memory", app_key=KEY))
    runtime = get_hooks().cache
    assert runtime is not None
    expected = hmac.new(hmac.new(b"k" * 40, b"bast.cache", hashlib.sha256).digest(), b"1:a1:b", hashlib.sha256)
    assert runtime.digest("a", "b") == expected.hexdigest()[:32]


def test_without_app_key_the_digests_are_unkeyed_and_it_says_so(
    fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="bast.cache"):
        Bast(features=["cache"], settings=Settings(cache_store="memory"))
    [record] = [r for r in caplog.records if r.name == "bast.cache"]
    assert "APP_KEY" in record.getMessage()
    runtime = get_hooks().cache
    assert runtime is not None
    assert runtime.digest("a", "b") == hashlib.sha256(b"1:a1:b").hexdigest()[:32]


def test_named_stores_from_config(fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.cache.redis_store import RedisStore

    package = config_package(
        tmp_path,
        monkeypatch,
        "cachecfg_named",
        "stores = {\n"
        "    'main': {'driver': 'redis', 'url': 'redis://cache-host:6379/2'},\n"
        "    'local': {'driver': 'memory', 'max_entries': 50},\n"
        "    'tagged': {'driver': 'redis', 'prefix': 'other:'},\n"
        "}\n",
    )
    Bast(
        features=["cache"],
        settings=Settings(cache_store="main", redis_url=SecretStr("redis://default:6379/0"), app_key=KEY),
        config_package=package,
    )
    runtime = get_hooks().cache
    assert runtime is not None
    assert runtime.default == "main"
    main, local, tagged = runtime.stores["main"], runtime.stores["local"], runtime.stores["tagged"]
    assert isinstance(main, RedisStore) and isinstance(tagged, RedisStore) and isinstance(local, MemoryStore)
    assert main._prefix == "bast:cache:main:"  # pyright: ignore[reportPrivateUsage]
    assert tagged._prefix == "other:"  # pyright: ignore[reportPrivateUsage]
    assert local._max == 50  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("stores = []\n", "define stores"),
        ("stores = {'main': 'redis'}\n", "dict of options"),
        ("stores = {'main': {}}\n", "'driver'"),
        ("stores = {'main': {'driver': 'disk'}}\n", "unknown driver 'disk'"),
        ("stores = {'main': {'driver': 'memory', 'colour': 1}}\n", "unknown option 'colour'"),
        ("stores = {'main': {'driver': 'memory', 'max_entries': 0}}\n", "max_entries"),
        ("stores = {'main': {'driver': 'redis', 'timeout': -1}}\n", "timeout"),
        ("stores = {'main': {'driver': 'redis', 'url': 5}}\n", "url"),
        ("stores = {'main': {'driver': 'redis'}}\n", "REDIS_URL"),
        ("stores = {'other': {'driver': 'memory'}}\n", "CACHE_STORE=main names no store"),
    ],
)
def test_bad_config_stops_startup(
    fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, message: str
) -> None:
    package = config_package(tmp_path, monkeypatch, f"cachecfg_bad_{abs(hash(body))}", body)
    with pytest.raises(ConfigurationError, match=message):
        Bast(features=["cache"], settings=Settings(cache_store="main", app_key=KEY), config_package=package)


def test_a_redis_url_is_never_quoted_in_an_error(fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = config_package(
        tmp_path, monkeypatch, "cachecfg_secret", "stores = {'main': {'driver': 'redis', 'url': 'redis://:hunter2@x:1/0', 'oops': 1}}\n"
    )
    with pytest.raises(ConfigurationError) as caught:
        Bast(features=["cache"], settings=Settings(cache_store="main", app_key=KEY), config_package=package)
    assert "hunter2" not in str(caught.value)


async def test_shutdown_closes_the_stores(fresh_process: None) -> None:
    app = Bast(features=["cache"], settings=Settings(cache_store="memory", app_key=KEY))
    runtime = get_hooks().cache
    assert runtime is not None
    closed: list[bool] = []
    store = runtime.stores["memory"]
    original = store.close

    async def close() -> None:
        closed.append(True)
        await original()

    store.close = close  # type: ignore[method-assign]
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> dict[str, str]:
        return next(messages)

    async def send(message: dict[str, str]) -> None:
        pass

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert closed == [True]


def test_redis_is_not_imported_with_the_memory_store() -> None:
    script = (
        "import sys\n"
        "from bast import Bast, Settings\n"
        "Bast(features=['cache'], settings=Settings(cache_store='memory', app_key='k' * 40))\n"
        "assert 'redis' not in sys.modules, 'redis was imported'\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)


UNKNOWN_STORE_APP = '''
from bast import Action, Context, policy
from bast.cache import Cached


@policy("lookups.run")
def _anyone(actor, record):
    return True


class Lookup(Action):
    """Look something up."""

    policy = "lookups.run"
    mutates = False
    cached = Cached(ttl=60, store="nope")

    async def handle(self, ctx: Context) -> dict[str, int]:
        return {"n": 1}
'''


def test_a_cached_action_naming_an_unknown_store_is_refused_at_startup(
    fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "unknown_store_app.py").write_text(UNKNOWN_STORE_APP)
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ConfigurationError, match=r"Action lookup: Cached\(store='nope'\) names no cache store"):
        Bast(modules=["unknown_store_app"], features=["cache"], settings=Settings(cache_store="memory", app_key=KEY))
    sys.modules.pop("unknown_store_app", None)
