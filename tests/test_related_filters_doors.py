"""Filters through a relation (17tnw2bvq8w) in an app's own actions, on every door: REST, GraphQL, the MCP tool door, the
`/realtime` WebSocket and an internal call (tests/apps/related_filters.py). A related row the caller's policy scope hides,
or another organization's, changes nothing in the answer. The generated lists gained no filter."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast._context import context, system
from bast.organizations.models import Organization
from bast.testing import ALL_DOORS, TestClient, Via
from tests.testing.conftest import built_app

APP = "tests.apps.related_filters"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
SYSTEM = system("test")
NOTHING = {"found": [], "count": 0}


@pytest.fixture
async def client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(APP, FEATURES, tmp_path, settings) as built, TestClient(built) as c:
        yield c


async def _fill(org: Organization, prefix: str) -> None:
    from tests.apps.related_filters import Folder, Paper, Remark

    async with context(actor=SYSTEM, org=org.id):
        shared, private = Folder(name=f"{prefix} plans"), Folder(name=f"{prefix} secret", private=True)
        for folder in (shared, private):
            await folder.save()
        rows = ((shared, "memo", False, "ok"), (private, "in private folder", False, "layoffs"), (shared, "draft", True, "merger"))
        for folder, title, hidden, text in rows:
            paper = Paper(folder_id=folder.id, title=f"{prefix} {title}", private=hidden)
            await paper.save()
            await Remark(paper_id=paper.id, text=text).save()


@pytest.fixture
async def people(client: TestClient) -> tuple[TestClient, TestClient]:
    """A member and a manager of Acme; Globex has the same rows under its own name."""
    acme, globex = await client.orgs.create("Acme"), await client.orgs.create("Globex")
    await _fill(acme, "acme")
    await _fill(globex, "globex")
    member = await client.users.create(email="ada@example.test", org=acme, role="member")
    manager = await client.users.create(email="bob@example.test", org=acme, role="manager")
    return client.as_user(member, acme), client.as_user(manager, acme)


async def _ask(caller: TestClient, action: str, text: str, via: Via) -> Any:
    return (await caller.call(action, {"text": text}, via=via)).ok()


@EVERY_DOOR
async def test_a_related_row_the_scope_hides_is_never_matched(people: tuple[TestClient, TestClient], via: Via) -> None:
    member, manager = people
    assert await _ask(member, "papers_in_folder", "plans", via) == {"found": ["acme memo"], "count": 1}
    # The paper itself is the member's to read; its folder is not, so its name says nothing.
    assert await _ask(member, "papers_in_folder", "secret", via) == NOTHING
    assert await _ask(manager, "papers_in_folder", "secret", via) == {"found": ["acme in private folder"], "count": 1}


@EVERY_DOOR
async def test_a_hidden_row_in_the_middle_ends_the_path(people: tuple[TestClient, TestClient], via: Via) -> None:
    member, manager = people
    assert await _ask(member, "folders_with_remark", "ok", via) == {"found": ["acme plans"], "count": 1}
    # The folder and the remark are the member's to read; the draft between them is not.
    assert await _ask(member, "folders_with_remark", "merger", via) == NOTHING
    assert await _ask(manager, "folders_with_remark", "merger", via) == {"found": ["acme plans"], "count": 1}


@EVERY_DOOR
async def test_another_organizations_rows_are_never_matched(people: tuple[TestClient, TestClient], via: Via) -> None:
    for caller in people:
        assert await _ask(caller, "papers_in_folder", "globex", via) == NOTHING


async def test_the_generated_list_gained_no_filter(client: TestClient) -> None:
    from bast.actions import registry

    taken = set(registry.get("list_papers").input_model.model_fields)
    assert taken == {"first", "after", "folder_id", "title", "private"}
