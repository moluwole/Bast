"""File storage: put, read, stream and delete files on a disk, and hand out expiring links.

With the `storage` feature on, `disk()` is the default disk (`STORAGE_DISK`), or a named one from
`config/storage.py`; inside a context acting in an organization it is that organization's view
(files under `org-<id>/`, see `bast.storage.disks`)::

    from bast.storage import disk

    await disk().put("reports/q1.csv", data, content_type="text/csv")
    link = await disk().download_link("reports/q1.csv")

A disk implements the `Disk` protocol (`bast.storage.base`); `bast.storage.testing.DiskContract`
is the test suite any disk can run. Importing this package needs no optional extra.
"""

from bast.storage.base import Disk, StoredFile, UploadLink
from bast.storage.disks import DiskView, close, disk
from bast.storage.paths import clean_path

__all__ = ["Disk", "DiskView", "StoredFile", "UploadLink", "clean_path", "close", "disk"]
