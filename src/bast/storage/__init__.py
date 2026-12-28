"""File storage: put, read, stream, copy and delete files on a disk, and hand out expiring links.

With the `storage` feature on, `disk()` is the default disk (`STORAGE_DISK`), or a named one from
`config/storage.py`; inside a context acting in an organization it is that organization's view
(files under `org-<id>/`). With the `organizations` feature on it fails closed (PolicyDenied) where
no organization can be told, and `disk(unscoped=True)` is the explicit way past that (see
`bast.storage.disks`). `close()` closes the app's disks, for scripts::

    from bast.storage import disk

    await disk().put("reports/q1.csv", data, content_type="text/csv")
    link = await disk().download_link("reports/q1.csv")

A disk implements the `Disk` protocol (`bast.storage.base`); `bast.storage.testing.DiskContract`
is the test suite any disk can run. Importing this package needs no optional extra.
"""

from bast.storage.base import Disk, FileChanged, FileInfo, StoredFile, UploadLink
from bast.storage.disks import DiskView, close, disk
from bast.storage.paths import clean_path
from bast.uploads.upload import Accept, Upload

__all__ = [
    "Accept", "Disk", "DiskView", "FileChanged", "FileInfo", "StoredFile", "Upload", "UploadLink", "clean_path",
    "close", "disk",
]
