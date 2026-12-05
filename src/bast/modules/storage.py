"""The `storage` feature: named disks (built and checked at startup), `bast.storage.disk()`, and the
routes that serve local disks' signed links."""

from typing import TYPE_CHECKING, Final, override

from bast.hooks import Hooks
from bast.modules import Module

if TYPE_CHECKING:
    from bast.app import Bast


class StorageModule(Module):
    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.config import load_storage_config
        from bast.storage.disks import build_disks
        from bast.storage.links import storage_key, storage_keys
        from bast.storage.routes import storage_routes

        # As mail and the schedule do: read `config/storage.py` from the app's config package; features
        # given in code without one read none (no file is imported from the working directory).
        package = app.config_package
        config = load_storage_config(package) if package is not None else None
        # a bad disk stops startup here
        disks = build_disks(app.settings, config, key=storage_key(), verify_keys=storage_keys()[1:])
        hooks.storage = disks
        local = disks.local_disks()
        if local:
            hooks.routes = (*hooks.routes, *storage_routes(local))
        hooks.shutdown = (*hooks.shutdown, disks.close)


MODULE: Final = StorageModule(name="storage", imports=("bast.storage",))
