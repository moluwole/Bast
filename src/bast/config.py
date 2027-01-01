"""The project's own configuration package: `config/app.py` says which feature modules are on.

    # config/app.py
    features = ["database", "auth", "organizations", "audit", "mail"]

`Bast()` reads it when it is not given `features` (and `middleware`, `action_middleware`, `public_ids`
and `doors`, each when not given, from the same package). Without a `config` package (or without
`config/app.py`, or without `features` in it) every module is off: a kernel-only app.

Every `config/<name>.py` (app, schedule, mail, storage, rate_limits, cache) is imported through
`load_config_module`; each loader reads and checks its own names from the module it returns.
"""

import importlib
import importlib.util
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast.jobs.schedule import Schedule
    from bast.rate_limits import RateLimit
    from bast.search.config import SearchConfig


def load_features(config_package: str = "config") -> tuple[str, ...]:
    """The `features` of `<config_package>.app`, found on `sys.path` or in the working directory;
    `()` when there is no such module. They must be a list or tuple of names."""
    features = find_features(config_package)
    return () if features is None else features


def find_features(config_package: str = "config") -> tuple[str, ...] | None:
    """As `load_features`, but `None` when there is no `<config_package>.app` to read."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    features: object = getattr(app_config, "features", ())
    if not isinstance(features, list | tuple) or not all(
        isinstance(name, str) for name in cast("list[object] | tuple[object, ...]", features)
    ):
        where = f"{config_package.replace('.', '/')}/app.py"
        raise ConfigurationError(f"{where}: features must be a list of feature names, got {features!r}")
    return tuple(cast("list[str] | tuple[str, ...]", features))


def find_public_ids(config_package: str = "config") -> str | None:
    """`public_ids` of `<config_package>.app`: the name of the field that is every model's public id
    (`bast.models.ids`); None when it is absent, or there is no such module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "public_ids", None)
    if value is not None and (not isinstance(value, str) or not value.isidentifier()):
        where = f"{config_package.replace('.', '/')}/app.py"
        raise ConfigurationError(f"{where}: public_ids must be the name of a field (such as \"uid\"), got {value!r}")
    return value


def find_doors(config_package: str = "config") -> object | None:
    """`doors` of `<config_package>.app` as the file has it (checked by `bast.doors.checked_doors` when the app is
    built): which of the REST and GraphQL doors the app serves. None when it is absent, or there is no such module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "doors", None)
    return value


def find_after_actions(config_package: str = "config") -> object | None:
    """`after_actions` of `<config_package>.app` as the file has it (checked by `bast._after_actions.after_actions`
    when the app is built): the app's after-action hooks. None when it is absent, or there is no such module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "after_actions", None)
    return value


def find_error_report_hook(config_package: str = "config") -> object | None:
    """`error_report_hook` of `<config_package>.app` as the file has it (checked by `bast.error_reports.handler` when
    the app is built): the app's say in each error event. None when it is absent, or there is no such module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "error_report_hook", None)
    return value


def find_auth_actions(config_package: str = "config") -> object | None:
    """`auth_actions` of `<config_package>.app` as the file has it (checked by `bast.auth.switch` when the app is
    built): which of Bast's built-in auth actions the app serves. None when it is absent, or there is no such
    module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "auth_actions", None)
    return value


def find_organization_actions(config_package: str = "config") -> object | None:
    """`organization_actions` of `<config_package>.app` as the file has it (checked by `bast.auth.switch` when the app
    is built): which of Bast's built-in organization actions the app serves. None when it is absent, or there is no
    such module."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None
    value: object = getattr(app_config, "organization_actions", None)
    return value


def find_middleware(config_package: str = "config") -> tuple[tuple[object, ...] | None, tuple[object, ...] | None]:
    """`(middleware, action_middleware)` of `<config_package>.app`, found as `find_features` finds it;
    each `None` when the name is absent (or there is no such module). Each must be a list or tuple;
    its entries are checked when the app is built."""
    app_config = load_config_module("app", config_package)
    if app_config is None:
        return None, None
    where = f"{config_package.replace('.', '/')}/app.py"

    def read(name: str) -> tuple[object, ...] | None:
        if not hasattr(app_config, name):
            return None
        entries: object = getattr(app_config, name)
        if not isinstance(entries, list | tuple):
            raise ConfigurationError(f"{where}: {name} must be a list, got {entries!r}")
        return tuple(cast("list[object] | tuple[object, ...]", entries))

    return read("middleware"), read("action_middleware")


def load_schedule(config_package: str = "config") -> "tuple[Schedule, ...]":
    """The `schedule` list of `<config_package>.schedule` (recurring jobs), found as `find_features`
    finds `config/app.py`; `()` when there is no such module. Not yet checked: see `check_schedule`."""
    from bast.jobs.schedule import Schedule

    module = load_config_module("schedule", config_package)
    if module is None:
        return ()
    entries: object = getattr(module, "schedule", None)
    if not isinstance(entries, list | tuple) or not all(
        isinstance(entry, Schedule) for entry in cast("list[object] | tuple[object, ...]", entries)
    ):
        raise ConfigurationError(
            f"{config_package.replace('.', '/')}/schedule.py: schedule must be a list of Schedule entries"
        )
    return tuple(cast("list[Schedule] | tuple[Schedule, ...]", entries))


def load_mail_config(config_package: str = "config") -> dict[str, dict[str, Any]] | None:
    """The `mailers` of `<config_package>.mail` (`config/mail.py`), found like `config/app.py`;
    `None` when there is no such file. Each mailer is a dict of options with a `transport` name."""
    mail_config = load_config_module("mail", config_package)
    if mail_config is None:
        return None
    where = f"{config_package.replace('.', '/')}/mail.py"
    if not hasattr(mail_config, "mailers"):
        raise ConfigurationError(f"{where}: define mailers, a dict of mailer name to its options")
    mailers: object = mail_config.mailers
    if not isinstance(mailers, dict):
        raise ConfigurationError(f"{where}: define mailers, a dict of mailer name to its options, got a {type(mailers).__name__}")
    for name, options in cast("dict[object, object]", mailers).items():
        if not isinstance(name, str) or not isinstance(options, dict):
            raise ConfigurationError(f"{where}: mailers must map each mailer name to a dict of options (at {name!r})")
    return cast("dict[str, dict[str, Any]]", mailers)


def load_storage_config(config_package: str = "config") -> dict[str, dict[str, Any]] | None:
    """The `disks` of `<config_package>.storage` (`config/storage.py`), found like `config/app.py`;
    `None` when there is no such file. Each disk is a dict of options with a `driver` name (checked,
    with the disk names, when the disks are built: `bast.storage.disks.build_disks`)."""
    storage_config = load_config_module("storage", config_package)
    if storage_config is None:
        return None
    where = f"{config_package.replace('.', '/')}/storage.py"
    disks: object = getattr(storage_config, "disks", None)
    if not isinstance(disks, dict):
        raise ConfigurationError(f"{where}: define disks, a dict of disk name to its options")
    if not all(isinstance(options, dict) for options in cast("dict[object, object]", disks).values()):
        raise ConfigurationError(f"{where}: disks must map each disk name to a dict of options")
    return cast("dict[str, dict[str, Any]]", disks)


def load_config_module(name: str, config_package: str = "config") -> ModuleType | None:
    """The module `<config_package>.<name>` (`config/<name>.py`), found on `sys.path` or in the working
    directory; `None` when the package or the module does not exist. The one place the app's config
    files are imported, so each loader reads its own names from what this returns."""
    importlib.invalidate_caches()  # a config package or file created since the last import is found
    with _working_directory_importable():
        if not _exists(config_package) or not _exists(f"{config_package}.{name}"):
            return None
        return importlib.import_module(f"{config_package}.{name}")


def _exists(module: str) -> bool:
    if module in sys.modules:
        return sys.modules.get(module) is not None  # None: imports of it are blocked
    try:
        return importlib.util.find_spec(module) is not None
    except ImportError:
        return False


@contextmanager
def _working_directory_importable() -> Generator[None]:
    """Put the working directory on `sys.path` while importing (a server started by a console
    script, such as `granian` or `bast`, does not have it there)."""
    cwd = os.getcwd()
    if cwd in sys.path or "" in sys.path:
        yield
        return
    sys.path.insert(0, cwd)
    try:
        yield
    finally:
        sys.path.remove(cwd)


def load_rate_limits_config(
    config_package: str = "config",
) -> "tuple[tuple[RateLimit, ...], dict[str, tuple[RateLimit, ...]]] | None":
    """The `default` limits (a tuple of `RateLimit`, default `()`) and `limits` (action name to a tuple of
    `RateLimit`, default `{}`) of `<config_package>.rate_limits` (`config/rate_limits.py`), found like
    `config/mail.py`; `None` when there is no such file."""
    from bast.rate_limits import RateLimit

    module = load_config_module("rate_limits", config_package)
    if module is None:
        return None
    where = f"{config_package.replace('.', '/')}/rate_limits.py"

    def limits_of(value: object, what: str) -> tuple[RateLimit, ...]:
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, RateLimit) for item in cast("list[object]", value)):
            raise ConfigurationError(f"{where}: {what} must be a tuple of RateLimit")
        return tuple(cast("list[RateLimit]", value))

    default = limits_of(getattr(module, "default", ()), "default")
    raw: object = getattr(module, "limits", {})
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{where}: limits must be a dict of action name to a tuple of RateLimit, got a {type(raw).__name__}")
    limits: dict[str, tuple[RateLimit, ...]] = {}
    for name, value in cast("dict[object, object]", raw).items():
        if not isinstance(name, str):
            raise ConfigurationError(f"{where}: limits must be keyed by action name (at {name!r})")
        limits[name] = limits_of(value, f"limits[{name!r}]")
    return default, limits


def load_cache_config(config_package: str = "config") -> dict[str, dict[str, Any]] | None:
    """The `stores` of `<config_package>.cache` (`config/cache.py`), found like `config/app.py`; `None` when
    there is no such file. Each store is a dict of options with a `driver` name (checked, with the store names,
    when the stores are built: `bast.cache.stores.build_stores`)."""
    cache_config = load_config_module("cache", config_package)
    if cache_config is None:
        return None
    where = f"{config_package.replace('.', '/')}/cache.py"
    stores: object = getattr(cache_config, "stores", None)
    if not isinstance(stores, dict):
        raise ConfigurationError(f"{where}: define stores, a dict of store name to its options")
    for name, options in cast("dict[object, object]", stores).items():
        if not isinstance(name, str) or not isinstance(options, dict):
            raise ConfigurationError(f"{where}: stores must map each store name to a dict of options (at {name!r})")
    return cast("dict[str, dict[str, Any]]", stores)


def load_ai_config(config_package: str = "config") -> dict[str, Any] | None:
    """The `providers`, `models` and the file-level `timeout`, `deadline` and `retries` of `<config_package>.ai`
    (`config/ai.py`), found like `config/app.py`; `None` when there is no such file. What each means is checked
    when the config is built (`bast.ai.config.build_config`)."""
    ai_config = load_config_module("ai", config_package)
    if ai_config is None:
        return None
    where = f"{config_package.replace('.', '/')}/ai.py"
    raw: dict[str, Any] = {}
    for name in ("providers", "models"):
        value: object = getattr(ai_config, name, None)
        if not isinstance(value, dict):
            raise ConfigurationError(f"{where}: define {name}, a dict of name to its options")
        raw[name] = value
    for name in ("timeout", "deadline", "retries"):
        if hasattr(ai_config, name):
            raw[name] = getattr(ai_config, name)
    return raw


def load_search_config(config_package: str = "config") -> "SearchConfig | None":
    """The `backend` and `language` of `<config_package>.search` (`config/search.py`), found like `config/app.py`;
    `None` when there is no such file. Either may be left out: no backend means `SEARCH_BACKEND` (else `database`),
    no language means `english`."""
    from bast.search.config import LANGUAGES, SearchConfig

    search_config = load_config_module("search", config_package)
    if search_config is None:
        return None
    where = f"{config_package.replace('.', '/')}/search.py"
    backend: object = getattr(search_config, "backend", None)
    language: object = getattr(search_config, "language", "english")
    if backend is not None and not isinstance(backend, str):
        raise ConfigurationError(f"{where}: backend must be a string (at {backend!r})")
    if not isinstance(language, str) or language not in LANGUAGES:
        raise ConfigurationError(f"{where}: language {language!r} is not one of {', '.join(LANGUAGES)}")
    return SearchConfig(backend=backend, language=language)
