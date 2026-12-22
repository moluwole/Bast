"""`UserStamps` on every door (17tnw2bu95x, G38 part 2, Task 4), on the Mayventory shape (tests/apps/stamps_doors.py):
an abstract base composing `SoftDelete` and `UserStamps` with its own `is_test` column, with a global and a tenant
child.

- Create, update, soft delete (the generated delete under `DELETE_MODE=soft`), restore and force delete (the
  generated delete under `hard`) through REST, GraphQL, the MCP tool door, the `/realtime` WebSocket and an internal
  call stamp the calling user, the same on every door.
- A stamp sent in a create or update input gets exactly the answer an unknown field gets, door by door, and writes
  nothing.
- Output shows each stamp as `<name>_id`, the user's id (its public id with `public_ids`), as any belongs-to shows its
  reference: never another column of the user, and GraphQL has no `createdBy` object field while `User` is not served.

On the test database (SQLite file, or `TEST_DATABASE_URL`).
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from bast import Bast, Settings
from bast._context import context, system
from bast.auth.models import User
from bast.database import engine as bast_db
from bast.organizations.models import Organization
from bast.settings import get_settings
from bast.testing import ALL_DOORS, TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url

APP = "tests.apps.stamps_doors"
FEATURES = ("database", "auth", "organizations", "mcp", "realtime")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)
MODELS = pytest.mark.parametrize("singular", ["stamped_part", "stamped_bin"])
SYSTEM = system("test")


@pytest.fixture(params=[None, "uid"], ids=["primary-keys", "public-ids"])
async def client(
    request: pytest.FixtureRequest, tmp_path: Path, settings: Settings, fresh_process: None
) -> AsyncIterator[TestClient]:
    import sys

    sys.modules.pop(APP, None)
    configured = settings.model_copy(update={"database_url": test_database_url(tmp_path)})
    built = Bast(modules=[APP], features=FEATURES, settings=configured, public_ids=request.param)
    engine = built.database.engine
    try:
        await create_tables(engine)
        async with TestClient(built) as c:
            yield c
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _model(singular: str) -> Any:
    import tests.apps.stamps_doors as module

    return getattr(module, "".join(part.title() for part in singular.split("_")))


def _ref(user: User) -> Any:
    """How output names `user`: its public id when it has one, else its id."""
    uid = getattr(user, "uid", None)
    return str(uid) if uid is not None else user.id


async def _world(client: TestClient) -> tuple[TestClient, TestClient, User, User]:
    acme: Organization = await client.orgs.create("Acme")
    ada = await client.users.create(email="ada@example.test", name="Ada", org=acme, role="admin")
    bob = await client.users.create(email="bob@example.test", name="Bob", org=acme, role="member")
    return client.as_user(ada, acme), client.as_user(bob, acme), ada, bob


async def _row(singular: str, name: str) -> Any:
    """The row named `name`, straight from the database (no soft-delete filter), None when it is gone."""
    table = _model(singular).__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        result = await ctx.session.execute(sa.select(table).where(table.c.name == name))
        return result.mappings().first()


def _stamps(row: Any) -> tuple[Any, Any]:
    return row["created_by_id"], row["updated_by_id"]


@EVERY_DOOR
@MODELS
async def test_every_door_stamps_create_update_soft_delete_restore_and_force_delete(
    client: TestClient, via: Via, singular: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_ada, as_bob, ada, bob = await _world(client)
    key = f"{singular}_id"

    created = (await as_ada.call(f"create_{singular}", {"name": "a"}, via=via)).ok()
    assert (created["created_by_id"], created["updated_by_id"]) == (_ref(ada), _ref(ada))
    assert "created_by" not in created and "updated_by" not in created
    assert "ada@example.test" not in repr(created)
    row = await _row(singular, "a")
    assert _stamps(row) == (ada.id, ada.id)

    updated = (await as_bob.call(f"update_{singular}", {key: created["id"], "name": "b"}, via=via)).ok()
    assert (updated["created_by_id"], updated["updated_by_id"]) == (_ref(ada), _ref(bob))
    assert _stamps(await _row(singular, "b")) == (ada.id, bob.id)

    monkeypatch.setattr(get_settings(), "delete_mode", "soft")
    (await as_ada.call(f"delete_{singular}", {key: created["id"]}, via=via)).ok()
    row = await _row(singular, "b")
    assert (row["is_deleted"], _stamps(row)) == (True, (ada.id, ada.id))

    argument = singular.removeprefix("stamped_")
    (await as_bob.call(f"restore_{singular}", {argument: row["id"]}, via=via)).ok()
    row = await _row(singular, "b")
    assert (row["is_deleted"], _stamps(row)) == (False, (ada.id, bob.id))

    monkeypatch.setattr(get_settings(), "delete_mode", "hard")
    (await as_ada.call(f"delete_{singular}", {key: created["id"]}, via=via)).ok()
    assert await _row(singular, "b") is None


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


async def _answer(client: TestClient, via: Via, action: str, inputs: dict[str, Any]) -> tuple[Any, Any]:
    """The refusal `inputs` get through `via`: the error code and status. GraphQL is sent as a raw document, since
    `client.call` refuses an argument the schema lacks (a mistake in a test, there)."""
    if via != "graphql":
        result = await client.call(action, inputs, via=via)
        return result.error, result.status
    arguments = ", ".join(f"{_camel(key)}: {json.dumps(value)}" for key, value in inputs.items())
    body = await client.graphql(f"mutation {{ {_camel(action)}({arguments}) {{ id }} }}")
    return [error["extensions"]["code"] for error in body.get("errors", [])], body.get("data")


@EVERY_DOOR
@MODELS
@pytest.mark.parametrize("stamp", ["created_by_id", "updated_by_id", "created_by", "updated_by"])
async def test_a_stamp_in_door_input_is_refused_on_every_door(
    client: TestClient, via: Via, singular: str, stamp: str
) -> None:
    as_ada, _, ada, bob = await _world(client)
    key = f"{singular}_id"
    forged = _ref(bob)

    unknown = await _answer(as_ada, via, f"create_{singular}", {"name": "u", "no_such_field": forged})
    refused = await _answer(as_ada, via, f"create_{singular}", {"name": "f", stamp: forged})
    assert unknown[0] and unknown[0] not in ([], None)
    assert refused == unknown
    assert await _row(singular, "f") is None and await _row(singular, "u") is None

    created = (await as_ada.call(f"create_{singular}", {"name": "a"}, via=via)).ok()
    unknown = await _answer(as_ada, via, f"update_{singular}", {key: created["id"], "no_such_field": forged})
    refused = await _answer(as_ada, via, f"update_{singular}", {key: created["id"], "name": "g", stamp: forged})
    assert unknown[0] and unknown[0] not in ([], None)
    assert refused == unknown
    row = await _row(singular, "a")
    assert row is not None and _stamps(row) == (ada.id, ada.id)


@EVERY_DOOR
@MODELS
async def test_is_deleted_in_door_input_is_refused_on_every_door(client: TestClient, via: Via, singular: str) -> None:
    """`is_deleted` is read-only on the doors: a client can neither create a row deleted nor soft-delete or restore
    one through update. It gets the answer any unknown field gets, GraphQL included."""
    as_ada, _, _, _ = await _world(client)
    key = f"{singular}_id"
    unknown = await _answer(as_ada, via, f"create_{singular}", {"name": "u", "no_such_field": True})
    refused = await _answer(as_ada, via, f"create_{singular}", {"name": "f", "is_deleted": True})
    assert unknown[0] and unknown[0] not in ([], None)
    assert refused == unknown
    assert await _row(singular, "f") is None

    created = (await as_ada.call(f"create_{singular}", {"name": "a"}, via=via)).ok()
    unknown = await _answer(as_ada, via, f"update_{singular}", {key: created["id"], "no_such_field": True})
    refused = await _answer(as_ada, via, f"update_{singular}", {key: created["id"], "name": "g", "is_deleted": True})
    assert refused == unknown
    row = await _row(singular, "a")
    assert row is not None and row["is_deleted"] is False


@EVERY_DOOR
@MODELS
async def test_is_test_is_written_and_shown_on_every_door(client: TestClient, via: Via, singular: str) -> None:
    """`is_test` is a plain writable field: a client sets it on create and update, and output shows it."""
    as_ada, _, _, _ = await _world(client)
    key = f"{singular}_id"
    created = (await as_ada.call(f"create_{singular}", {"name": "t", "is_test": True}, via=via)).ok()
    assert created["is_test"] is True
    assert (await _row(singular, "t"))["is_test"] is True
    updated = (await as_ada.call(f"update_{singular}", {key: created["id"], "is_test": False}, via=via)).ok()
    assert updated["is_test"] is False
    assert (await as_ada.call(f"get_{singular}", {key: created["id"]}, via=via)).ok()["is_test"] is False
    assert (await _row(singular, "t"))["is_test"] is False
    plain = (await as_ada.call(f"create_{singular}", {"name": "p"}, via=via)).ok()
    assert plain["is_test"] is False


@MODELS
async def test_the_stamps_are_output_only_and_graphql_shows_no_user_object(client: TestClient, singular: str) -> None:
    model = _model(singular)
    assert {"created_by_id", "updated_by_id"} <= set(model.output_model().model_fields)
    for partial in (False, True):
        assert not {"created_by_id", "updated_by_id", "created_by", "updated_by"} & set(
            model.input_model(partial=partial).model_fields
        )
    type_name = model.__name__
    body = await client.graphql(f'{{ __type(name: "{type_name}") {{ fields {{ name }} }} }}')
    names = {entry["name"] for entry in body["data"]["__type"]["fields"]}
    assert {"createdById", "updatedById"} <= names
    assert not {"createdBy", "updatedBy"} & names  # `User` is not served: no way to its email through a stamp
