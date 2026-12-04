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


def test_disk_view_is_exported_and_is_what_disk_returns() -> None:
    from bast.storage.disks import DiskView

    assert bast.storage.DiskView is DiskView
    assert inspect.signature(bast.storage.disk).return_annotation in (DiskView, "DiskView")
    assert not hasattr(bast.storage.disks, "ScopedDisk")


def test_local_disk_takes_signing_key_and_url(tmp_path: object) -> None:
    from pathlib import Path

    from bast.storage.local import LocalDisk

    parameters = inspect.signature(LocalDisk).parameters
    assert "signing_key" in parameters and "url" in parameters
    assert "key" not in parameters and "base_url" not in parameters
    LocalDisk("local", Path(str(tmp_path)), url="http://x", signing_key=b"k" * 32)
