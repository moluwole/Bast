"""The `storage` feature: named disks (built and checked at startup), `bast.storage.disk()`, and the
routes that serve local disks' signed links."""

import importlib
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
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
        _check_multipart(app)  # before any disk is built: nothing to close if it fails
        disks = build_disks(app.settings, config, key=storage_key(), verify_keys=storage_keys()[1:])
        hooks.storage = disks
        local = disks.local_disks()
        if local:
            hooks.routes = (*hooks.routes, *storage_routes(local))
        hooks.shutdown = (*hooks.shutdown, disks.close)


def _check_multipart(app: "Bast") -> None:
    """A served action taking an `Upload` accepts multipart bodies, parsed by python-multipart (the
    `storage` extra): ConfigurationError at startup when it is not installed."""
    uploads = sorted(spec.name for spec in app.specs if spec.upload_params)
    if not uploads:
        return
    try:
        importlib.import_module("python_multipart")
    except ImportError:
        raise ConfigurationError(
            f"The action {uploads[0]} takes an Upload, and multipart uploads need python-multipart: "
            "pip install 'Bast[storage]'"
        ) from None


MODULE: Final = StorageModule(name="storage", imports=("bast.storage",))
