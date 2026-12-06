"""Signed upload references: the token format, rotation, and which `upload_link` calls get one."""

import base64
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from bast import hooks
from bast._context import Actor, context, system
from bast.settings import Settings, configure_settings
from bast.storage import disk
from bast.storage.disks import Disks, DiskView, build_disks
from bast.storage.links import storage_key
from bast.storage.local import LocalDisk
from bast.uploads.references import InvalidReference, UploadClaim, make_reference, read_reference

KEY_A = "a" * 32
KEY_B = "b" * 32
ACTOR = system("test")


def claim(**changes: object) -> UploadClaim:
    base = UploadClaim(
        disk="local",
        path="org-1/avatars/1.png",
        organization_id=1,
        actor_type="user",
        actor_id="7",
        content_type="image/png",
        max_bytes=1024,
        expires=1_800_000_000,
    )
    return replace(base, **changes)  # pyright: ignore[reportArgumentType]


@pytest.fixture(autouse=True)
def keyed() -> None:
    configure_settings(Settings(app_key=SecretStr(KEY_A)))


def test_round_trip() -> None:
    original = claim()
    assert read_reference(make_reference(original), now=original.expires - 1) == original


def test_round_trip_without_organization_or_actor_id() -> None:
    original = claim(organization_id=None, actor_id=None, actor_type="anonymous")
    assert read_reference(make_reference(original), now=0) == original


def test_tampered_payload_refused() -> None:
    version, payload, signature = make_reference(claim()).split(".")
    raw = bytearray(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    raw[10] ^= 1
    forged = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
    with pytest.raises(InvalidReference):
        read_reference(f"{version}.{forged}.{signature}", now=0)


def test_tampered_signature_refused() -> None:
    version, payload, signature = make_reference(claim()).split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    with pytest.raises(InvalidReference):
        read_reference(f"{version}.{payload}.{flipped}", now=0)


@pytest.mark.parametrize("token", ["", "garbage", "v1.a", "v1.a.b.c", "v2.a.b", "v1..", "v1.!!.!!"])
def test_bad_format_refused(token: str) -> None:
    with pytest.raises(InvalidReference):
        read_reference(token, now=0)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda p, s: (p, s[:5] + "!!" + s[5:]), id="character outside the alphabet in the signature"),
        pytest.param(lambda p, s: (p[:5] + "*" + p[5:], s), id="character outside the alphabet in the payload"),
        pytest.param(lambda p, s: (p, s + "=="), id="padding on the signature"),
        pytest.param(lambda p, s: (p + "=", s), id="padding on the payload"),
        pytest.param(lambda p, s: (p, s + "\n"), id="trailing line break"),
    ],
)
def test_only_the_canonical_spelling_verifies(change: Callable[[str, str], tuple[str, str]]) -> None:
    # A reference has one spelling: base64url without padding. Any other spelling of the same bytes
    # is refused, so nothing keyed on the token string can be dodged by respelling it.
    version, payload, signature = make_reference(claim()).split(".")
    assert read_reference(f"{version}.{payload}.{signature}", now=0) == claim()
    payload, signature = change(payload, signature)
    with pytest.raises(InvalidReference):
        read_reference(f"{version}.{payload}.{signature}", now=0)


def test_invalid_reference_is_a_value_error() -> None:
    assert issubclass(InvalidReference, ValueError)


def test_expired_refused() -> None:
    original = claim()
    token = make_reference(original)
    assert read_reference(token, now=original.expires) == original
    with pytest.raises(InvalidReference):
        read_reference(token, now=original.expires + 1)


def test_rotation() -> None:
    old = make_reference(claim())
    configure_settings(Settings(app_key=SecretStr(KEY_B), app_key_previous=SecretStr(KEY_A)))
    assert read_reference(old, now=0) == claim()
    configure_settings(Settings(app_key=SecretStr(KEY_A), app_key_next=SecretStr(KEY_B)))
    staged = make_reference(claim())
    configure_settings(Settings(app_key=SecretStr(KEY_B), app_key_previous=SecretStr(KEY_A)))
    assert read_reference(staged, now=0) == claim()
    configure_settings(Settings(app_key=SecretStr(KEY_B)))
    with pytest.raises(InvalidReference):
        read_reference(old, now=0)


def test_make_reference_needs_app_key() -> None:
    from bast.errors import ConfigurationError

    configure_settings(Settings())
    with pytest.raises(ConfigurationError):
        make_reference(claim())


@pytest.fixture
def disks(tmp_path: Path) -> Iterator[Disks]:
    settings = Settings(storage_root=str(tmp_path), app_url="http://testserver", app_key=SecretStr(KEY_A))
    configure_settings(settings)
    built = build_disks(settings, None, key=storage_key())
    hooks.install(hooks.Hooks(features=frozenset({"organizations", "storage"}), storage=built))
    yield built


async def test_view_link_has_reference_in_matching_context(disks: Disks) -> None:
    async with context(actor=ACTOR, org=1):
        link = await disk().upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is not None
    got = read_reference(link.reference)
    assert got.disk == "local"
    assert got.path == "org-1/a.png"
    assert got.organization_id == 1
    assert (got.actor_type, got.actor_id) == ("system", "test")
    assert (got.content_type, got.max_bytes) == ("image/png", 100)


async def test_upload_link_repr_shows_no_url_fields_or_reference(disks: Disks) -> None:
    # A link logged with %r, or captured by an error tracker, must not carry its bearer secrets.
    async with context(actor=ACTOR, org=1):
        link = await disk().upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is not None
    shown = repr(link)
    assert link.reference not in shown
    assert link.url not in shown
    assert "signature" not in shown and "?" not in shown
    assert shown.startswith("UploadLink(method='PUT', expires_at=")


async def test_no_reference_outside_context(disks: Disks) -> None:
    link = await disk(unscoped=True).for_organization(1).upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is None


async def test_no_reference_for_mismatched_view(disks: Disks) -> None:
    async with context(actor=ACTOR, org=1):
        link = await disk(unscoped=True).for_organization(2).upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is None


async def test_no_reference_for_unscoped_view_in_org_context(disks: Disks) -> None:
    async with context(actor=ACTOR, org=1):
        link = await disk(unscoped=True).upload_link("org-1/a.png", content_type="image/png", max_bytes=100)
    assert link.reference is None


async def test_reference_without_organization(disks: Disks) -> None:
    async with context(actor=ACTOR, org=None):
        link = await disk(unscoped=True).upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is not None
    assert read_reference(link.reference).organization_id is None


async def test_reference_lifetime_at_least_link_lifetime(disks: Disks) -> None:
    async with context(actor=ACTOR, org=1):
        short = await disk().upload_link("a.png", content_type="image/png", max_bytes=100, expires_in=timedelta(minutes=5))
        long = await disk().upload_link("b.png", content_type="image/png", max_bytes=100, expires_in=timedelta(days=3))
    assert short.reference is not None and long.reference is not None
    default = int(timedelta(hours=24).total_seconds())
    assert read_reference(short.reference).expires - int(short.expires_at.timestamp()) >= default - 300 - 2
    assert read_reference(long.reference).expires >= int(long.expires_at.timestamp())
    assert read_reference(long.reference).expires > read_reference(short.reference).expires


async def test_no_reference_without_app_key_and_no_error(tmp_path: Path, disks: Disks) -> None:
    # A disk that signs nothing itself (as an S3 disk): no APP_KEY must not break `upload_link`.
    configure_settings(Settings(storage_root=str(tmp_path), app_url="http://testserver"))  # after `disks`: no APP_KEY
    view = DiskView(LocalDisk("local", tmp_path, url="http://testserver", signing_key=b"k" * 32), 1)
    async with context(actor=Actor(type="user", id="7"), org=1):
        link = await view.upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is None


async def test_no_reference_for_anonymous_actor(disks: Disks) -> None:
    async with context(actor=Actor(type="anonymous", id=None), org=1):
        link = await disk().upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is None


async def test_user_actor_is_bound_by_type_and_id(disks: Disks) -> None:
    async with context(actor=Actor(type="user", id="7"), org=1):
        link = await disk().upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is not None
    got = read_reference(link.reference)
    assert (got.actor_type, got.actor_id) == ("user", "7")


async def test_system_actor_is_bound_by_type_and_name(disks: Disks) -> None:
    async with context(actor=system("nightly"), org=1):
        link = await disk().upload_link("a.png", content_type="image/png", max_bytes=100)
    assert link.reference is not None
    got = read_reference(link.reference)
    assert (got.actor_type, got.actor_id) == ("system", "nightly")
