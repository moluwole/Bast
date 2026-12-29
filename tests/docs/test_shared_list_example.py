"""The `app.py` of docs/actions.md ("A list that every organization shares") starts as copied and lists what the page says."""

import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from bast._context import context, system
from bast.database import engine as bast_db
from bast.models import registry
from bast.testing import TestClient, Via

PAGE = Path(__file__).resolve().parents[2] / "docs" / "actions.md"


async def test_the_example_lists_every_organizations_published_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    found = re.search(
        r'#### A list that every organization shares\n.*?```python title="app.py"\n(.*?)```',
        PAGE.read_text(encoding="utf-8"),
        re.DOTALL,
    )
    assert found is not None
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("APP_KEY", "a-key-for-the-shared-list-example-32-bytes")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/shared.db")
    module = ModuleType("shared_list_app")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(found.group(1), "app.py", "exec"), module.__dict__)

    engine = module.app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with TestClient(module.app) as client:
            orgs = [await client.orgs.create(name) for name in ("Acme", "Beta")]
            ann = client.as_user(await client.users.create(org=orgs[0], role="owner"), org=orgs[0])
            async with context(actor=system("test"), org=None):
                for org in orgs:
                    for published in (True, False):
                        await module.Listing(title=f"{org.name} {published}", published=published, organization_id=org.id).save()
            doors: tuple[Via, ...] = ("rest", "graphql")
            for via in doors:
                page = (await ann.call("browse_listings", {}, via=via)).ok()
                assert [item["title"] for item in page["items"]] == ["Acme True", "Beta True"]
            answer = await ann.rest.post("/api/listings/browse", json={"first": 1})
            assert (answer.status_code, len(answer.json()["items"])) == (200, 1)
            assert (await client.anonymous().call("browse_listings", {})).error == "forbidden"
    finally:
        await engine.dispose()
        bast_db.reset()
