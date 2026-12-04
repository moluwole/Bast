"""Audit redaction of hidden fields (`field(hidden=True)`), whatever their name: as an action
argument, inside a model input, nested in lists and dicts, and for record-parameter models; through
REST, GraphQL and jobs (tests/apps/vaultshop.py)."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from bast import Action, Bast, Context, Model, Settings, field
from bast._context import Actor, context, system
from bast._redaction import hidden_field_names, redact_hidden
from bast.actions import ActionSpec, spec_for
from bast.audit import REDACTED, AuditEntry
from bast.auth import User, hash_password, issue_access_token
from bast.crud import generate_crud
from bast.database import engine as bast_db
from bast.models import registry as models_registry

SYSTEM = system("test")
APP_MODULE = "tests.apps.vaultshop"
SECRET = SecretStr("vault-tests-secret-key-at-least-32-bytes-long")
FEATURES = ("database", "auth", "audit", "jobs")


# --- the walk: which names an action's audit entry redacts ----------------------------------------


@pytest.fixture
def vault() -> Any:
    """A model with a hidden field named like nothing sensitive (and one that is)."""

    class AuditVault(Model):
        label: str
        pin_code: str = field(hidden=True)
        note: str | None = None

        class Meta:
            global_model = True
            expose = ["create", "update"]

    try:
        yield AuditVault
    finally:
        models_registry.unregister("AuditVault")


def by_name(specs: list[ActionSpec]) -> dict[str, ActionSpec]:
    return {spec.name: spec for spec in specs}


def test_hidden_argument_of_a_generated_action_is_redacted(vault: Any) -> None:
    specs = by_name(generate_crud(vault))
    create = specs["create_audit_vault"]
    assert redact_hidden(create, {"label": "front", "pin_code": "4921", "note": "n"}) == {
        "label": "front",
        "pin_code": REDACTED,
        "note": "n",
    }
    update = specs["update_audit_vault"]
    assert redact_hidden(update, {"id": 1, "pin_code": "4921"}) == {"id": 1, "pin_code": REDACTED}


def test_hidden_field_of_a_model_input_is_redacted(vault: Any) -> None:
    vault_input: Any = vault.input_model()

    class KeepVault(Action):
        """Keep a vault given as a model input."""

        policy = "vaults.keep"

        async def handle(self, ctx: Context, item: vault_input) -> None:
            return None

    spec = spec_for(KeepVault)
    assert spec.resource is None and spec.record_params == {}
    assert "pin_code" in hidden_field_names(spec)
    assert redact_hidden(spec, {"item": {"label": "a", "pin_code": "1"}}) == {
        "item": {"label": "a", "pin_code": REDACTED}
    }


def test_hidden_fields_nested_in_lists_dicts_and_models_are_redacted(vault: Any) -> None:
    vault_input: Any = vault.input_model()
    vault_patch: Any = vault.input_model(partial=True)

    class Shelf(BaseModel):
        rows: list[dict[str, vault_patch]]

    class KeepVaults(Action):
        """Keep vaults nested in lists, dicts and another model."""

        policy = "vaults.keep"

        async def handle(
            self,
            ctx: Context,
            items: list[vault_input],
            by_label: dict[str, vault_patch] | None = None,
            shelf: Shelf | None = None,
        ) -> None:
            return None

    spec = spec_for(KeepVaults)
    inputs = {
        "items": [{"label": "a", "pin_code": "1"}, {"label": "b", "pin_code": "2"}],
        "by_label": {"a": {"pin_code": "3"}},
        "shelf": {"rows": [{"x": {"label": "c", "pin_code": "4"}}]},
    }
    assert redact_hidden(spec, inputs) == {
        "items": [{"label": "a", "pin_code": REDACTED}, {"label": "b", "pin_code": REDACTED}],
        "by_label": {"a": {"pin_code": REDACTED}},
        "shelf": {"rows": [{"x": {"label": "c", "pin_code": REDACTED}}]},
    }
    assert inputs["items"][0]["pin_code"] == "1"  # the caller's inputs are left as they were


def test_hidden_field_of_a_record_parameter_model_is_redacted(vault: Any) -> None:
    class RotatePin(Action):
        """Give a vault a new pin."""

        policy = "vaults.rotate"

        async def handle(self, ctx: Context, item: vault, pin_code: str) -> None:
            return None

    spec = spec_for(RotatePin)
    assert redact_hidden(spec, {"item_id": 3, "pin_code": "7"}) == {"item_id": 3, "pin_code": REDACTED}


def test_non_hidden_fields_and_unrelated_actions_keep_their_values(vault: Any) -> None:
    class Unrelated(Action):
        """Take a value that only shares a name with a hidden field of some other model."""

        policy = "vaults.other"

        async def handle(self, ctx: Context, pin_code: str, label: str) -> None:
            return None

    spec = spec_for(Unrelated)
    assert hidden_field_names(spec) == frozenset()
    assert redact_hidden(spec, {"pin_code": "1", "label": "x"}) == {"pin_code": "1", "label": "x"}
    create = by_name(generate_crud(vault))["create_audit_vault"]
    assert hidden_field_names(create) == frozenset({"pin_code"})


def test_hidden_names_are_computed_once_per_action(vault: Any) -> None:
    create = by_name(generate_crud(vault))["create_audit_vault"]
    assert hidden_field_names(create) is hidden_field_names(create)


# --- through the doors and the jobs runner ---------------------------------------------------------


@pytest.fixture
async def app(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/vault.db"
    built = Bast(
        modules=[APP_MODULE],
        features=FEATURES,
        settings=Settings(database_url=url, app_key=SECRET, queue_driver="memory"),
    )
    try:
        async with built.database.engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.create_all)
        yield built
    finally:
        from bast.jobs.runtime import runtime

        await runtime().close()
        async with built.database.engine.begin() as conn:
            await conn.run_sync(models_registry.metadata.drop_all)
        await built.database.engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def make_user(email: str) -> tuple[Actor, dict[str, str]]:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse battery"), name="Keeper")
        await user.save()
    actor = Actor(type="user", id=str(user.id))
    return actor, {"Authorization": f"Bearer {issue_access_token(user.id)}"}


async def audited(**where: Any) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        found = await AuditEntry.where(**where).order_by("id").get()
    return [entry for entry in found if entry.action != "context"]


async def test_rest_create_and_update_redact_the_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("rest@vault.io")
    created = await client.post("/api/lockers", json={"label": "front", "pin_code": "4921"}, headers=auth)
    assert created.status_code in (200, 201), created.text
    assert "pin_code" not in created.json()
    locker_id = created.json()["id"]
    updated = await client.patch(f"/api/lockers/{locker_id}", json={"pin_code": "8833"}, headers=auth)
    assert updated.status_code == 200, updated.text

    entries = await audited(via="rest")
    assert [(e.action, e.outcome) for e in entries] == [("create_locker", "succeeded"), ("update_locker", "succeeded")]
    assert entries[0].inputs == {"label": "front", "pin_code": REDACTED}
    assert entries[1].inputs["pin_code"] == REDACTED
    assert "4921" not in repr([e.inputs for e in entries]) and "8833" not in repr([e.inputs for e in entries])


async def test_rest_model_inputs_nested_in_lists_and_dicts_are_redacted(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("stash@vault.io")
    body = {
        "locker": {"label": "a", "pin_code": "1111"},
        "more": [{"label": "b", "pin_code": "2222"}],
        "patches": {"c": {"pin_code": "3333"}},
    }
    r = await client.post("/api/stash-lockers", json=body, headers=auth)
    assert r.status_code == 200, r.text

    [entry] = await audited(via="rest", action="stash_lockers")
    assert entry.inputs == {
        "locker": {"label": "a", "pin_code": REDACTED},
        "more": [{"label": "b", "pin_code": REDACTED}],
        "patches": {"c": {"label": None, "pin_code": REDACTED}},
    }


async def test_graphql_create_redacts_the_hidden_field(client: httpx.AsyncClient) -> None:
    _, auth = await make_user("gql@vault.io")
    r = await client.post(
        "/graphql",
        json={"query": 'mutation { createLocker(label: "back", pinCode: "5150") { id label } }'},
        headers=auth,
    )
    assert "errors" not in r.json(), r.json()

    [entry] = await audited(via="graphql")
    assert (entry.action, entry.outcome) == ("create_locker", "succeeded")
    assert entry.inputs == {"label": "back", "pin_code": REDACTED}


async def test_a_job_run_redacts_the_hidden_argument_and_model_input(app: Bast) -> None:
    from bast.jobs import run_pending

    actor, _ = await make_user("job@vault.io")
    shop = sys.modules[APP_MODULE]
    await shop.SealLocker.dispatch(actor=actor, pin_code="6060", replacement={"label": "r", "pin_code": "7070"})
    assert await run_pending() == 1

    [entry] = await audited(via="job")
    assert (entry.action, entry.outcome) == ("seal_locker", "succeeded")
    assert entry.inputs == {"pin_code": REDACTED, "replacement": {"label": "r", "pin_code": REDACTED}}


async def test_a_job_stopped_before_its_run_redacts_the_hidden_argument(app: Bast) -> None:
    from bast.jobs import run_pending

    gone = Actor(type="user", id="424242")  # no such user: refused before the run
    shop = sys.modules[APP_MODULE]
    await shop.SealLocker.dispatch(actor=gone, pin_code="6060", replacement={"label": "r", "pin_code": "7070"})
    assert await run_pending() == 1

    [entry] = await audited(via="job")
    assert (entry.action, entry.outcome) == ("seal_locker", "denied")
    assert entry.inputs == {"pin_code": REDACTED, "replacement": {"label": "r", "pin_code": REDACTED}}
