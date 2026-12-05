"""The `rate_limits` feature: what turns it on, what it needs, and what it installs."""

import sys
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.modules import resolve
from bast.rate_limits.limiter import Limiter
from bast.rate_limits.store import MemoryStore

KEY = SecretStr("k" * 40)


def test_feature_off_installs_nothing(fresh_process: None) -> None:
    Bast(features=[], settings=Settings())
    assert get_hooks().rate_limiter is None


def test_memory_store_no_redis_needed(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    Bast(features=["rate_limits"], settings=Settings(rate_limit_store="memory"))
    limiter = get_hooks().rate_limiter
    assert isinstance(limiter, Limiter)
    assert isinstance(limiter._config.store, MemoryStore)  # pyright: ignore[reportPrivateUsage]
    assert limiter._config.digest_key is None  # pyright: ignore[reportPrivateUsage]


def test_digest_key_comes_from_app_key(fresh_process: None) -> None:
    Bast(features=["rate_limits"], settings=Settings(rate_limit_store="memory", app_key=KEY))
    limiter = get_hooks().rate_limiter
    assert limiter is not None
    key = limiter._config.digest_key  # pyright: ignore[reportPrivateUsage]
    assert key is not None and len(key) == 64 and b"k" * 8 not in key


def test_redis_without_url_refused(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", ModuleType("redis"))
    with pytest.raises(ConfigurationError, match=r"'rate_limits' needs REDIS_URL \(or RATE_LIMIT_STORE=memory\)"):
        Bast(features=["rate_limits"], settings=Settings(rate_limit_store="redis"))


def test_missing_redis_package_names_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"pip install 'Bast\[rate-limits\]'") as caught:
        resolve(["rate_limits"], Settings(rate_limit_store="redis", redis_url=SecretStr("redis://:hunter2@h:6379/0")))
    assert "hunter2" not in str(caught.value)


async def test_store_closed_on_shutdown(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    app = Bast(features=["rate_limits"], settings=Settings(rate_limit_store="memory"))
    limiter = get_hooks().rate_limiter
    assert limiter is not None
    store = limiter._config.store  # pyright: ignore[reportPrivateUsage]
    assert get_hooks().shutdown == (store.close,)
    closed: list[bool] = []

    async def close() -> None:
        closed.append(True)

    monkeypatch.setattr(store, "close", close)
    get_hooks().shutdown = (close,)
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> dict[str, str]:
        return next(messages)

    async def send(message: dict[str, str]) -> None:
        pass

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert closed == [True]


def test_bad_override_stops_startup(fresh_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "rlcfg_bad"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "rate_limits.py").write_text(
        "from bast import RateLimit\nlimits = {'no_such_action': (RateLimit('5/minute', by='ip'),)}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ConfigurationError, match=r"^rlcfg_bad/rate_limits\.py: no action named .no_such_action."):
        Bast(features=["rate_limits"], settings=Settings(rate_limit_store="memory"), config_package="rlcfg_bad")


def test_unknown_feature_list_mentions_rate_limits() -> None:
    with pytest.raises(ConfigurationError, match="rate_limits"):
        resolve(["nope"], Settings())
