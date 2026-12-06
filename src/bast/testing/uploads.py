"""Uploads in tests: `TestFile`, a file `TestClient.call` sends as multipart, and `upload_reference`,
a file put on a disk with a reference to it, as an upload link would have given.

`TestFile` goes as a multipart file part over REST (the other inputs in the `_json` part) and as the
GraphQL multipart request spec over GraphQL. The MCP tool door takes references only, so a
`TestFile` there is a `ValueError`: use `upload_reference`, which works through every door.

Nothing here imports an optional dependency.
"""

import time
from dataclasses import dataclass

from bast._context import Actor


@dataclass(frozen=True)
class TestFile:
    """A file to send as an `Upload` input: its bytes, its content type and the client's filename.

    With no `filename` the action's `Upload.filename` is None; a `TestFile` with neither a filename
    nor any bytes is a browser's empty file input, which counts as not sent."""

    __test__ = False  # not a pytest test class

    content: bytes
    content_type: str
    filename: str | None = None


async def upload_reference(
    path: str,
    content: bytes,
    *,
    content_type: str,
    actor: Actor,
    organization_id: int | None,
    disk: str | None = None,
    max_bytes: int | None = None,
) -> str:
    """Put `content` at `path` in organization `organization_id`'s view of `disk` (the default disk for
    None; the disk itself, unscoped, for no organization) and answer a reference to it for `actor` in
    that organization, as an upload link made in their context would carry.

    It lasts `UPLOAD_REFERENCE_LIFETIME`; `max_bytes` defaults to `UPLOAD_MAX_BYTES`. The app's
    `storage` feature must be on (ConfigurationError otherwise; so is an APP_KEY under 32 bytes).
    ValueError for the anonymous actor, which never gets a reference, and for a bad `path`,
    `content_type` or `max_bytes`."""
    from bast.errors import ConfigurationError
    from bast.hooks import get_hooks
    from bast.settings import get_settings
    from bast.storage.base import check_content_type, check_max_bytes
    from bast.uploads.references import UploadClaim, make_reference

    if actor.type == "anonymous":
        raise ValueError("The anonymous actor never gets an upload reference: give a user, API key or system actor")
    settings = get_settings()
    limit = settings.upload_max_bytes if max_bytes is None else max_bytes
    check_max_bytes(limit)
    check_content_type(content_type)
    disks = get_hooks().storage
    if disks is None:
        raise ConfigurationError("This app has no storage: add 'storage' to features in config/app.py")
    raw = disks.get(disk)
    view = raw if organization_id is None else raw.for_organization(organization_id)
    await view.put(path, content, content_type=content_type)
    return make_reference(
        UploadClaim(
            disk=raw.name,
            path=view.disk_path(path),
            organization_id=organization_id,
            actor_type=actor.type,
            actor_id=actor.id,
            content_type=content_type,
            max_bytes=limit,
            expires=int(time.time()) + settings.upload_reference_lifetime,
        )
    )
