"""Per-model public ids (`Meta.public_id`, no app-wide setting): a slug and a UUID name records on REST and
GraphQL, a belongs-to input, output and filter take the target's public id, and a model without one keeps
its primary key."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast, Settings
from bast._context import context
from bast.database import engine as bast_db
from bast.models import registry
from tests.support.public_ids import SECRET, SYSTEM, http_client

APP = "tests.apps.public_relations"


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    sys.modules.pop(APP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/relations.db"
    app = Bast(modules=[APP], features=("database", "auth"), settings=Settings(database_url=url, app_key=SECRET))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        async with http_client(app) as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def _shelf(client: httpx.AsyncClient, slug: str = "fiction") -> dict[str, Any]:
    """A shelf named `slug`: a public id is read_only, so a client cannot choose it; the test sets it in code."""
    shelf = sys.modules[APP].Shelf(slug=slug, label=slug.title())
    async with context(actor=SYSTEM, org=None):
        await shelf.save()
    fetched = await client.get(f"/api/shelves/{slug}")
    assert fetched.status_code == 200, fetched.text
    return fetched.json()


async def test_a_slug_names_the_record_and_no_key_is_answered(client: httpx.AsyncClient) -> None:
    shelf = await _shelf(client)
    assert shelf == {"id": "fiction", "label": "Fiction", **{k: shelf[k] for k in ("created_at", "updated_at")}}
    assert (await client.get("/api/shelves/fiction")).json()["label"] == "Fiction"
    renamed = await client.patch("/api/shelves/fiction", json={"label": "Novels"})
    assert renamed.status_code == 200 and renamed.json()["id"] == "fiction"
    assert (await client.get("/api/shelves/1")).status_code == 404  # its primary key names nothing
    assert (await client.delete("/api/shelves/fiction")).status_code == 204
    assert (await client.get("/api/shelves/fiction")).status_code == 404


async def test_a_belongs_to_input_output_and_filter_take_the_targets_public_id(client: httpx.AsyncClient) -> None:
    await _shelf(client, "fiction")
    await _shelf(client, "poetry")
    created = await client.post("/api/books", json={"title": "Dune", "shelf_id": "fiction"})
    assert created.status_code == 201, created.text
    book = created.json()
    assert book["shelf_id"] == "fiction" and len(book["id"]) == 36 and "uid" not in book
    await client.post("/api/books", json={"title": "Odes", "shelf_id": "poetry"})

    on_fiction = (await client.get("/api/books", params={"shelf_id": "fiction"})).json()
    assert [b["title"] for b in on_fiction["items"]] == ["Dune"]
    moved = await client.patch(f"/api/books/{book['id']}", json={"shelf_id": "poetry"})
    assert moved.status_code == 200 and moved.json()["shelf_id"] == "poetry"
    assert [b["title"] for b in (await client.get("/api/books", params={"shelf_id": "fiction"})).json()["items"]] == []


async def test_an_unknown_or_integer_reference_is_refused_without_a_key(client: httpx.AsyncClient) -> None:
    await _shelf(client)
    unknown = await client.post("/api/books", json={"title": "Dune", "shelf_id": "nowhere"})
    as_int = await client.post("/api/books", json={"title": "Dune", "shelf_id": 1})
    assert unknown.status_code == as_int.status_code == 422
    assert unknown.json()["error"]["details"] == {"shelf_id": [{"code": "not_found", "message": "No Shelf with this id"}]}
    assert "1" not in str(as_int.json()["error"]["details"])


async def test_a_model_without_a_public_id_keeps_its_primary_key(client: httpx.AsyncClient) -> None:
    created = (await client.post("/api/notes", json={"text": "hi"})).json()
    assert isinstance(created["id"], int)
    assert (await client.get(f"/api/notes/{created['id']}")).json()["text"] == "hi"


async def test_a_model_without_a_public_id_names_its_public_targets_by_their_public_id(
    client: httpx.AsyncClient,
) -> None:
    await _shelf(client)
    created = await client.post("/api/notes", json={"text": "hi", "shelf_id": "fiction"})
    assert created.status_code == 201, created.text
    note = created.json()
    assert note["shelf_id"] == "fiction" and isinstance(note["id"], int)
    assert (await client.get(f"/api/notes/{note['id']}")).json()["shelf_id"] == "fiction"
    assert [n["shelf_id"] for n in (await client.get("/api/notes?shelf_id=fiction")).json()["items"]] == ["fiction"]
    moved = await client.patch(f"/api/notes/{note['id']}", json={"shelf_id": None})
    assert moved.status_code == 200 and moved.json()["shelf_id"] is None
    assert (await client.post("/api/notes", json={"text": "x", "shelf_id": 1})).status_code == 422
    query = '{ note(id: %d) { id shelfId shelf { id } } }' % note["id"]
    await client.patch(f"/api/notes/{note['id']}", json={"shelf_id": "fiction"})
    answer = (await client.post("/graphql", json={"query": query})).json()
    assert answer["data"]["note"]["shelfId"] == "fiction" and answer["data"]["note"]["shelf"] == {"id": "fiction"}, answer


async def test_graphql_types_each_id_by_its_model(client: httpx.AsyncClient) -> None:
    await _shelf(client)
    query = 'mutation { createBook(title: "Dune", shelfId: "fiction") { id shelfId shelf { id label } } }'
    answer = (await client.post("/graphql", json={"query": query})).json()
    assert "errors" not in answer, answer
    book = answer["data"]["createBook"]
    assert book["shelfId"] == "fiction" and book["shelf"] == {"id": "fiction", "label": "Fiction"}
    fetched = (await client.post("/graphql", json={"query": f'{{ book(id: "{book["id"]}") {{ title }} }}'})).json()
    assert fetched["data"]["book"] == {"title": "Dune"}
    note = (await client.post("/graphql", json={"query": 'mutation { createNote(text: "x") { id } }'})).json()
    assert isinstance(note["data"]["createNote"]["id"], int)
