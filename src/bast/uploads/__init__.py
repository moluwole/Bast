"""Uploads: the `Upload` parameter type and its `Accept` rules (`bast.uploads.upload`), and signed
references to files a client uploaded straight to a disk (`bast.uploads.references`)."""

from bast.uploads.upload import Accept, Upload

__all__ = ["Accept", "Upload"]
