"""Apps without the `organizations` feature: models are plain global tables, the organization
header is refused rather than ignored (Review Focus 3), and the audit log still works."""

import os
import sys
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import context, system
from bast.database import engine as bast_db
from bast.hooks import get_hooks
from bast.models import registry

APP_MODULE = "tests.apps.globalshop"
SECRET = SecretStr("orgs-off-tests-secret-key-at-least-32-bytes")
REFUSED = "organizations are not enabled in this app; remove the X-Organization header"


@pytest.fixture
def build(tmp_path: Path) -> Any:
    async def _build(features: Iterable[str]) -> Bast:
        sys.modules.pop(APP_MODULE, None)
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/orgs_off.db"
        return Bast(modules=[APP_MODULE], features=features, settings=Settings(database_url=url, app_key=SECRET))

    return _build


async def _serve(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(build: Any) -> AsyncIterator[httpx.AsyncClient]:
    async for c in _serve(await build(["database", "audit"])):
        yield c


@pytest.fixture
async def app_without_audit(build: Any) -> AsyncIterator[httpx.AsyncClient]:
    async for c in _serve(await build(["database"])):
        yield c


async def _create(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    r = await client.post("/api/customers", json={"name": name, "email": f"{name.lower()}@x.io"})
    assert r.status_code == 201, r.text
    body: dict[str, Any] = r.json()
    return body


async def test_models_are_global_and_crud_works_without_organizations(client: httpx.AsyncClient) -> None:
    from tests.support.shop_models import Customer

    assert "organization_id" not in Customer.__table__.c
    assert not registry.has_tenants()  # so the flush skips the organization and reference checks
    ada = await _create(client, "Ada")
    bob = await _create(client, "Bob")
    assert "organization_id" not in ada
    listed = await client.get("/api/customers")
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [ada["id"], bob["id"]]
    got = await client.get(f"/api/customers/{bob['id']}")
    assert got.json()["name"] == "Bob"


async def test_org_header_refused_without_organizations(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/customers", headers={"X-Organization": "1"})
    assert r.status_code == 422 and "organizations are not enabled" in r.json()["error"]["message"]
    assert r.json()["error"]["code"] == "validation_error"
    assert r.json()["error"]["message"] == REFUSED
    assert r.json()["error"]["details"] == {"X-Organization": [{"code": "organizations_disabled", "message": "Organizations are not enabled"}]}


async def test_org_header_refused_for_public_actions_too(client: httpx.AsyncClient) -> None:
    r = await client.post("/api/ping", json={}, headers={"X-Organization": "1"})
    assert r.status_code == 422 and r.json()["error"]["message"] == REFUSED
    assert (await client.post("/api/ping", json={})).json() == {"organization_id": None}


async def test_org_header_refused_over_graphql(client: httpx.AsyncClient) -> None:
    r = await client.post("/graphql", json={"query": "{ ping }"}, headers={"X-Organization": "1"})
    body = r.json()
    assert [e["extensions"]["code"] for e in body["errors"]] == ["validation_error"]
    assert body["errors"][0]["message"] == REFUSED


async def test_audit_works_without_organizations(client: httpx.AsyncClient) -> None:
    from bast.audit import AuditEntry

    ada = await _create(client, "Ada")
    async with context(actor=system("test"), org=None):
        entries = await AuditEntry.query().get()
    assert [(e.action, e.outcome, e.record_id, e.organization_id) for e in entries] == [
        ("create_customer", "succeeded", ada["id"], None)
    ]
    assert not registry.metadata.tables["bast_audit_entries"].c.organization_id.foreign_keys


async def test_context_cannot_enter_an_organization_without_organizations(client: httpx.AsyncClient) -> None:
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="organizations are not enabled"):
        async with context(actor=system("test"), org=1):
            pass


async def test_no_audit_rows_or_table_with_audit_off(app_without_audit: httpx.AsyncClient) -> None:
    assert "bast_audit_entries" not in registry.metadata.tables
    assert get_hooks().audit is None
    await _create(app_without_audit, "Ada")
    listed = await app_without_audit.get("/api/customers")
    assert len(listed.json()["items"]) == 1


def test_audit_without_organizations_imports_neither_organizations_nor_auth(tmp_path: Path) -> None:
    import json
    import subprocess

    repo = Path(__file__).resolve().parent.parent
    script = f"""
import json, sys
from bast import Bast, Settings
app = Bast(features=["database", "audit"], settings=Settings(database_url="sqlite+aiosqlite://"))
from bast.models import registry
print(json.dumps({{
    "loaded": [m for m in ("bast.organizations", "bast.auth", "jwt", "argon2") if m in sys.modules],
    "tables": sorted(registry.metadata.tables),
}}))
"""
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={"PYTHONPATH": str(repo), "PATH": "/usr/bin:/bin"},
    )
    seen = json.loads(out.stdout)
    assert seen == {"loaded": [], "tables": ["bast_audit_entries", "bast_changes"]}  # the audit log and the change log
