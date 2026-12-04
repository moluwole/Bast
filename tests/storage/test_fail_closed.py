"""With the `organizations` feature on, `disk()` fails closed: no context at all (event handlers,
scripts), or a context that came through a door (REST, GraphQL, a tool) without an organization, is
PolicyDenied. System contexts and jobs without an organization stay unscoped; `unscoped=True` and
`for_organization(id)` are the explicit ways out. Without the feature nothing changes."""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, events, hooks
from bast._context import ANONYMOUS, Actor, context, open_context, system
from bast.database import engine as bast_db
from bast.errors import PolicyDenied
from bast.models import registry
from bast.storage import DiskView, disk
from bast.storage.disks import Disks, build_disks
from tests.conftest import ALL_FEATURES

KEY = b"k" * 32
SYSTEM = system("test")
USER = Actor(type="user", id="1")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "store"


def _install(root: Path, features: frozenset[str]) -> Disks:
    built = build_disks(Settings(storage_root=str(root)), None, key=KEY)
    hooks.install(hooks.Hooks(features=features, storage=built))
    return built


@pytest.fixture
def with_organizations(root: Path) -> Iterator[Disks]:
    yield _install(root, frozenset({"organizations", "storage"}))


@pytest.fixture
def without_organizations(root: Path) -> Iterator[Disks]:
    yield _install(root, frozenset({"storage"}))


async def test_no_context_is_refused_with_organizations(with_organizations: Disks) -> None:
    with pytest.raises(PolicyDenied, match="organization"):
        disk()
    with pytest.raises(PolicyDenied):
        disk("local")


@pytest.mark.parametrize("via", ["rest", "graphql", "tool"])
async def test_a_door_context_without_an_organization_is_refused(with_organizations: Disks, via: Any) -> None:
    async with open_context(
        actor=USER, org=None, via=via, label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        with pytest.raises(PolicyDenied, match="organization"):
            disk()


async def test_a_door_context_with_an_organization_is_scoped(with_organizations: Disks, root: Path) -> None:
    async with open_context(
        actor=USER, org=3, via="rest", label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        await disk().put("a.txt", b"a")
    assert (root / "files" / "org-3" / "a.txt").read_bytes() == b"a"


async def test_system_and_job_contexts_without_an_organization_stay_unscoped(with_organizations: Disks, root: Path) -> None:
    async with context(actor=SYSTEM, org=None):
        assert disk().organization_id is None
        await disk().put("shared.txt", b"s")
    async with open_context(
        actor=SYSTEM, org=None, via="job", label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        assert disk().organization_id is None
    assert (root / "files" / "shared.txt").read_bytes() == b"s"


async def test_unscoped_and_for_organization_are_the_explicit_ways_out(with_organizations: Disks, root: Path) -> None:
    view = disk(unscoped=True)
    assert isinstance(view, DiskView) and view.organization_id is None
    await view.put("global.txt", b"g")
    await disk("local", unscoped=True).for_organization(5).put("x.txt", b"x")
    async with open_context(
        actor=USER, org=None, via="rest", label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        assert await disk(unscoped=True).read("global.txt") == b"g"
    assert (root / "files" / "org-5" / "x.txt").read_bytes() == b"x"


async def test_unscoped_inside_an_organization_is_the_whole_disk(with_organizations: Disks, root: Path) -> None:
    async with context(actor=SYSTEM, org=2):
        await disk(unscoped=True).put("top.txt", b"t")
    assert (root / "files" / "top.txt").read_bytes() == b"t"


async def test_without_organizations_nothing_is_refused(without_organizations: Disks, root: Path) -> None:
    await disk().put("a.txt", b"a")
    async with open_context(
        actor=USER, org=None, via="rest", label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        assert await disk().read("a.txt") == b"a"
    assert (root / "files" / "a.txt").read_bytes() == b"a"


async def test_an_event_handler_must_choose_its_organization(with_organizations: Disks, root: Path) -> None:
    outcomes: list[str] = []

    async def unscoped_handler(payload: dict[str, int]) -> None:
        try:
            disk()
        except PolicyDenied:
            outcomes.append("refused")

    async def scoped_handler(payload: dict[str, int]) -> None:
        await disk(unscoped=True).for_organization(payload["org"]).put("seen.txt", b"seen")
        outcomes.append("written")

    with events._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        events.on("file.seen")(unscoped_handler)
        events.on("file.seen")(scoped_handler)
        async with context(actor=SYSTEM, org=1) as ctx:
            ctx.emit("file.seen", {"org": 1})
    assert outcomes == ["refused", "written"]
    assert (root / "files" / "org-1" / "seen.txt").read_bytes() == b"seen"


# --- through the REST door ----------------------------------------------------------------------------


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/door.db"
    settings = Settings(
        database_url=url, app_key=SecretStr("fail-closed-tests-key-at-least-32-bytes"),
        storage_root=str(tmp_path / "store"),
    )
    built = Bast(modules=["tests.apps.filedoor"], features=[*ALL_FEATURES, "storage"], settings=settings)
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_a_public_rest_action_without_an_organization_reads_nothing(app: Bast, tmp_path: Path) -> None:
    await disk(unscoped=True).for_organization(2).put("x", b"organization two's secret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/read-shared-file", json={"path": "org-2/x"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert "organization two" not in response.text


@pytest.mark.parametrize("via", ["internal", "job", "rest"])
async def test_an_anonymous_actor_without_an_organization_is_refused_everywhere(with_organizations: Disks, via: Any) -> None:
    async with open_context(
        actor=ANONYMOUS, org=None, via=via, label="t", defer_events=False, read_only=False, audit_writes=False
    ):
        with pytest.raises(PolicyDenied, match="organization"):
            disk()
        assert disk(unscoped=True).organization_id is None  # the explicit way out still works


async def test_bast_context_with_the_anonymous_actor_is_refused(with_organizations: Disks) -> None:
    async with context(actor=ANONYMOUS, org=None):
        with pytest.raises(PolicyDenied):
            disk()


async def test_an_anonymous_actor_in_an_organization_is_scoped(with_organizations: Disks, root: Path) -> None:
    async with context(actor=ANONYMOUS, org=4):
        await disk().put("a.txt", b"a")
    assert (root / "files" / "org-4" / "a.txt").read_bytes() == b"a"


async def test_an_anonymous_actor_without_organizations_is_not_refused(without_organizations: Disks) -> None:
    async with context(actor=ANONYMOUS, org=None):
        assert disk().organization_id is None
