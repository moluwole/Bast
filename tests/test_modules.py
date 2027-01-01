"""Feature modules: validating the feature list at `Bast(...)`, and reading it from `config/app.py`."""

import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from bast import Action, Bast, Context, Settings
from bast.config import load_features
from bast.errors import ConfigurationError
from bast.modules import FEATURES, resolve

CONFIG_MODULES = ("config", "config.app")
KEY = SecretStr("modules-tests-secret-key-at-least-32-bytes")


@pytest.fixture(autouse=True)
def _forget_config_package() -> Iterator[None]:
    """Ruling R3: a `config` package a test writes must not outlive it (nor meet an earlier one)."""
    for name in CONFIG_MODULES:
        sys.modules.pop(name, None)
    try:
        yield
    finally:
        for name in CONFIG_MODULES:
            sys.modules.pop(name, None)


def _write_config(root: Path, source: str) -> None:
    (root / "config").mkdir()
    (root / "config" / "__init__.py").write_text("")
    (root / "config" / "app.py").write_text(source)


# --- validation order: unknown names, dependencies, packages, settings ----------------------------


def test_unknown_feature_is_named(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"'databse'.*database, auth, organizations, audit, jobs, mail"):
        Bast(features=["databse"], settings=settings)


def test_missing_dependency_is_named(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="'audit' needs 'database'"):
        Bast(features=["audit"], settings=settings)


def test_missing_dependency_says_where_to_add_it(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match=r"'organizations' needs 'auth': add it to features in config/app\.py"):
        resolve(["database", "organizations"], settings)


def test_auth_does_not_need_organizations(settings: Settings) -> None:
    assert resolve(["database", "auth"], settings) == {"database", "auth"}


def test_missing_setting_is_named() -> None:
    with pytest.raises(ConfigurationError, match="DATABASE_URL"):
        Bast(features=["database"], settings=Settings())


def test_missing_app_key_is_named() -> None:
    settings = Settings(database_url="sqlite+aiosqlite://")
    with pytest.raises(ConfigurationError, match="APP_KEY is not set"):
        Bast(features=["database", "auth", "organizations"], settings=settings)


def test_short_app_key_is_refused() -> None:
    settings = Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr("too-short"))
    with pytest.raises(ConfigurationError, match="APP_KEY must be at least 32 bytes"):
        resolve(["database", "auth", "organizations"], settings)


def test_smtp_mail_needs_host_at_startup(settings: Settings, fresh_process: None) -> None:
    """The mailers are checked as the mail module installs, so building the app raises."""
    with pytest.raises(ConfigurationError, match="MAIL_MAILER=smtp needs MAIL_HOST"):
        Bast(features=["mail"], settings=settings.model_copy(update={"mail_mailer": "smtp"}))
    resolve(["mail"], Settings(mail_mailer="smtp"))  # resolve no longer special-cases smtp
    assert resolve(["mail"], Settings()) == {"mail"}  # the console mailer needs nothing


def test_missing_package_names_the_extra(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)  # simulate not installed
    with pytest.raises(ConfigurationError, match=r"pip install 'Bast\[database\]'"):
        Bast(features=["database"], settings=settings)


def test_missing_auth_package_names_the_extra(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setitem(sys.modules, "argon2", None)
    with pytest.raises(ConfigurationError, match=r"'auth' needs: pip install 'Bast\[auth\]'"):
        resolve(["database", "auth", "organizations"], settings)


@pytest.mark.parametrize(
    ("url", "driver", "extra"),
    [("postgresql+asyncpg://u@h/db", "asyncpg", "postgres"), ("sqlite+aiosqlite://", "aiosqlite", "sqlite")],
)
def test_missing_driver_names_the_extra(monkeypatch: pytest.MonkeyPatch, url: str, driver: str, extra: str) -> None:
    monkeypatch.setitem(sys.modules, driver, None)
    with pytest.raises(ConfigurationError, match=rf"pip install 'Bast\[{extra}\]'"):
        resolve(["database"], Settings(database_url=url))


@pytest.mark.parametrize(
    ("url", "driver", "extra"),
    [
        ("mysql+asyncmy://u@h/db", "asyncmy", "mysql"),
        ("mariadb+asyncmy://u@h/db", "asyncmy", "mysql"),
        ("mssql+aioodbc://u@h/db", "aioodbc", "mssql"),
        ("oracle+oracledb://u@h/db", "oracledb", "oracle"),
    ],
)
def test_driver_hints_for_new_dialects(monkeypatch: pytest.MonkeyPatch, url: str, driver: str, extra: str) -> None:
    monkeypatch.setitem(sys.modules, driver, None)
    with pytest.raises(ConfigurationError, match=rf"pip install 'Bast\[{extra}\]'"):
        resolve(["database"], Settings(database_url=url))


def test_aiomysql_says_to_install_aiomysql_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """No extra installs aiomysql (Bast[mysql] installs asyncmy): the message names the package (G2, QA H7)."""
    monkeypatch.setitem(sys.modules, "aiomysql", None)
    with pytest.raises(ConfigurationError) as refused:
        resolve(["database"], Settings(database_url="mysql+aiomysql://u@h/db"))
    message = str(refused.value)
    assert "pip install aiomysql" in message and "Bast[mysql]" in message and "asyncmy" in message
    assert "pip install 'Bast[mysql]'" not in message


def test_packages_are_checked_before_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)
    with pytest.raises(ConfigurationError, match=r"Bast\[database\]"):
        resolve(["database"], Settings())  # DATABASE_URL is missing too: the package comes first


def test_features_must_be_names_not_a_string(settings: Settings) -> None:
    with pytest.raises(ConfigurationError, match="list of feature names"):
        Bast(features="database", settings=settings)


def test_all_features_resolve(settings: Settings) -> None:
    # `jobs`, `rate_limits`, `realtime` and `cache` need no Redis; `oauth` needs its consent page
    memory = settings.model_copy(
        update={
            "queue_driver": "memory",
            "rate_limit_store": "memory",
            "realtime_broker": "memory",
            "cache_store": "memory",
            "oauth_consent_url": "https://app.example.com/connect",
        }
    )
    assert resolve(FEATURES, memory) == frozenset(FEATURES)


def test_database_url_without_database_feature_warns(caplog: pytest.LogCaptureFixture, fresh_process: None) -> None:
    with caplog.at_level(logging.WARNING, logger="bast"):
        Bast(features=[], settings=Settings(database_url="sqlite+aiosqlite://"))
    assert "DATABASE_URL is set but the 'database' feature is off" in caplog.text


def test_model_without_database_feature_is_refused(settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="Gadget needs the 'database' feature"):
        Bast(modules=["tests.apps.with_model"], features=[], settings=settings)


def test_action_requires_must_name_features() -> None:
    with pytest.raises(ConfigurationError, match=r"Misspelt\.requires must be a tuple of feature names"):

        class Misspelt(Action):
            """Need a feature that does not exist."""

            policy = "public"
            requires = ("databse",)

            async def handle(self, ctx: Context) -> None:
                return None


# --- config/app.py --------------------------------------------------------------------------------


def test_features_read_from_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    _write_config(tmp_path, 'features = ["mail"]\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    assert Bast(settings=Settings()).features == {"mail"}


def test_config_package_is_found_in_the_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, 'features = ("mail",)\n')
    monkeypatch.chdir(tmp_path)  # not on sys.path: the working directory is searched too
    assert load_features() == ("mail",)
    assert str(tmp_path) not in sys.path


def test_no_config_means_kernel_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    monkeypatch.chdir(tmp_path)
    assert Bast(settings=Settings()).features == frozenset()


def test_app_modules_without_config_warn_every_feature_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fresh_process: None
) -> None:
    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger="bast"):
        assert Bast(modules=["tests.apps.bare"], settings=Settings()).features == frozenset()
    (record,) = [r for r in caplog.records if "config/app.py" in r.getMessage()]
    assert str(tmp_path) in record.getMessage()
    assert "every feature is off" in record.getMessage()


def test_no_warning_when_config_is_found_or_features_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fresh_process: None
) -> None:
    _write_config(tmp_path, "features = []\n")
    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger="bast"):
        Bast(modules=["tests.apps.bare"], settings=Settings())
        Bast(modules=["tests.apps.bare"], features=[], settings=Settings())
    assert "config/app.py" not in caplog.text


def test_no_warning_without_app_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fresh_process: None
) -> None:
    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger="bast"):
        Bast(settings=Settings())
    assert "config/app.py" not in caplog.text


def test_config_without_features_means_kernel_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, "name = 'shop'\n")
    monkeypatch.chdir(tmp_path)
    assert load_features() == ()


@pytest.mark.parametrize("source", ['features = "mail"\n', "features = ['mail', 3]\n", "features = None\n"])
def test_config_features_must_be_a_list_of_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    _write_config(tmp_path, source)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match=r"config/app\.py.*features"):
        load_features()


def test_unknown_feature_in_config_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, 'features = ["databse"]\n')
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match="'databse'"):
        Bast(settings=Settings())


def test_unknown_scheme_passes_through_without_a_hint() -> None:
    assert resolve(["database"], Settings(database_url="cockroachdb+asyncpg://u@h/db")) == frozenset({"database"})
