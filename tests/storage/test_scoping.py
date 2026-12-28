"""Organization scoping: inside a context with an organization, `disk()` keeps every path, file and
link under `org-<id>/`, and no path form reaches another organization's files. System code uses
`for_organization`."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.applications import Starlette

from bast import hooks
from bast._context import context, system
from bast.settings import Settings
from bast.storage import disk
from bast.storage.base import Disk, StoredFile
from bast.storage.disks import Disks, DiskView, build_disks
from bast.storage.local import LocalDisk
from bast.storage.routes import storage_routes
from bast.storage.testing import DiskContract

KEY = b"k" * 32
BASE = "http://testserver"
ACTOR = system("test")


class TestOrganizationScopedLocalDisk(DiskContract):
    """A scoped view is a disk like any other: the whole disk suite passes through it."""

    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "disk"

    def make_disk(self) -> Disk:
        return DiskView(LocalDisk("local", self.root, url=BASE, signing_key=KEY)).for_organization(7)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def disks(root: Path) -> Iterator[Disks]:
    built = build_disks(Settings(storage_root=str(root), app_url=BASE), None, key=KEY)
    hooks.install(hooks.Hooks(features=frozenset({"organizations", "storage"}), storage=built))
    yield built


@pytest.fixture
async def client(disks: Disks) -> AsyncIterator[httpx.AsyncClient]:
    local = disks.get()._disk  # pyright: ignore[reportPrivateUsage]
    assert isinstance(local, LocalDisk)
    app = Starlette(routes=storage_routes({"local": local}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        yield c


async def test_organization_scoping_prefix(disks: Disks, root: Path) -> None:
    async with context(actor=ACTOR, org=1):
        scoped = disk()
        assert scoped.organization_id == 1
        stored = await scoped.put("invoices/1.pdf", b"%PDF", content_type="application/pdf")
        assert stored.path == "invoices/1.pdf"  # the path as the organization sees it
        assert await scoped.read("invoices/1.pdf") == b"%PDF"
        assert (await scoped.info("invoices/1.pdf")).content_type == "application/pdf"
    assert (root / "files" / "org-1" / "invoices" / "1.pdf").read_bytes() == b"%PDF"
    assert await disk(unscoped=True).read("org-1/invoices/1.pdf") == b"%PDF"  # the whole disk: as given


async def test_named_disk_is_scoped_too(root: Path, tmp_path: Path) -> None:
    built = build_disks(
        Settings(storage_disk="a"), {"a": {"driver": "local", "root": str(tmp_path / "a")}, "b": {"driver": "local", "root": str(tmp_path / "b")}}, key=KEY
    )
    hooks.install(hooks.Hooks(features=frozenset({"organizations", "storage"}), storage=built))
    async with context(actor=ACTOR, org=4):
        await disk("b").put("x.txt", b"x")
    assert (tmp_path / "b" / "files" / "org-4" / "x.txt").read_bytes() == b"x"


ESCAPES = [
    "",
    "../org-2/secret.txt",
    "a/../../org-2/secret.txt",
    "/org-2/secret.txt",
    "//org-2/secret.txt",
    "\\org-2\\secret.txt",
    "..\\org-2\\secret.txt",
    "%2e%2e/org-2/secret.txt",
    "%2E%2E%2Forg-2%2Fsecret.txt",
    "..%2forg-2%2fsecret.txt",
    "%252e%252e/org-2/secret.txt",
    "./../org-2/secret.txt",
    "..",
    "../..",
    "\x00/../org-2/secret.txt",
]


async def test_organization_scoping_cannot_reach_other_org(disks: Disks, root: Path, client: httpx.AsyncClient) -> None:
    await disk(unscoped=True).for_organization(2).put("secret.txt", b"org two", content_type="text/plain")
    async with context(actor=ACTOR, org=1):
        scoped = disk()
        # The other organization's prefix, named directly, is a path inside this organization.
        assert not await scoped.exists("org-2/secret.txt")
        with pytest.raises(FileNotFoundError):
            await scoped.read("org-2/secret.txt")
        with pytest.raises(FileNotFoundError):
            await scoped.info("org-2/secret.txt")
        with pytest.raises(FileNotFoundError):
            async for _ in scoped.stream("org-2/secret.txt"):
                pass
        await scoped.delete("org-2/secret.txt")
        link = await scoped.download_link("org-2/secret.txt")
        assert urlsplit(link).path == "/storage/local/org-1/org-2/secret.txt"
        assert (await client.get(link)).status_code == 404

        for path in ESCAPES:
            with pytest.raises(ValueError):
                await scoped.read(path)
            with pytest.raises(ValueError):
                async for _ in scoped.stream(path):
                    pass
            with pytest.raises(ValueError):
                await scoped.exists(path)
            with pytest.raises(ValueError):
                await scoped.info(path)
            with pytest.raises(ValueError):
                await scoped.size(path)
            with pytest.raises(ValueError):
                await scoped.delete(path)
            with pytest.raises(ValueError):
                await scoped.put(path, b"overwritten")
            with pytest.raises(ValueError):
                await scoped.download_link(path)
            with pytest.raises(ValueError):
                await scoped.upload_link(path, content_type="text/plain", max_bytes=10)
    assert (root / "files" / "org-2" / "secret.txt").read_bytes() == b"org two"


async def test_scoped_links_stay_in_the_prefix(disks: Disks, root: Path, client: httpx.AsyncClient) -> None:
    async with context(actor=ACTOR, org=1):
        upload = await disk().upload_link("in/a.txt", content_type="text/plain", max_bytes=100)
        assert urlsplit(upload.url).path == "/storage/local/org-1/in/a.txt"
        response = await client.put(upload.url, content=b"uploaded", headers=dict(upload.headers))
        assert response.status_code in (200, 201, 204)
        download = await disk().download_link("in/a.txt")
    assert (root / "files" / "org-1" / "in" / "a.txt").read_bytes() == b"uploaded"
    assert (await client.get(download)).content == b"uploaded"


async def test_system_context_uses_for_organization(disks: Disks, root: Path) -> None:
    async with context(actor=ACTOR, org=None):
        system_disk = disk()
        assert system_disk.organization_id is None
        await system_disk.for_organization(2).put("report.csv", b"r")
        await system_disk.put("shared.txt", b"s")
    assert (root / "files" / "org-2" / "report.csv").read_bytes() == b"r"
    assert (root / "files" / "shared.txt").read_bytes() == b"s"
    async with context(actor=ACTOR, org=2):
        assert await disk().read("report.csv") == b"r"


async def test_a_scoped_view_cannot_switch_organization(disks: Disks) -> None:
    async with context(actor=ACTOR, org=1):
        scoped = disk()
        assert scoped.for_organization(1).organization_id == 1
        with pytest.raises(ValueError, match="organization 1"):
            scoped.for_organization(2)


@pytest.mark.parametrize("organization_id", [0, -1, True, "1", 1.0, None])
def test_for_organization_needs_a_positive_integer_id(disks: Disks, organization_id: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        disk(unscoped=True).for_organization(organization_id)  # type: ignore[arg-type]


async def test_closing_a_view_leaves_the_shared_disk_open(disks: Disks) -> None:
    closed: list[str] = []

    async def close() -> None:
        closed.append("closed")

    disks.get()._disk.close = close  # pyright: ignore[reportPrivateUsage]
    async with context(actor=ACTOR, org=1):
        await disk().close()
    await disk(unscoped=True).close()
    assert closed == []
    await disks.close()
    assert closed == ["closed"]


def test_scoped_view_keeps_the_disk_name(disks: Disks) -> None:
    view = disk(unscoped=True).for_organization(3)
    assert view.name == "local"
    assert "organization_id=3" in repr(view)


class _TrustingDisk:
    """A driver that cleans nothing and records every path it is given."""

    name = "trusting"

    def __init__(self) -> None:
        self.paths: list[str] = []

    async def _record(self, path: str, *args: object, **kwargs: object) -> None:
        self.paths.append(path)

    def __getattr__(self, method: str) -> object:
        if method == "stream":
            async def stream(path: str, **kwargs: object) -> AsyncIterator[bytes]:
                self.paths.append(path)
                yield b"chunk"
            return stream
        return self._record


@pytest.mark.parametrize("path", ESCAPES)
async def test_the_view_refuses_escapes_before_the_driver_sees_them(path: str) -> None:
    trusting = _TrustingDisk()
    view = DiskView(trusting).for_organization(1)  # type: ignore[arg-type]
    calls = [
        lambda: view.put(path, b"x"), lambda: view.read(path), lambda: view.exists(path), lambda: view.size(path),
        lambda: view.info(path), lambda: view.delete(path), lambda: view.download_link(path),
        lambda: view.upload_link(path, content_type="text/plain", max_bytes=1),
        lambda: view.copy(path, "kept.txt"), lambda: view.copy("in.txt", path),
    ]
    for call in calls:
        with pytest.raises(ValueError):
            await call()
    with pytest.raises(ValueError):
        async for _ in view.stream(path):
            pass
    assert trusting.paths == []


async def test_the_view_hands_the_driver_prefixed_paths() -> None:
    trusting = _TrustingDisk()
    view = DiskView(trusting).for_organization(12)  # type: ignore[arg-type]
    await view.read("a/b.txt")
    await view.download_link("org-3/c.txt")
    assert [chunk async for chunk in view.stream("d.txt")] == [b"chunk"]
    assert trusting.paths == ["org-12/a/b.txt", "org-12/org-3/c.txt", "org-12/d.txt"]


LOOK_ALIKES = ["\uff0e\uff0e/org-2/secret.txt", "\u2025/org-2/secret.txt", "..\u2215org-2\u2215secret.txt"]
"""Fullwidth full stops, a two-dot leader and division slashes: ordinary characters to a disk."""


@pytest.mark.parametrize("path", LOOK_ALIKES)
async def test_look_alike_dots_and_slashes_stay_in_the_organization(disks: Disks, root: Path, path: str) -> None:
    await disk(unscoped=True).for_organization(2).put("secret.txt", b"org two")
    async with context(actor=ACTOR, org=1):
        scoped = disk()
        await scoped.put(path, b"org one")
        assert await scoped.read(path) == b"org one"
        await scoped.delete(path)
    stored = [p.relative_to(root / "files").as_posix() for p in (root / "files").rglob("*") if p.is_file()]
    assert stored == ["org-2/secret.txt"]
    assert (root / "files" / "org-2" / "secret.txt").read_bytes() == b"org two"


@pytest.mark.parametrize("path", LOOK_ALIKES)
async def test_look_alikes_reach_the_driver_under_the_prefix(path: str) -> None:
    trusting = _TrustingDisk()
    await DiskView(trusting).for_organization(1).read(path)  # type: ignore[arg-type]
    assert trusting.paths == ["org-1/" + path]


async def test_the_view_holds_upload_links_to_upload_max_bytes(settings: Any) -> None:
    trusting = _TrustingDisk()
    view = DiskView(trusting).for_organization(1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="UPLOAD_MAX_BYTES"):
        await view.upload_link("a.txt", content_type="text/plain", max_bytes=settings.upload_max_bytes + 1)
    assert trusting.paths == []
    await view.upload_link("a.txt", content_type="text/plain", max_bytes=settings.upload_max_bytes)
    assert trusting.paths == ["org-1/a.txt"]


class _CopyingDisk:
    """A driver that records the copy it is asked for."""

    name = "copying"

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    async def copy(self, source: str, target: str, *, version: str | None, content_type: str | None) -> StoredFile:
        self.calls.append((source, target, version, content_type))
        return StoredFile(disk=self.name, path=target, size=1, content_type=content_type)


async def test_a_views_copy_prefixes_both_paths_and_answers_in_its_own_terms() -> None:
    driver = _CopyingDisk()
    view = DiskView(driver).for_organization(12)  # type: ignore[arg-type]
    copied = await view.copy("in/a.txt", "org-3/b.txt", version="v1", content_type="text/plain")
    assert driver.calls == [("org-12/in/a.txt", "org-12/org-3/b.txt", "v1", "text/plain")]
    assert copied == StoredFile(disk="copying", path="org-3/b.txt", size=1, content_type="text/plain")


async def test_a_copy_cannot_take_from_or_write_to_another_organization(disks: Disks, root: Path) -> None:
    whole = disk(unscoped=True)
    await whole.for_organization(2).put("secret.txt", b"org two")
    async with context(actor=ACTOR, org=1):
        await disk().put("mine.txt", b"org one")
        for path in ("org-2/secret.txt", "secret.txt"):
            with pytest.raises(FileNotFoundError):
                await disk().copy(path, "stolen.txt")
        for path in ("../org-2/secret.txt", "/org-2/secret.txt"):
            with pytest.raises(ValueError):
                await disk().copy(path, "stolen.txt")
            with pytest.raises(ValueError):
                await disk().copy("mine.txt", path)
        await disk().copy("mine.txt", "org-2/secret.txt")
    assert await whole.read("org-2/secret.txt") == b"org two"
    assert await whole.read("org-1/org-2/secret.txt") == b"org one"
    assert not await whole.exists("org-1/stolen.txt")
