"""Named disks, built once at startup, and the organization-scoped view code gets from `disk()`.

Without `config/storage.py` the disks come from the settings: `local` (a `LocalDisk` in
`STORAGE_ROOT`) and, when `STORAGE_DISK=spaces`, `spaces` too (DigitalOcean Spaces, from the
`SPACES_*` settings). With it, every disk in `disks` is built::

    # config/storage.py
    from bast.settings import get_settings

    settings = get_settings()

    disks = {
        "local": {"driver": "local", "root": "storage"},
        "media": {"driver": "s3", "bucket": "media", "region": "nyc3", "acl": "private",
                  "endpoint": "https://nyc3.digitaloceanspaces.com",
                  "key": settings.spaces_key, "secret": settings.spaces_secret},
    }

and `STORAGE_DISK` names the default. Read credentials through `get_settings()`: a config file sees
only real environment variables in `os.environ`, not `.env`. Options: `local` takes `root` (required; relative to the
working directory at startup) and `url` (where its links point; `APP_URL` by default); `s3` takes
`bucket` (required), `region`, `key`, `secret`, `token`, `endpoint`, `path_style`, `profile`,
`timeout`, `acl`, `presigned_post` and `public_endpoint` (see `bast.storage.s3.S3Disk`; a `SecretStr` is accepted for the credentials). A disk name
is part of link URLs, so it is 1 to 64 ASCII letters, digits, `_` or `-`, starting with a letter or
digit. A bad name, a missing, unknown or mistyped option, an unknown driver or default, the `s3`
extra not installed, or a local disk without an APP_KEY of at least 32 bytes (its links are signed
with a key derived from it) raises ConfigurationError at startup naming what to add. No error, repr
or log line shows an option's value; a disk name, driver or STORAGE_DISK value is repeated only
when it is name-shaped.

Plain-http S3 endpoints (a storage server in a local Compose network, `http://s3:8333`) are refused
except to this machine. In development, STORAGE_ALLOW_HTTP_ENDPOINT=true allows them for every s3
disk and the `spaces` disk, and only with DEBUG=true: set without it, startup refuses. A disk's
`public_endpoint` (SPACES_PUBLIC_ENDPOINT for `spaces`) is the address its presigned links point at,
for a browser that reaches the server differently from the app (`http://localhost:8333`); it follows
the same https rule.

Organization scoping: `disk()` inside a context acting in an organization returns that
organization's view (`DiskView`), which stores every path under `org-<id>/` and gives out links
only to paths there. A path is cleaned (`bast.storage.paths.clean_path`) before the prefix is added,
so `..`, a leading `/`, backslashes, control characters and percent-escapes are refused, and
`org-2/x` in organization 1 is `org-1/org-2/x`. A job runs in the organization it was queued in, so
a job queued in organization 1 (or by a `per_organization` schedule entry) writes under `org-1/`.

With the `organizations` feature on, `disk()` fails closed (PolicyDenied) where it cannot tell
whose files are meant: with no context at all (event handlers, which run after the commit with
none, and bare scripts), in a context that came through a door (REST, GraphQL, a tool) without
an organization, such as a public action, and in any context acting as the anonymous actor without
an organization (a `bast.context(actor=ANONYMOUS)`, a job queued anonymously). A context code opens
itself (`bast.context(...)`, usually with a system actor) or a job queued with no organization by
anyone else gets the disk itself, unscoped. Never take the id for `for_organization(id)`, or the
organization of a context you open, from request input; and a job queued from a request without an
organization runs unscoped, so it must not take paths from client input. The explicit ways out:
`disk(name, unscoped=True)` is the whole disk, paths as given, and `.for_organization(id)` on it is
one organization's view. So an event handler uses `disk(unscoped=True).for_organization(payload_org)`
or opens a `bast.context(...)` in the organization. A view cannot be switched to another
organization. Without the `organizations` feature nothing is scoped and nothing is refused.
"""

import dataclasses
import importlib
import logging
import re
from collections.abc import AsyncIterable, AsyncIterator, Mapping, Sequence
from datetime import timedelta
from os import PathLike
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from pydantic import SecretStr

from bast._missing_organization import refuse
from bast._net import endpoint_allowed, endpoint_refusal
from bast.errors import ConfigurationError, MissingContextError, PolicyDenied, logged
from bast.settings import DEFAULT_APP_URL, Settings
from bast.storage.base import DEFAULT_LINK_LIFETIME, Disk, FileInfo, StoredFile, UploadLink, check_max_bytes
from bast.storage.local import LocalDisk
from bast.storage.paths import clean_path

logger = logging.getLogger("bast.storage")

DISK_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
"""What a disk name may be: it is a URL path segment of every local link."""
MIN_REFERENCE_LIFETIME: Final = 60
MAX_REFERENCE_LIFETIME: Final = 7 * 24 * 60 * 60
"""The range of UPLOAD_REFERENCE_LIFETIME, in seconds (a minute to 7 days)."""
DRIVERS: Final = ("local", "s3")
WHERE: Final = "config/storage.py"
SETTINGS_DISKS: Final = ("local", "spaces")
"""The disks STORAGE_DISK may name without `config/storage.py`."""

_LOCAL_OPTIONS: Final = frozenset({"root", "url"})
_S3_OPTIONS: Final[dict[str, tuple[type, ...]]] = {
    "bucket": (str,),
    "region": (str,),
    "key": (str, SecretStr),
    "secret": (str, SecretStr),
    "token": (str, SecretStr),
    "endpoint": (str,),
    "path_style": (bool,),
    "profile": (str,),
    "timeout": (int, float),
    "acl": (str,),
    "presigned_post": (bool,),
    "public_endpoint": (str,),
}
_SPACES_REGION: Final = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class DiskView:
    """A disk as code acting in one organization sees it (or, with `organization_id` None, the disk
    itself, paths used as given). It is a `Disk`: paths, the `StoredFile`s it returns and its links
    are in the view's terms, stored under `org-<id>/`.

    `close()` does nothing: views share their disk, which `Disks.close()` closes at shutdown.
    """

    def __init__(self, disk: Disk, organization_id: int | None = None) -> None:
        if organization_id is not None:
            _check_organization_id(organization_id)
        self._disk = disk
        self.name = disk.name
        self.organization_id = organization_id
        self._prefix = "" if organization_id is None else f"org-{organization_id}/"

    def __repr__(self) -> str:
        return f"DiskView({self._disk!r}, organization_id={self.organization_id!r})"

    def for_organization(self, organization_id: int) -> "DiskView":
        """The view of organization `organization_id` (a positive int), for system code. A view that
        is already scoped returns itself for its own organization and refuses any other (ValueError)."""
        _check_organization_id(organization_id)
        if self.organization_id is None:
            return DiskView(self._disk, organization_id)
        if organization_id != self.organization_id:
            raise ValueError(
                f"this disk is scoped to organization {self.organization_id} and cannot reach organization {organization_id}"
            )
        return self

    def _path(self, path: str) -> str:
        return self._prefix + clean_path(path)

    def disk_path(self, path: str) -> str:
        """Where `path` in this view is on the disk itself: under `org-<id>/` for an organization's view."""
        return self._path(path)

    def _seen[T: StoredFile](self, stored: T) -> T:
        return dataclasses.replace(stored, path=stored.path.removeprefix(self._prefix))

    async def put(
        self, path: str, data: bytes | AsyncIterable[bytes], *, content_type: str | None = None
    ) -> StoredFile:
        """Store `data` at `path` in this view, replacing any file there; see `Disk.put`."""
        return self._seen(await self._disk.put(self._path(path), data, content_type=content_type))

    async def copy(
        self, source: str, target: str, *, version: str | None = None, content_type: str | None = None
    ) -> StoredFile:
        """Copy the file at `source` to `target`, both in this view; see `Disk.copy`."""
        return self._seen(
            await self._disk.copy(self._path(source), self._path(target), version=version, content_type=content_type)
        )

    async def read(self, path: str, *, version: str | None = None) -> bytes:
        """The whole file at `path` in this view; see `Disk.read`."""
        return await self._disk.read(self._path(path), version=version)

    async def stream(
        self, path: str, *, chunk_size: int = 65536, version: str | None = None
    ) -> AsyncIterator[bytes]:
        # A generator, like the drivers' streams: a bad path is refused on the first iteration.
        """The file at `path` in this view, in chunks; see `Disk.stream`."""
        async for chunk in self._disk.stream(self._path(path), chunk_size=chunk_size, version=version):
            yield chunk

    async def exists(self, path: str) -> bool:
        """True if a file is stored at `path` in this view."""
        return await self._disk.exists(self._path(path))

    async def size(self, path: str) -> int:
        """The size in bytes of the file at `path` in this view; see `Disk.size`."""
        return await self._disk.size(self._path(path))

    async def info(self, path: str) -> FileInfo:
        """The size, content type and version of the file at `path` in this view; see `Disk.info`."""
        return self._seen(await self._disk.info(self._path(path)))

    async def delete(self, path: str) -> None:
        """Remove the file at `path` in this view; a missing file is not an error."""
        await self._disk.delete(self._path(path))

    async def download_link(
        self, path: str, *, expires_in: timedelta = DEFAULT_LINK_LIFETIME, filename: str | None = None
    ) -> str:
        """An expiring download URL for the file at `path` in this view; see `Disk.download_link`."""
        return await self._disk.download_link(self._path(path), expires_in=expires_in, filename=filename)

    async def upload_link(
        self,
        path: str,
        *,
        expires_in: timedelta = DEFAULT_LINK_LIFETIME,
        content_type: str,
        max_bytes: int,
        size: int | None = None,
    ) -> UploadLink:
        """An expiring one-file upload link for `path` in this view; see `Disk.upload_link`."""
        cleaned = self._path(path)
        check_max_bytes(max_bytes, size)
        link = await self._disk.upload_link(
            cleaned, expires_in=expires_in, content_type=content_type, max_bytes=max_bytes, size=size
        )
        return self._with_reference(link, cleaned, expires_in, content_type, max_bytes)

    def _with_reference(
        self, link: UploadLink, path: str, expires_in: timedelta, content_type: str, max_bytes: int
    ) -> UploadLink:
        """`link` with a signed reference bound to the caller; unchanged when there is no caller in
        view: no context, no actor, a context for another organization than this view's, or no usable APP_KEY."""
        from bast._context import current_context
        from bast.uploads.references import claim_for, make_reference

        try:
            ctx = current_context()
        except MissingContextError:
            return link
        if ctx.actor.type == "anonymous" or ctx.organization_id != self.organization_id:
            return link
        claim = claim_for(
            disk=self.name,
            path=path,
            organization_id=self.organization_id,
            actor=ctx.actor,
            content_type=content_type,
            max_bytes=max_bytes,
            link_lifetime=int(expires_in.total_seconds()),
        )
        try:
            reference = make_reference(claim)  # the one place the key is derived
        except ConfigurationError:  # no usable APP_KEY (an S3 app need not set one): no reference
            return link
        return dataclasses.replace(link, reference=reference)

    async def close(self) -> None:
        """Does nothing: views share their disk, which is closed at shutdown."""
        return None


def _check_organization_id(organization_id: object) -> None:
    if type(organization_id) is not int:  # not a bool, a str or a float
        raise TypeError("an organization id must be an int")
    if organization_id < 1:
        raise ValueError("an organization id must be positive")


class Disks:
    """Every named disk, and which one is the default. The disks belong to this object: `close()`
    releases them."""

    def __init__(self, disks: Mapping[str, Disk], default: str) -> None:
        self._disks = {name: DiskView(built) for name, built in disks.items()}
        self._local = {name: built for name, built in disks.items() if isinstance(built, LocalDisk)}
        self._all = dict(disks)
        self.default = default

    def __repr__(self) -> str:
        return f"Disks(default={self.default!r}, disks={list(self._disks)!r})"

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._disks)

    def get(self, name: str | None = None) -> DiskView:
        """The disk `name` (unscoped), or the default (`STORAGE_DISK`) for None."""
        key = self.default if name is None else name
        try:
            return self._disks[key]
        except KeyError:
            shown = f" {key!r}" if isinstance(key, str) and DISK_NAME.fullmatch(key) else ""  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Unknown storage disk{shown} (defined: {', '.join(self._disks)})") from None

    def local_disks(self) -> dict[str, LocalDisk]:
        """The local disks by name: the ones whose links the app serves (`bast.storage.routes`)."""
        return dict(self._local)

    async def close(self) -> None:
        """Close every disk; one that fails to close is logged (by name only) and does not stop the rest."""
        for name, built in self._all.items():
            try:
                await built.close()
            except Exception as error:
                logger.error(
                    "Could not close the %r storage disk (%s)", name, type(error).__name__, extra=logged(error),
                )  # fmt: skip


DOORS: Final = frozenset({"rest", "graphql", "tool", "websocket", "page"})
"""The ways in from outside (`Context.via`): a context from one of them without an organization
gets no disk, when the `organizations` feature is on."""


def disk(name: str | None = None, *, unscoped: bool = False) -> DiskView:
    """The disk `name` (the default, `STORAGE_DISK`, for None). Inside a context acting in an
    organization, that organization's view. With the `organizations` feature on, it fails closed:
    PolicyDenied with no context at all (an event handler, a script) or in a context that came
    through a door (REST, GraphQL, a tool) or acting as the anonymous actor, without an organization.
    Other contexts without an organization (system code, jobs queued by it) get the disk itself, unscoped. `unscoped=True` always returns
    the disk itself, for code that means it (and `.for_organization(id)` on it is one organization's
    view). See the module docstring."""
    from bast._context import current_context
    from bast.errors import MissingContextError
    from bast.hooks import get_hooks

    hooks = get_hooks()
    disks = hooks.storage
    if disks is None:
        raise ConfigurationError("This app has no storage: add 'storage' to features in config/app.py")
    chosen = disks.get(name)
    if unscoped:
        return chosen
    organizations = "organizations" in hooks.features
    try:
        ctx = current_context()
    except MissingContextError:
        if organizations:
            raise PolicyDenied(
                "disk() outside any context cannot tell which organization's files to use: open a "
                "context (bast.context), or ask for disk(unscoped=True).for_organization(id)"
            ) from None
        return chosen
    if ctx.organization_id is not None:
        return chosen.for_organization(ctx.organization_id)
    if organizations and (ctx.via in DOORS or ctx.actor.type == "anonymous"):
        refuse(ctx)
        raise PolicyDenied("This needs an organization: files belong to one, and this request names none")
    return chosen


async def close() -> None:
    """Close the app's disks, as the app does at shutdown: for a script that built the app (and so
    its disks) and has finished with them. Without the `storage` feature it does nothing."""
    from bast.hooks import get_hooks

    disks = get_hooks().storage
    if disks is not None:
        await disks.close()


# --- building ----------------------------------------------------------------------------------------


def build_disks(
    settings: Settings,
    config: dict[str, dict[str, Any]] | None,
    *,
    key: bytes | None,
    verify_keys: Sequence[bytes] = (),
) -> Disks:
    """Build the disks at startup (see the module docstring); ConfigurationError for any problem.
    `key` signs local disks' links (`bast.storage.links.storage_key()`); None means no usable APP_KEY.
    `verify_keys` (`bast.storage.links.storage_keys()[1:]`) are also accepted on every local disk, those
    from `config/storage.py` included."""
    default = settings.storage_disk
    if settings.upload_max_bytes <= 0:
        raise ConfigurationError("UPLOAD_MAX_BYTES must be a positive number of bytes (the largest upload a link allows)")
    if settings.request_upload_max_bytes <= 0:
        raise ConfigurationError(
            "REQUEST_UPLOAD_MAX_BYTES must be a positive number of bytes (the largest multipart body on a REST "
            "route whose action takes an Upload, and the largest multipart GraphQL request)"
        )
    if not MIN_REFERENCE_LIFETIME <= settings.upload_reference_lifetime <= MAX_REFERENCE_LIFETIME:
        raise ConfigurationError(
            f"UPLOAD_REFERENCE_LIFETIME must be from {MIN_REFERENCE_LIFETIME} to {MAX_REFERENCE_LIFETIME} seconds (how long an upload reference stays valid)"
        )
    if config is None:
        if default not in SETTINGS_DISKS:
            raise ConfigurationError(
                f"{_setting(default)} names no disk: without {WHERE} it is local or spaces "
                f"(or define the disk in {WHERE})"
            )
        if not settings.storage_root.strip():
            raise ConfigurationError("STORAGE_ROOT is empty: set it to the directory the local disk stores files in")
        note = (
            " (with STORAGE_DISK=spaces the local disk is built as well, and needs APP_KEY to sign its links)"
            if default == "spaces"
            else ""
        )
        options = {"root": settings.storage_root}
        built: dict[str, Disk] = {"local": _local("local", options, settings, key, verify_keys, key_note=note)}
        if default == "spaces":
            built["spaces"] = _spaces(settings)
        return Disks(built, default)

    for name in config:
        if not isinstance(name, str) or not DISK_NAME.fullmatch(name):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(
                f"{WHERE}: every disk name must be 1 to 64 ASCII letters, digits, '_' or '-', starting with "
                "a letter or digit (a disk name is part of link URLs)"
            )
    if default not in config:
        raise ConfigurationError(
            f"{_setting(default)} names no disk in {WHERE} (defined: {', '.join(config) or 'none'}): "
            "set STORAGE_DISK to one of them"
        )
    built = {}
    for name, entry in config.items():
        driver: object = entry.get("driver")
        options = {option: value for option, value in entry.items() if option != "driver"}
        if not isinstance(driver, str):
            raise ConfigurationError(f"{WHERE}: disk {name!r} needs a 'driver': {' or '.join(DRIVERS)}")
        if driver == "local":
            built[name] = _local(name, options, settings, key, verify_keys)
        elif driver == "s3":
            built[name] = _s3(name, options, settings)
        else:
            shown = f" {driver!r}" if DISK_NAME.fullmatch(driver) else ""
            raise ConfigurationError(
                f"{WHERE}: disk {name!r} has an unknown driver{shown} (the drivers are {', '.join(DRIVERS)})"
            )
    return Disks(built, default)


def _setting(default: str) -> str:
    """`STORAGE_DISK=<value>` when the value is name-shaped (worth repeating), else `STORAGE_DISK`."""
    return f"STORAGE_DISK={default}" if DISK_NAME.fullmatch(default) else "STORAGE_DISK"


def _check_options(name: str, options: Mapping[str, Any], known: frozenset[str]) -> None:
    unknown = [option for option in options if option not in known]
    if unknown:
        shown = ", ".join(
            repr(option) if isinstance(option, str) and DISK_NAME.fullmatch(option) else "(not a name)" for option in unknown  # pyright: ignore[reportUnnecessaryIsInstance]
        )
        raise ConfigurationError(
            f"{WHERE}: disk {name!r} has an unknown option {shown} (its options are {', '.join(sorted(known))})"
        )


def _local(
    name: str,
    options: Mapping[str, Any],
    settings: Settings,
    key: bytes | None,
    verify_keys: Sequence[bytes],
    *,
    key_note: str = "",
) -> LocalDisk:
    from bast.modules.auth import MIN_APP_KEY_BYTES

    _check_options(name, options, _LOCAL_OPTIONS)
    root: object = options.get("root")
    if root is None:
        raise ConfigurationError(f"{WHERE}: disk {name!r} (driver local) needs 'root', the directory to store files in")
    if not isinstance(root, str | PathLike):
        raise ConfigurationError(f"{WHERE}: the 'root' of disk {name!r} must be a path")
    if not str(root).strip():  # pyright: ignore[reportUnknownArgumentType]
        raise ConfigurationError(f"{WHERE}: the 'root' of disk {name!r} is empty: set it to the directory to store files in")
    if not isinstance(root, str):
        try:
            empty = Path(root).parts == ()  # pyright: ignore[reportUnknownArgumentType]
        except TypeError:  # a __fspath__ that returns bytes
            raise ConfigurationError(f"{WHERE}: the 'root' of disk {name!r} must be a path") from None
    else:
        empty = False
    if empty:
        # Path("") is Path("."): an empty path is the working directory by accident, not by choice
        raise ConfigurationError(
            f"{WHERE}: the 'root' of disk {name!r} is an empty path, which would mean the working directory: "
            "set it to the directory to store files in (to mean the working directory, give its name, or the string '.')"
        )
    url: object = options.get("url", settings.app_url)
    where = f"{WHERE}: the 'url' of disk {name!r}" if "url" in options else "APP_URL"
    if not isinstance(url, str) or not _is_app_url(url):
        raise ConfigurationError(
            f"{where} must be an absolute http or https URL with a host and no credentials, query or fragment, "
            "such as https://shop.example.com (local links point there)"
        )
    if key is None:
        raise ConfigurationError(
            f"The local storage disk {name!r} signs its links with APP_KEY: set an APP_KEY of at least "
            f"{MIN_APP_KEY_BYTES} bytes (run `panther generate:key`, or set it in the environment or .env){key_note}"
        )
    if url == DEFAULT_APP_URL:
        logger.warning(
            "APP_URL is still the default (%s): the links of local disk %r point there. Set APP_URL to "
            "where the app is reached",
            DEFAULT_APP_URL,
            name,
        )
    directory = Path(root).expanduser().resolve()  # pyright: ignore[reportUnknownArgumentType]
    return LocalDisk(name, directory, url=url, signing_key=key, verify_keys=verify_keys)


def _is_app_url(url: str) -> bool:
    """An absolute http(s) URL with a host, and no credentials, query or fragment."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018  (raises ValueError for a bad port)
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc
        and not parts.query and not parts.fragment and "?" not in url and "#" not in url
    )


def _s3(name: str, options: Mapping[str, Any], settings: Settings) -> Disk:
    _check_options(name, options, frozenset(_S3_OPTIONS))
    try:
        importlib.import_module("aiobotocore.session")
    except ImportError:
        raise ConfigurationError(f"The storage disk {name!r} (driver s3) needs: pip install 'bast[s3]'") from None
    from bast.storage.s3 import S3Disk

    if options.get("bucket") is None:
        raise ConfigurationError(f"{WHERE}: disk {name!r} (driver s3) needs 'bucket'")
    arguments: dict[str, Any] = {}
    for option, value in options.items():
        if value is None:
            continue
        kinds = _S3_OPTIONS[option]
        if not isinstance(value, kinds) or (bool not in kinds and isinstance(value, bool)):
            raise ConfigurationError(
                f"{WHERE}: the {option!r} of disk {name!r} must be {' or '.join(kind.__name__ for kind in kinds)}"
            )
        arguments[option] = value.get_secret_value() if isinstance(value, SecretStr) else value
    return S3Disk(name, allow_http=_allow_http(settings), **arguments)


def _allow_http(settings: Settings) -> bool:
    """Whether plain-http endpoints are allowed: the setting, and only in debug (Settings refuses it otherwise;
    this holds for one built without validation, such as `model_copy(update=...)`)."""
    return settings.storage_allow_http_endpoint and settings.debug


def _spaces(settings: Settings) -> Disk:
    """The `spaces` disk from the SPACES_* settings (STORAGE_DISK=spaces without config/storage.py)."""
    secret = settings.spaces_secret.get_secret_value() if settings.spaces_secret is not None else None
    required = {
        "SPACES_KEY": settings.spaces_key,
        "SPACES_SECRET": secret,
        "SPACES_BUCKET": settings.spaces_bucket,
        "SPACES_REGION": settings.spaces_region,
    }
    missing = [setting for setting, value in required.items() if not value]
    if missing:
        raise ConfigurationError(f"STORAGE_DISK=spaces needs {', '.join(missing)}: set them in the environment or .env")
    region = settings.spaces_region or ""
    if not _SPACES_REGION.fullmatch(region):
        raise ConfigurationError("SPACES_REGION must be a Spaces region name, such as nyc3")
    endpoint = settings.spaces_endpoint or f"https://{region}.digitaloceanspaces.com"
    allowed = _allow_http(settings)
    for setting, url in (("SPACES_ENDPOINT", endpoint), ("SPACES_PUBLIC_ENDPOINT", settings.spaces_public_endpoint)):
        if url is not None and not endpoint_allowed(url, allow_http=allowed):
            raise ConfigurationError(endpoint_refusal(setting, allow_http=allowed))
    return _s3(
        "spaces",
        {
            "bucket": settings.spaces_bucket, "region": region, "endpoint": endpoint, "key": settings.spaces_key,
            "secret": secret, "acl": "private", "path_style": settings.spaces_path_style,
            "public_endpoint": settings.spaces_public_endpoint,
        },
        settings,
    )
