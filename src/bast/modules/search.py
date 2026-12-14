"""The `search` feature: full-text search over the models that declare what to search, on the app's own database.

Off, `bast.search` is never imported. Installing reads the backend (`SEARCH_BACKEND`, else `config/search.py`,
else `database`) and the language from `config/search.py`, installs the runtime, and adds the listeners that
index searchable records as they are written (`bast.search.indexing`). With the `database` backend, startup checks the database can search (SQL Server needs its Full-Text Search component)."""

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
        from bast.search.config import BACKENDS
        from bast.search._runtime import SearchRuntime

        settings = app.settings
        package = app.config_package
        config = load_search_config(package) if package is not None else None
        where = f"{(package or 'config').replace('.', '/')}/search.py"
        # The environment wins over the file, as for the other features' settings.
        if "search_backend" in settings.model_fields_set or config is None or config.backend is None:
            backend = settings.search_backend
        else:
            backend = config.backend
            if backend not in BACKENDS:
                raise ConfigurationError(f"{where}: backend {backend!r} is not one of {', '.join(BACKENDS)}")
        from bast.search.indexing import install_listeners

        install_listeners()  # process-wide; each listener does nothing while no search runtime is installed
        hooks.search = SearchRuntime(backend=backend, language=config.language if config is not None else "english")
        if backend == "database":
            from bast.search.sql import startup_checks

            # Checked when the app starts serving (install is synchronous), on the app's own database.
            hooks.lifespans = (*hooks.lifespans, startup_checks(lambda: app.database.engine))


MODULE: Final = SearchModule(name="search", requires=("database",), imports=("bast.search",))
