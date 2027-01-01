"""The feature modules an app turns on, and what each needs.

Every module is off by default. An app lists the ones it uses (`features` in `config/app.py`, or
`Bast(features=...)`), and `Bast(...)` checks the list with `resolve(features, settings)` before
importing anything, in this order:

1. every name is a known feature (`FEATURES`);
2. every module's dependencies are on (`organizations` needs `auth`, `auth`, `audit`, `reports` and `search`
   need `database`);
3. the Python packages a module needs are installed (and the driver `DATABASE_URL` names), else the
   message names the install extra (`pip install 'Bast[database]'`);
4. each module's settings (`DATABASE_URL`, `APP_KEY`, the SMTP mailer's host and sender).

Each problem is a `ConfigurationError` naming the feature, setting or extra to add. Then the app
imports the enabled modules' packages (`import_packages`) and, once the app's own modules are
imported, installs their hooks (`install_modules`), in `FEATURES` order.

The module definitions (`bast.modules.database`, ...) import nothing heavy at import time: a
disabled module's packages are never imported.
"""

import importlib
import importlib.util
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from bast import hooks as _hooks
from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.keys import check_keys
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast")

FEATURES: tuple[str, ...] = (
    "observability", "database", "auth", "organizations", "audit", "jobs", "mail", "storage", "notifications", "mcp",
    "oauth", "realtime", "views", "rate_limits", "cache", "reports", "ai", "search",
)
"""Every feature module, in the order they are checked and installed (`observability` first, so its middleware
is the outermost: the request id and the HTTP span cover the rest of the middleware; `views` before `rate_limits`,
so the limiter sees the page door's own actions; `rate_limits` after every other module with middleware, so the
limiter is the innermost feature action middleware; `oauth`, `cache`, `reports`, `ai` and `search` add none)."""

_WHERE: Final = "add it to features in config/app.py"


@dataclass(frozen=True)
class Module:
    """A feature module: its name, the features it needs, and the packages it needs installed."""

    name: str
    requires: tuple[str, ...] = ()
    packages: tuple[tuple[str, str], ...] = ()
    """(import name, install extra) of each third-party package the module needs."""
    imports: tuple[str, ...] = ()
    """Bast's own packages the module consists of, imported when it is on (registering its models,
    actions and policies)."""
    imports_with: tuple[tuple[str, str], ...] = ()
    """(feature, package) pairs: the package is also imported when that other feature is on (`mail` registers
    its job only with `jobs`, so a worker that never calls `send` still knows the job)."""
    driven_by: str = ""
    """What names the driver `drivers` returns (`DATABASE_URL`), for the install message."""

    def drivers(self, settings: Settings) -> tuple[tuple[str, str | None], ...]:
        """(import name, install extra) of the packages `settings` call for (a database or queue driver)."""
        return ()

    def check(self, settings: Settings) -> None:
        """Raise ConfigurationError, naming the setting, if `settings` lack what the module needs."""

    def install(self, app: "Bast", hooks: Hooks) -> None:
        """Plug the module into `app` and the pipeline `hooks` (which `app` installs once every
        enabled module has added its own)."""


def module(name: str) -> Module:
    """The definition of the feature module `name` (one of `FEATURES`)."""
    return importlib.import_module(f"bast.modules.{name}").MODULE


def resolve(features: Iterable[str], settings: Settings) -> frozenset[str]:
    """The enabled features, once each check above passes (see the module docstring)."""
    if isinstance(features, str):
        raise ConfigurationError(f"features must be a list of feature names, not the string {features!r}")
    names = list(features)
    for name in names:
        if name not in FEATURES:
            raise ConfigurationError(f"Unknown feature {name!r}: the features are {', '.join(FEATURES)}")
    enabled = frozenset(names)
    modules = [module(name) for name in FEATURES if name in enabled]

    for mod in modules:
        for needed in mod.requires:
            if needed not in enabled:
                raise ConfigurationError(f"'{mod.name}' needs '{needed}': {_WHERE}")

    for mod in modules:
        missing = [extra for package, extra in mod.packages if not _installed(package)]
        if missing:
            raise ConfigurationError(f"'{mod.name}' needs: pip install 'Bast[{missing[0]}]'")
        for package, extra in mod.drivers(settings):
            if not _installed(package):
                if extra is None:  # a driver no extra installs (aiomysql: Bast[mysql] has asyncmy)
                    raise ConfigurationError(
                        f"'{mod.name}' needs: pip install {package} ({mod.driven_by} uses {package}; "
                        f"Bast[mysql] installs asyncmy, not {package})"
                    )
                raise ConfigurationError(
                    f"'{mod.name}' needs: pip install 'Bast[{extra}]' ({mod.driven_by} uses {package})"
                )

    check_keys(settings)
    for mod in modules:
        mod.check(settings)

    if "database" not in enabled and settings.database_url is not None:
        logger.warning(
            "DATABASE_URL is set but the 'database' feature is off: nothing will use it "
            "(add 'database' to features in config/app.py to use it)"
        )
    return enabled


def import_packages(features: frozenset[str]) -> None:
    """Import the Bast packages of every enabled module (registering their models and actions)."""
    for name in FEATURES:
        if name in features:
            definition = module(name)
            for package in definition.imports:
                importlib.import_module(package)
            for feature, package in definition.imports_with:
                if feature in features:
                    importlib.import_module(package)


def install_modules(features: frozenset[str], app: "Bast") -> Hooks:
    """Have every enabled module install itself into `app` and a fresh `Hooks`; make those the
    process-wide hooks and return them."""
    hooks = Hooks(features=features)
    if "bast.jobs.runtime" in sys.modules:  # job instruments belong to the app that installed them: start clean
        sys.modules["bast.jobs.runtime"].set_instruments(None)
    for name in FEATURES:
        if name in features:
            module(name).install(app, hooks)
    _hooks.install(hooks)
    return hooks


def _installed(package: str) -> bool:
    if package in sys.modules:
        return sys.modules.get(package) is not None  # None: imports of it are blocked
    try:
        return importlib.util.find_spec(package) is not None
    except (ImportError, ValueError):
        return False
