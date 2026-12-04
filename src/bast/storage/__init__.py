"""File storage: put, read, stream and delete files on a disk, and hand out expiring links.

    from bast.storage.local import LocalDisk

    disk = LocalDisk("local", Path("storage"), base_url="http://localhost:8000", key=key)
    await disk.put("reports/q1.csv", data, content_type="text/csv")

A disk implements the `Disk` protocol (`bast.storage.disk`); `bast.storage.testing.DiskContract`
is the test suite any disk can run. Importing this package needs no optional extra.
"""

from bast.storage.disk import Disk, StoredFile, UploadLink
from bast.storage.paths import clean_path

__all__ = ["Disk", "StoredFile", "UploadLink", "clean_path"]
