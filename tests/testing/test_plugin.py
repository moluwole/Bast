"""The opt-in pytest plugin `bast.testing.pytest`: each test writes a tiny project and runs pytest on it
in a subprocess (so the plugin loads as a user's would)."""

import os

import pytest

pytest_plugins = ["pytester"]

APP = '''
from bast import Action, Bast, Context, Model, Settings, field, policy


class Gadget(Model):
    name: str = field(max_length=40)

    class Meta:
        global_model = True


@policy("gadgets.make")
def _anyone(actor, record):
    return True


class MakeGadget(Action):
    """Make a gadget."""

    policy = "gadgets.make"
    tool = True

    async def handle(self, ctx: Context, name: str) -> Gadget:
        gadget = Gadget(name=name)
        await gadget.save()
        return gadget


def create_app(settings=None):
    return Bast(modules=["app"], features=("database", "mcp"), settings=settings)
'''

CONFTEST = 'pytest_plugins = ["bast.testing.pytest"]\n'

INI = "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"

DOORS = '''
import pytest

@pytest.mark.parametrize("via", ["rest", "graphql", "tool", "internal"])
async def test_make(client, via):
    result = await client.call("make_gadget", {"name": "cog"}, via=via)
    assert result.ok, result
    assert result.data["name"] == "cog"
'''


def project(pytester: pytest.Pytester, *, ini: str = INI, conftest: str | None = CONFTEST, tests: str = DOORS) -> None:
    pytester.makefile(".ini", pytest=ini)
    pytester.makepyfile(app=APP)
    if conftest is not None:
        pytester.makeconftest(conftest)
    pytester.makepyfile(test_gadgets=tests)


def test_plugin_project_passes(pytester: pytest.Pytester) -> None:
    project(pytester)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=4)


def test_plugin_gives_the_fake_fixtures(pytester: pytest.Pytester) -> None:
    tests = '''
async def test_fakes(bast_app, client, events):
    assert client.app is bast_app
    assert bast_app.settings.queue_driver == "memory"
    assert bast_app.settings.mail_mailer == "memory"
    assert events.names == []
'''
    project(pytester, tests=tests)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)


def test_plugin_each_test_starts_on_empty_tables(pytester: pytest.Pytester) -> None:
    tests = '''
import pytest

@pytest.mark.parametrize("n", [1, 2])
async def test_ids_start_at_one(client, n):
    result = await client.call("make_gadget", {"name": "cog"}, via="internal")
    assert result.data["id"] == 1
'''
    project(pytester, tests=tests)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_plugin_storage_fixture_sees_files_under_tmp_path(pytester: pytest.Pytester) -> None:
    app = APP.replace('features=("database", "mcp")', 'features=("database", "storage", "mcp")')
    tests = '''
async def test_stored(bast_app, storage, tmp_path):
    from bast.storage import disk
    await disk("local", unscoped=True).put("notes/a.txt", b"hi")
    await storage.assert_stored("notes/a.txt", content=b"hi")
    assert [p for p in tmp_path.rglob("a.txt")], "file not under tmp_path"
'''
    project(pytester, tests=tests)
    pytester.makepyfile(app=app)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)


CACHE_CONFIG = '''
stores = {"main": {"driver": "redis", "url": "redis://127.0.0.1:1/0"}}
'''


def test_plugin_gives_each_test_a_clean_cache_in_memory(pytester: pytest.Pytester) -> None:
    app = APP.replace(
        'return Bast(modules=["app"], features=("database", "mcp"), settings=settings)',
        'return Bast(modules=["app"], features=("database", "mcp", "cache"), settings=settings, config_package="config")',
    )
    tests = '''
import pytest
from bast import context, system
from bast.cache import cache
from bast.cache.store import MemoryStore


@pytest.mark.parametrize("n", [1, 2])
async def test_starts_empty(bast_app, bast_cache, n):
    assert bast_app.settings.cache_store == "memory"
    assert all(isinstance(store, MemoryStore) for store in bast_cache.stores.values())
    assert set(bast_cache.stores) == {"main", "memory"}  # config/cache.py's stores, none on Redis
    async with context(actor=system("test"), org=None):
        for name in ("main", "memory"):
            assert await cache.store(name).get("seen") is None
            assert await cache.store(name).set("seen", n, ttl=60)
'''
    project(pytester, tests=tests)
    pytester.makepyfile(app=app)
    pytester.mkpydir("config")
    pytester.makepyfile(**{"config/cache": CACHE_CONFIG})
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_plugin_reads_bast_app_factory_ini(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(**{"shop_main": APP.replace("def create_app", "def build").replace('modules=["app"]', 'modules=["shop_main"]')})
    pytester.makepyfile(app="raise RuntimeError('the default factory must not be imported')")
    pytester.makefile(".ini", pytest=INI + "bast_app_factory = shop_main:build\n")
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_gadgets=DOORS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=4)


def test_bast_settings_ignores_dotenv(pytester: pytest.Pytester) -> None:
    tests = DOORS + '''

def test_settings_are_the_testing_ones(bast_settings):
    assert bast_settings.debug is False
    assert "nope" not in str(bast_settings.database_url)
'''
    project(pytester, tests=tests)
    (pytester.path / ".env").write_text("DATABASE_URL=postgresql://nope/prod\nDEBUG=true\nQUEUE_DRIVER=redis\n")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=5)


def test_plugin_not_loaded_without_opt_in(pytester: pytest.Pytester) -> None:
    project(pytester, conftest=None)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(errors=4)
    result.stdout.fnmatch_lines(["*fixture 'client' not found*"])


def test_plugin_refuses_a_server_database_that_is_not_a_test_one(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(pytester)
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", "postgresql+asyncpg://u:pw@127.0.0.1:1/prod")
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-x")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*Refusing to empty*"])
    assert "pw" not in result.stdout.str()


def test_plugin_is_not_a_pytest11_entry_point() -> None:
    import tomllib
    from pathlib import Path

    project_file = Path(__file__).resolve().parents[2] / "pyproject.toml"
    assert "pytest11" not in tomllib.loads(project_file.read_text()).get("project", {}).get("entry-points", {})


def test_plugin_serves_an_app_without_a_database(pytester: pytest.Pytester) -> None:
    app = (
        "from bast import Bast\n\n\n"
        "def create_app(settings=None):\n    return Bast(features=['storage'], settings=settings)\n"
    )
    tests = (
        "async def test_health(client, storage, tmp_path):\n"
        "    response = await client.rest.get('/health')\n"
        "    assert response.status_code == 200\n"
        "    from bast.storage import disk\n"
        "    await disk(unscoped=True).put('hello.txt', b'hi')\n"
        "    await storage.assert_stored('hello.txt', content=b'hi')\n"
        "    assert [p for p in tmp_path.rglob('hello.txt')], 'the file did not land under tmp_path'\n"
    )
    project(pytester, tests=tests)
    pytester.makepyfile(app=app)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)


def _clear_database_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BAST_TEST_DATABASE_URL", "TEST_DATABASE_URL", "DATABASE_URL", "BAST_TEST_ALLOW_ANY_DATABASE"):
        monkeypatch.delenv(name, raising=False)


def test_plugin_refuses_a_factory_that_ignores_its_settings(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    _clear_database_variables(monkeypatch)
    real = pytester.path / "real.db"
    with sqlite3.connect(real) as db:
        db.execute("CREATE TABLE keepme (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO keepme DEFAULT VALUES")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{real}")  # what a factory without settings= falls back to
    project(pytester)
    pytester.makepyfile(app=APP.replace("settings=settings)", ")"))
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-x")
    result.stdout.fnmatch_lines(["*did not use the settings it was given*"])
    assert "passed" not in result.stdout.str().splitlines()[-1]
    with sqlite3.connect(real) as db:
        assert db.execute("SELECT COUNT(*) FROM keepme").fetchone() == (1,)
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"keepme"}  # nothing created, nothing dropped


def test_plugin_refuses_a_sqlite_file_that_is_not_a_test_one(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    _clear_database_variables(monkeypatch)
    real = pytester.path / "real.db"
    with sqlite3.connect(real) as db:
        db.execute("CREATE TABLE keepme (id INTEGER PRIMARY KEY)")
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{real}")
    project(pytester)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-x")
    result.stdout.fnmatch_lines(["*Refusing to empty the SQLite file 'real.db'*"])
    with sqlite3.connect(real) as db:
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"keepme"}


def test_plugin_uses_a_sqlite_file_with_test_in_its_name(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_database_variables(monkeypatch)
    monkeypatch.setenv("BAST_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{pytester.path}/shop_test.db")
    project(pytester)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=4)


def test_worker_server_url_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.testing import pytest as plugin

    made: list[tuple[str, str]] = []

    def fake_worker_database_url(url: str, worker: str) -> str:
        made.append((url, worker))
        return f"{url}_{worker}"

    monkeypatch.setattr(plugin, "worker_database_url", fake_worker_database_url)
    monkeypatch.delenv("BAST_TEST_ALLOW_ANY_DATABASE", raising=False)
    server = "postgresql+asyncpg://u:pw@h/app_test"
    assert plugin._worker_server_url(server, "") is None  # pyright: ignore[reportPrivateUsage]  # not under xdist
    assert plugin._worker_server_url(None, "gw0") is None  # pyright: ignore[reportPrivateUsage]  # SQLite under tmp_path
    assert plugin._worker_server_url("sqlite+aiosqlite:///x/test.db", "gw0") is None  # pyright: ignore[reportPrivateUsage]
    assert made == []
    assert plugin._worker_server_url(server, "gw1") == f"{server}_gw1"  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="Refusing"):  # guarded before any database is created
        plugin._worker_server_url("postgresql+asyncpg://u:pw@h/production", "gw1")  # pyright: ignore[reportPrivateUsage]
    assert made == [(server, "gw1")]


def test_worker_server_url_never_shows_an_unreadable_url() -> None:
    from bast.testing import pytest as plugin

    with pytest.raises(RuntimeError) as raised:
        plugin._worker_server_url("postgresql+asyncpg://u:pa@ss:SEKRET99@h/bast_test", "gw0")  # pyright: ignore[reportPrivateUsage]
    assert "SEKRET" not in str(raised.value)
    assert raised.value.__context__ is None


@pytest.mark.skipif(
    not os.environ.get("BAST_TEST_DATABASE_URL"), reason="needs a server database in BAST_TEST_DATABASE_URL"
)
def test_plugin_gives_each_xdist_worker_its_own_server_database(pytester: pytest.Pytester) -> None:
    tests = '''
import os, pytest

@pytest.mark.parametrize("n", range(8))
async def test_ids_start_at_one(client, bast_app, n):
    result = await client.call("make_gadget", {"name": "cog"}, via="internal")
    assert result.data["id"] == 1
    assert bast_app.database.engine.url.database.endswith("_" + os.environ["PYTEST_XDIST_WORKER"])
'''
    project(pytester, tests=tests)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "xdist", "-n", "2")
    result.assert_outcomes(passed=8)


def test_plugin_settings_are_the_test_environment(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    # An app with `auth` and none of the sign-in protections starts under the plugin, wherever its suite runs:
    # `bast_settings` is `APP_ENV=test` (17tnw2bv6un), not the production default.
    monkeypatch.delenv("APP_ENV", raising=False)
    app = APP.replace('features=("database", "mcp")', 'features=("database", "auth", "mcp")')
    tests = '''
async def test_starts(bast_app):
    assert bast_app.settings.app_env == "test"
'''
    project(pytester, tests=tests)
    pytester.makepyfile(app=app)
    pytester.runpytest_subprocess("-p", "no:cacheprovider").assert_outcomes(passed=1)
