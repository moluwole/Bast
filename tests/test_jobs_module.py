"""The `jobs` feature's skeleton: its settings, checks, and the kernel hooks it plugs into."""

import subprocess
import sys
from types import ModuleType

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import Actor, Context
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.modules import resolve

SECRET_URL = "redis://:hunter2-secret@cache.internal:6379/0"


def test_settings_defaults() -> None:
    s = Settings()
    assert s.queue_driver == "redis"
    assert s.redis_url is None
    assert s.job_status_retention == 604_800
    assert s.job_visibility_margin == 30


def test_jobs_resolves_with_the_memory_driver_and_nothing_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)  # even without the package
    assert resolve(["jobs"], Settings(queue_driver="memory")) == {"jobs"}


def test_redis_driver_without_redis_url_names_the_setting(monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    monkeypatch.setitem(sys.modules, "redis", ModuleType("redis"))
    with pytest.raises(ConfigurationError, match=r"'jobs' needs REDIS_URL \(or QUEUE_DRIVER=memory\)"):
        Bast(features=["jobs"], settings=Settings(queue_driver="redis"))


def test_redis_driver_without_the_package_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"pip install 'Bast\[jobs\]'") as caught:
        resolve(["jobs"], Settings(queue_driver="redis", redis_url=SecretStr(SECRET_URL)))
    assert "hunter2" not in str(caught.value) and "cache.internal" not in str(caught.value)


def test_driver_message_names_the_setting_that_chose_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(ConfigurationError, match=r"\(QUEUE_DRIVER=redis uses redis\)"):
        resolve(["jobs"], Settings(queue_driver="redis"))


def test_redis_url_is_a_secret() -> None:
    s = Settings(redis_url=SecretStr(SECRET_URL))
    assert "hunter2" not in repr(s) and "hunter2" not in str(s)


def test_jobs_off_imports_neither_bast_jobs_nor_redis() -> None:
    script = """
import sys
from bast import Bast, Settings
Bast(features=[], settings=Settings())
print([m for m in ("bast.jobs", "redis") if m in sys.modules])
"""
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_jobs_on_with_memory_imports_bast_jobs_but_not_redis() -> None:
    script = """
import sys
from bast import Bast, Settings
Bast(features=["jobs"], settings=Settings(queue_driver="memory"))
print([m for m in ("bast.jobs", "redis") if m in sys.modules])
"""
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "['bast.jobs']"


async def _run_lifespan(app: Bast) -> None:
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> dict[str, str]:
        return next(messages)

    async def send(message: dict[str, str]) -> None:
        pass

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)


async def test_the_jobs_module_closes_its_queue_driver_on_shutdown(
    fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast.jobs.runtime import JobsRuntime

    app = Bast(features=["jobs"], settings=Settings(queue_driver="memory"))
    runtime = get_hooks().jobs
    assert isinstance(runtime, JobsRuntime)
    assert get_hooks().shutdown == (runtime.close,)
    closed: list[bool] = []

    async def close() -> None:
        closed.append(True)

    monkeypatch.setattr(runtime.driver, "close", close)
    await _run_lifespan(app)
    assert closed == [True]


async def test_shutdown_callbacks_run_in_reverse_order_on_lifespan_shutdown(fresh_process: None) -> None:
    app = Bast(features=[], settings=Settings())
    ran: list[str] = []

    async def first() -> None:
        ran.append("first")

    async def second() -> None:
        ran.append("second")

    get_hooks().shutdown = (first, second)
    await _run_lifespan(app)
    assert ran == ["second", "first"]


async def test_every_shutdown_callback_runs_even_when_one_fails(fresh_process: None) -> None:
    app = Bast(features=[], settings=Settings())
    ran: list[str] = []

    async def first() -> None:
        ran.append("first")

    async def broken() -> None:
        raise RuntimeError("boom")

    get_hooks().shutdown = (first, broken)
    await _run_lifespan(app)
    assert ran == ["first"]


async def test_progress_outside_a_running_job_names_the_problem() -> None:
    ctx = Context(actor=Actor(type="anonymous", id=None), organization_id=None)
    with pytest.raises(ConfigurationError, match="progress is only available inside a running job"):
        await ctx.progress(1, 10, "step")


async def test_queue_driver_redis_builds_the_redis_driver_from_redis_url_and_closes_it(
    fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    from bast.jobs.drivers.redis import RedisDriver
    from bast.jobs.runtime import JobsRuntime

    app = Bast(features=["jobs"], settings=Settings(queue_driver="redis", redis_url=SecretStr(SECRET_URL)))
    runtime = get_hooks().jobs
    assert isinstance(runtime, JobsRuntime) and isinstance(runtime.driver, RedisDriver)
    assert get_hooks().shutdown == (runtime.close,)
    assert "hunter2" not in repr(runtime.driver) and "hunter2" not in str(vars(runtime.driver))
    await _run_lifespan(app)  # closes its connection pool (it never connected)
    assert runtime.driver.closed
    assert "hunter2" not in caplog.text
