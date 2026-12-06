"""Turning an action's validated upload values into `Upload`s (the pipeline, before the policy).

A value is one of what `UploadValue` lets through:

- a reference string: its signature and expiry are checked, then that it was made for this
  context's organization and actor, that its disk exists, that the file has arrived, and that the
  file's content type and size are what the reference allows. Every failure but a missing file is
  the one message `INVALID_REFERENCE`, so a refusal says nothing about why;
- a `SpooledPart` (a multipart door made it);
- the stored form `{disk, path, organization_id}` (a job only): the path must lie in the job's
  organization's files (`org-<id>/`), or anywhere when the job has no organization and the
  `organizations` feature is off; the disk must exist and the file be there. Every failure is the
  one message `STORED_REFUSED`.

Then, for all three, the parameter's `Accept` rules. Every failure is `InvalidInput(message,
details={<field>: message})`; no message names a reference, a path or a disk.
"""

from typing import TYPE_CHECKING, Any, Final, cast

from bast.errors import InvalidInput
from bast.hooks import get_hooks
from bast.uploads.multipart import media_type
from bast.uploads.references import InvalidReference, read_reference
from bast.uploads.upload import INVALID_REFERENCE, PLACEHOLDER, Accept, SpooledPart, Upload, UploadParam

if TYPE_CHECKING:
    from bast._context import Context
    from bast.actions import ActionSpec
    from bast.storage.base import StoredFile
    from bast.storage.disks import DiskView

NOT_ARRIVED: Final = "The upload has not arrived"
STORED_REFUSED: Final = "The upload is not available to this job"
"""The one message for every refused stored form (a job's upload), whatever the reason."""
TOO_LARGE: Final = "The upload is too large"
NOT_ACCEPTED: Final = "The upload's content type is not accepted"


class _Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def resolve_uploads(spec: "ActionSpec", values: dict[str, Any], ctx: "Context", *, job: bool) -> dict[str, Any]:
    """`values` with each upload parameter's value replaced by its `Upload` (a list of them for
    `list[Upload]`; None stays None). `job`: the values came from a job envelope, so the stored form
    is allowed. InvalidInput on the first value refused."""
    if not spec.upload_params:
        return values
    resolved = dict(values)
    for name, param in spec.upload_params.items():
        value = values.get(name)
        try:
            if param.many:
                items: list[Any] = list(value or [])
                resolved[name] = [await _resolve(item, param, ctx, job=job) for item in items]
            elif value is not None:
                resolved[name] = await _resolve(value, param, ctx, job=job)
        except _Refused as refused:
            raise InvalidInput(refused.message, details={name: refused.message}) from None
    return resolved


def audit_forms(spec: "ActionSpec", resolved: dict[str, Any]) -> dict[str, Any]:
    """The audited form of each resolved upload parameter: `Upload.audit_form()` (a list of them for
    `list[Upload]`; None stays None)."""
    forms: dict[str, Any] = {}
    for name, param in spec.upload_params.items():
        value = resolved.get(name)
        if param.many:
            uploads: list[Upload] = value or []
            forms[name] = [item.audit_form() for item in uploads]
        else:
            forms[name] = None if value is None else value.audit_form()
    return forms


def stored_audit_forms(spec: "ActionSpec", values: dict[str, Any]) -> dict[str, Any]:
    """The audited form of each upload input of a job before it is resolved: where the job's file
    is, `{"upload": {"disk", "path"}}`, from the stored form in its envelope (never a token), so
    an attempt that fails before the file is read still says which file it was. Any other value
    shows as `"[upload]"`; None stays None."""
    forms: dict[str, Any] = {}
    for name, param in spec.upload_params.items():
        value = values.get(name)
        if param.many and isinstance(value, list):
            forms[name] = [_stored_audit_form(item) for item in cast(list[Any], value)]
        elif value is not None:
            forms[name] = _stored_audit_form(value)
    return forms


def _stored_audit_form(value: Any) -> Any:
    if not isinstance(value, dict):
        return PLACEHOLDER
    stored = cast(dict[str, Any], value)
    disk, path = stored.get("disk"), stored.get("path")
    if isinstance(disk, str) and isinstance(path, str):
        return {"upload": {"disk": disk, "path": path}}
    return PLACEHOLDER


async def _resolve(value: Any, param: UploadParam, ctx: "Context", *, job: bool) -> Upload:
    if isinstance(value, str):
        upload = await _from_reference(value, ctx)
    elif isinstance(value, SpooledPart):
        upload = Upload._from_spool(value)  # pyright: ignore[reportPrivateUsage]
    elif job and isinstance(value, dict):
        upload = await _from_stored(value, ctx)  # pyright: ignore[reportUnknownArgumentType]
    else:  # the input model lets nothing else through
        raise _Refused(INVALID_REFERENCE)
    _check_accept(upload, param.accept)
    return upload


async def _from_reference(token: str, ctx: "Context") -> Upload:
    try:
        claim = read_reference(token)
    except InvalidReference:
        raise _Refused(INVALID_REFERENCE) from None
    if (
        claim.organization_id != ctx.organization_id
        or claim.actor_type != ctx.actor.type
        or claim.actor_id != ctx.actor.id
    ):
        raise _Refused(INVALID_REFERENCE)
    raw = _raw_disk(claim.disk)
    info = await _info(raw, claim.path)
    if info.content_type != claim.content_type or info.size > claim.max_bytes:
        raise _Refused(INVALID_REFERENCE)
    return _upload(raw, claim.path, claim.organization_id, info)


async def _from_stored(value: dict[str, Any], ctx: "Context") -> Upload:
    try:
        return await _stored_upload(value, ctx)
    except _Refused:
        raise _Refused(STORED_REFUSED) from None


async def _stored_upload(value: dict[str, Any], ctx: "Context") -> Upload:
    from bast.storage.paths import clean_path

    organization_id = ctx.organization_id
    path: str = value["path"]
    if value["organization_id"] != organization_id:
        raise _Refused(STORED_REFUSED)
    try:
        clean_path(path)
    except (TypeError, ValueError):
        raise _Refused(STORED_REFUSED) from None
    if organization_id is None:
        if "organizations" in get_hooks().features:
            raise _Refused(STORED_REFUSED)
    elif not path.startswith(f"org-{organization_id}/"):
        raise _Refused(STORED_REFUSED)
    raw = _raw_disk(value["disk"])
    return _upload(raw, path, organization_id, await _info(raw, path))


def _raw_disk(name: str) -> "DiskView":
    """The disk `name` itself (unscoped); a refusal when the app has no such disk."""
    disks = get_hooks().storage
    if disks is None or name not in disks.names:
        raise _Refused(INVALID_REFERENCE)
    return disks.get(name)


async def _info(raw: "DiskView", path: str) -> "StoredFile":
    """What `raw` holds at the full disk `path`: its size and content type, now."""
    try:
        return await raw.info(path)
    except FileNotFoundError:
        raise _Refused(NOT_ARRIVED) from None
    except ValueError:  # a path the disk refuses
        raise _Refused(INVALID_REFERENCE) from None


def _upload(raw: "DiskView", path: str, organization_id: int | None, info: "StoredFile") -> Upload:
    """The file at `path` on `raw`, checked at `info.size` bytes; saved copies go to the
    organization's view."""
    view = raw if organization_id is None else raw.for_organization(organization_id)
    content_type = info.content_type or "application/octet-stream"
    return Upload._from_disk(raw, path, view=view, content_type=content_type, size=info.size)  # pyright: ignore[reportPrivateUsage]


def _check_accept(upload: Upload, accept: Accept | None) -> None:
    if accept is None:
        return
    # The media type only (ruling): `text/csv; charset=utf-8` and `Text/CSV` are `text/csv`.
    if accept.content_types and media_type(upload.content_type) not in {
        media_type(content_type) for content_type in accept.content_types
    }:
        raise _Refused(NOT_ACCEPTED)
    if accept.max_bytes is not None and upload.size > accept.max_bytes:
        raise _Refused(TOO_LARGE)

