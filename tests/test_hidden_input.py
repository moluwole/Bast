"""A hidden field is read-only by default: the generated create and update refuse it through REST
and GraphQL, while `field(hidden=True, read_only=False)` is an accepted, never-returned write-only
field (tests/apps/vaultshop.py)."""

from typing import Any

import httpx

from bast._context import context, system
from tests.test_audit_hidden import app, client, make_user  # noqa: F401  (fixtures)

SYSTEM = system("test")


async def stored(model_name: str) -> list[Any]:
    from bast.models import registry as models_registry

    model = models_registry.resolve(model_name)
    async with context(actor=SYSTEM, org=None):
        return list(await model.query().get())


async def test_rest_create_refuses_a_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("a@vault.io")
    r = await client.post("/api/keycards", json={"label": "a", "digest": "x"}, headers=auth)
    assert r.status_code == 422, r.text
    assert "validation_error" in r.text
    assert await stored("Keycard") == []


async def test_rest_update_refuses_a_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("b@vault.io")
    created = await client.post("/api/keycards", json={"label": "a"}, headers=auth)
    assert created.status_code == 201, created.text
    r = await client.patch(f"/api/keycards/{created.json()['id']}", json={"digest": "x"}, headers=auth)
    assert r.status_code == 422, r.text
    [card] = await stored("Keycard")
    assert card.digest is None


async def test_graphql_create_refuses_a_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("c@vault.io")
    r = await client.post(
        "/graphql",
        json={"query": 'mutation { createKeycard(label: "a", digest: "x") { id } }'},
        headers=auth,
    )
    assert r.json().get("errors"), r.json()
    assert await stored("Keycard") == []


async def test_graphql_input_has_no_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("d@vault.io")
    query = """{ __schema { mutationType { fields { name args { name } } } } }"""
    r = await client.post("/graphql", json={"query": query}, headers=auth)
    fields = {f["name"]: {a["name"] for a in f["args"]} for f in r.json()["data"]["__schema"]["mutationType"]["fields"]}
    assert "label" in fields["createKeycard"]
    assert "digest" not in fields["createKeycard"]
    assert "digest" not in fields["updateKeycard"]
    assert "pinCode" in fields["createLocker"]  # the write-only opt-in is still an input


async def test_write_only_hidden_field_is_accepted_and_never_returned(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("e@vault.io")
    r = await client.post("/api/lockers", json={"label": "f", "pin_code": "1"}, headers=auth)
    assert r.status_code == 201, r.text
    assert "pin_code" not in r.json()
    [locker] = await stored("Locker")
    assert locker.pin_code == "1"


async def test_graphql_update_refuses_a_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("f@vault.io")
    created = await client.post("/api/keycards", json={"label": "a"}, headers=auth)
    assert created.status_code == 201, created.text
    r = await client.post(
        "/graphql",
        json={"query": f'mutation {{ updateKeycard(id: {created.json()["id"]}, digest: "x") {{ id }} }}'},
        headers=auth,
    )
    assert r.json().get("errors"), r.json()
    [card] = await stored("Keycard")
    assert card.digest is None


async def test_write_only_hidden_field_can_be_replaced_by_rest_update(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("g@vault.io")
    created = await client.post("/api/lockers", json={"label": "f", "pin_code": "1"}, headers=auth)
    assert created.status_code == 201, created.text
    r = await client.patch(f"/api/lockers/{created.json()['id']}", json={"pin_code": "2"}, headers=auth)
    assert r.status_code == 200, r.text
    assert "pin_code" not in r.json()
    [locker] = await stored("Locker")
    assert locker.pin_code == "2"


async def test_write_only_hidden_field_can_be_replaced_by_graphql_update(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("h@vault.io")
    created = await client.post("/api/lockers", json={"label": "f", "pin_code": "1"}, headers=auth)
    assert created.status_code == 201, created.text
    r = await client.post(
        "/graphql",
        json={"query": f'mutation {{ updateLocker(id: {created.json()["id"]}, pinCode: "3") {{ id }} }}'},
        headers=auth,
    )
    assert "errors" not in r.json(), r.json()
    [locker] = await stored("Locker")
    assert locker.pin_code == "3"
