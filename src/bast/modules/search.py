"""The `search` feature: full-text search over the models that declare what to search.

Off, `bast.search` is never imported. Installing reads the backend (`SEARCH_BACKEND`, else `config/search.py`,
else `database`) and the language from `config/search.py`, installs the runtime, and adds the listeners that
index searchable records as they are written (`bast.search.indexing`). An unknown backend is refused, naming the
installed ones (`bast.search.drivers`); on an external backend, so is a model with both facets and a policy scope,
and so are a missing or short APP_KEY and a missing `cryptography` (its cursors are sealed).
With the `database` backend, startup checks the database can search (SQL Server needs its Full-Text Search
component), refuses when the search tables are missing (`panther search:migration`), and warns about each model whose
search declaration changed since its entries were built (`bast.search.state`). With `jobs`, `ReindexSearch` is
registered (`bast.search.reindex`)."""

from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class SearchModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.config import load_search_config
        from bast.search._runtime import SearchRuntime

        settings = app.settings
        package = app.config_package
        config = load_search_config(package) if package is not None else None
        where = f"{(package or 'config').replace('.', '/')}/search.py"
        # The environment wins over the file, as for the other features' settings.
        from_file = None if "search_backend" in settings.model_fields_set or config is None else config.backend
        backend = settings.search_backend if from_file is None else from_file
        runtime = SearchRuntime(backend=backend, language=config.language if config is not None else "english")
        try:
            driver = runtime.driver  # an unknown backend is refused now, naming the installed ones
        except ConfigurationError as error:
            raise ConfigurationError(f"{where}: {error}" if from_file is not None else str(error)) from None
        if driver.kind == "external":
            _check_cursor_sealing(app, backend)
            _refuse_scoped_facets(app, backend)
        from bast.search.indexing import install_listeners

        install_listeners()  # process-wide; each listener does nothing while no search runtime is installed
        hooks.search = runtime
        if driver.kind == "in_database":
            from bast.search.sql import startup_checks

            # Checked when the app starts serving (install is synchronous), on the app's own database.
            hooks.lifespans = (*hooks.lifespans, startup_checks(lambda: app.database.engine))


def _check_cursor_sealing(app: "Bast", backend: str) -> None:
    """An external backend's cursors are sealed (AES-GCM, `cryptography`) with a key from APP_KEY
    (`bast.search.results.seal_cursor`): without either, the app would start and fail the first search with a next
    page. The message names the setting or the package, never a key."""
    from bast.modules.auth import MIN_APP_KEY_BYTES
    from bast.search.results import aesgcm

    key = app.settings.app_key
    secret = "" if key is None else key.get_secret_value()
    if len(secret.encode()) < MIN_APP_KEY_BYTES:
        raise ConfigurationError(
            f"The {backend!r} search backend needs APP_KEY (at least {MIN_APP_KEY_BYTES} bytes): its cursors are "
            "sealed with a key derived from it (run `panther generate:key`, or set it in the environment or .env)"
        )
    aesgcm()  # ConfigurationError naming `pip install cryptography` when the package is missing


def _refuse_scoped_facets(app: "Bast", backend: str) -> None:
    """An external backend counts facets in its own index, which holds records the caller may not see: a model
    with both facets and a registered policy scope is refused (design 0005, section 11)."""
    from bast.models import registry
    from bast.policies import has_scopes

    for model in registry.models.values():
        spec = model.__bast__.search
        if spec is None or not spec.facets or not model.__bast__.enabled(app.features):
            continue
        if has_scopes(model):
            raise ConfigurationError(
                f"{model.__name__} declares facets in Meta.search and has a policy scope: the {backend!r} search "
                "backend counts facets in its own index, which would reveal records the scope hides. Remove the "
                "facets, or use the database backend"
            )


MODULE: Final = SearchModule(
    name="search", requires=("database",), imports=("bast.search",), imports_with=(("jobs", "bast.search.reindex"),)
)
