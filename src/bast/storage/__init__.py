"""File storage: put, read, stream and delete files on a disk, and hand out expiring links.

With the `storage` feature on, `disk()` is the default disk (`STORAGE_DISK`), or a named one from
`config/storage.py`; inside a context acting in an organization it is that organization's view
(files under `org-<id>/`, see `bast.storage.disks`)::

    from bast.storage import disk

    await disk().put("reports/q1.csv", data, content_type="text/csv")
    link = await disk().download_link("reports/q1.csv")

A disk implements the `Disk` protocol (`bast.storage.disk`); `bast.storage.testing.DiskContract`
is the test suite any disk can run. Importing this package needs no optional extra.

Note: `bast.storage.disk` is the `disk()` function; import the protocol module's names with
`from bast.storage.disk import ...`.
"""

from bast.storage.disk import Disk, StoredFile, UploadLink
from bast.storage.disks import disk
from bast.storage.paths import clean_path

__all__ = ["Disk", "StoredFile", "UploadLink", "clean_path", "disk"]
