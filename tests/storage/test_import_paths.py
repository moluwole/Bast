"""Where the storage names live: the protocol in `bast.storage.base`, `disk()` at `bast.storage.disk`."""

import importlib
import importlib.util
import inspect
from datetime import timedelta
from unittest import mock

import pytest

import bast.storage
from bast.storage import base
from bast.storage.disks import disk as disks_disk


def test_bast_storage_disk_is_only_the_function() -> None:
    assert bast.storage.disk is disks_disk and inspect.isfunction(bast.storage.disk)
    assert importlib.util.find_spec("bast.storage.disk") is None  # no module of that name any more


def test_import_as_gives_the_protocol_module() -> None:
    import bast.storage.base as module

    assert inspect.ismodule(module) and module.Disk is bast.storage.Disk


def test_patching_through_the_base_path_patches_what_the_code_reads() -> None:
    with mock.patch("bast.storage.base.MAX_LINK_LIFETIME", timedelta(hours=1)):
        with pytest.raises(ValueError):
            base.check_link_lifetime(timedelta(hours=2))
    base.check_link_lifetime(timedelta(hours=2))  # restored: 7 days again
