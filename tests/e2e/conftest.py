"""End-to-end fixtures: the reference shop app (examples/shop), served over every door (REST, GraphQL, tools, internal).

The shared test domain (tests/support, ruling R7) declares models, actions and policies with the
same names as the shop (`Customer`, `Order`, `approve_order`, `orders.approve`, ...), and every
registry is process-wide. So this package imports the shop once, in registries of its own: the
package fixture sets the non-framework registrations aside, imports the shop, and restores
everything when the package's tests are done. The per-test registry snapshots (tests/conftest.py)
then restore to the shop's state after each test.
"""

import asyncio
import re
import sys
from collections.abc import Iterator
from types import ModuleType

import pytest
from pydantic import SecretStr

from bast import Settings, actions, events, policies
from bast.realtime import channels
from bast.database import engine as bast_db
from bast import settings as settings_module
from bast.models import registry as models_registry
from bast.models.base import Model
from bast.testing import ALL_DOORS, Via
from bast.testing.pytest import (  # the plugin's fixtures, loaded here: the repository's own conftest does not load the plugin
    _bast_clean_environment as _bast_clean_environment,  # pyright: ignore[reportPrivateUsage]
    _bast_worker_url as _bast_worker_url,  # pyright: ignore[reportPrivateUsage]
    _drop_all,  # pyright: ignore[reportPrivateUsage]
    bast_app as bast_app,
    bast_settings as bast_settings,
    client as client,
    jobs as jobs,
    mail as mail,
    storage as storage,
)

SECRET = SecretStr("e2e-tests-secret-key-at-least-32-bytes-long")
SHOP_PACKAGE = "examples.shop"


def _is_framework(module: str) -> bool:
    return module == "bast" or module.startswith("bast.")


def _framework_model(model: type[Model]) -> bool:
    return _is_framework(model.__module__)


def _framework_action(spec: actions.ActionSpec) -> bool:
    crud_model: type[Model] | None = getattr(spec.action_cls, "__bast_crud_model__", None)
    owner = crud_model.__module__ if crud_model is not None else spec.action_cls.__module__
    return _is_framework(owner)


def _forget_shop_modules() -> None:
    for name in [name for name in sys.modules if name == SHOP_PACKAGE or name.startswith(f"{SHOP_PACKAGE}.")]:
        del sys.modules[name]


@pytest.fixture(scope="package", autouse=True)
def shop() -> Iterator[ModuleType]:
    """`examples.shop.app`, imported in registries holding only Bast's own registrations and the shop's."""
    with (
        models_registry._registry_snapshot(keep=_framework_model),  # pyright: ignore[reportPrivateUsage]
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        channels._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        channels._topics.clear()  # pyright: ignore[reportPrivateUsage]
        for name, spec in list(actions.registry.items()):
            if not _framework_action(spec):
                del actions.registry[name]
        for name in list(policies._policies):  # pyright: ignore[reportPrivateUsage]
            if name not in policies._BUILTINS and name not in policies._DEFAULTS:  # pyright: ignore[reportPrivateUsage]
                del policies._policies[name]  # pyright: ignore[reportPrivateUsage]
        policies._scopes.clear()  # pyright: ignore[reportPrivateUsage]
        events._handlers.clear()  # pyright: ignore[reportPrivateUsage]
        for event, handlers in events._builtin_handlers.items():  # pyright: ignore[reportPrivateUsage]
            events._handlers[event] = list(handlers)  # pyright: ignore[reportPrivateUsage]

        # Importing the app module builds its module-level `app` from the settings: give it some.
        saved_settings = settings_module._settings  # pyright: ignore[reportPrivateUsage]
        settings_module.configure_settings(Settings(database_url="sqlite+aiosqlite://", app_key=SECRET, queue_driver="memory", realtime_broker="memory", mail_mailer="memory"))
        _forget_shop_modules()
        try:
            import examples.shop.app as shop_app

            yield shop_app
        finally:
            _forget_shop_modules()
            settings_module._settings = saved_settings  # pyright: ignore[reportPrivateUsage]
            bast_db.reset()


@pytest.fixture
def bast_app_factory(shop: ModuleType) -> str:
    """The plugin builds the shop with its `create_app` factory."""
    return "examples.shop.app:create_app"


@pytest.fixture(scope="module")
def _bast_server_tables() -> Iterator[set[str]]:  # pyright: ignore[reportUnusedFunction]
    """The plugin's, once per module instead of once per session: the shop and the notes project are two app
    shapes, and a server database's tables are made once per set."""
    created: set[str] = set()
    yield created
    if created:
        asyncio.run(_drop_all(sorted(created)))


@pytest.fixture(params=ALL_DOORS)
def door(request: pytest.FixtureRequest) -> Via:
    """The door a test calls through: every one the shop is served through."""
    return request.param


def token_in(body: str) -> str:
    """The token quoted in an invitation email."""
    found = re.search(r"token: (\S+)", body)
    assert found is not None, body
    return found.group(1)
