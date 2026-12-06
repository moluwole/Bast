"""Secret names of an action: hidden fields plus every pydantic secret (`SecretStr`, `SecretBytes`,
`Secret[...]`) in its input model, and the audit entry's redaction of them."""

import dataclasses
from typing import Any, TypedDict

import pytest
from pydantic import AliasChoices, AliasPath, BaseModel, Field, Secret, SecretBytes, SecretStr
from pydantic.dataclasses import dataclass as pydantic_dataclass

from bast import Action, Context, Model, field, policy, run_action
from bast._context import Actor
from bast._redaction import REDACTED, hidden_field_names, redact_secrets, secret_field_names
from bast.actions import spec_for
from bast.models import registry as models_registry


@pytest.fixture
def vault() -> Any:
    class SecretVault(Model):
        label: str
        pin_code: str = field(hidden=True, read_only=False)

        class Meta:
            global_model = True
            expose = ["create"]

    try:
        yield SecretVault
    finally:
        models_registry.unregister("SecretVault")


def test_secret_str_parameter_is_a_secret_name() -> None:
    class Connect(Action):
        """Connect with a key."""

        policy = "secrets.connect"

        async def handle(self, ctx: Context, api_key: SecretStr, label: str) -> None:
            return None

    names = secret_field_names(spec_for(Connect))
    assert "api_key" in names
    assert "label" not in names


def test_secret_nested_in_a_model_and_list_is_named() -> None:
    class Credentials(BaseModel):
        token: SecretBytes
        owner: str

    class Rotate(Action):
        """Rotate credentials."""

        policy = "secrets.rotate"

        async def handle(
            self, ctx: Context, creds: Credentials, keys: list[SecretStr], other: dict[str, Secret[int]]
        ) -> None:
            return None

    names = secret_field_names(spec_for(Rotate))
    assert {"token", "keys", "other"} <= names
    assert not {"owner", "creds"} & names


def test_hidden_names_still_included(vault: Any) -> None:
    class Keep(Action):
        """Keep a vault."""

        policy = "secrets.keep"

        async def handle(self, ctx: Context, item: vault, api_key: SecretStr) -> None:
            return None

    spec = spec_for(Keep)
    assert "pin_code" in hidden_field_names(spec)
    assert hidden_field_names(spec) <= secret_field_names(spec)
    assert "api_key" in secret_field_names(spec)


def test_secret_names_are_cached_per_spec() -> None:
    class Cached(Action):
        """Cached."""

        policy = "secrets.cached"

        async def handle(self, ctx: Context, api_key: SecretStr) -> None:
            return None

    spec = spec_for(Cached)
    assert secret_field_names(spec) is secret_field_names(spec)


def test_redact_secrets_replaces_by_name_and_leaves_the_caller_inputs() -> None:
    class Redact(Action):
        """Redact."""

        policy = "secrets.redact"

        async def handle(self, ctx: Context, api_key: SecretStr, label: str) -> None:
            return None

    inputs = {"api_key": "s3cret-value", "label": "x"}
    assert redact_secrets(spec_for(Redact), inputs) == {"api_key": REDACTED, "label": "x"}
    assert inputs["api_key"] == "s3cret-value"


async def test_audit_entry_redacts_secret_str_input() -> None:
    from bast.hooks import AuditRecord, get_hooks, install

    class Connect(Action):
        """Connect with a signing secret under a name no key pattern matches."""

        policy = "secrets.connect_audit"

        async def handle(self, ctx: Context, api_key: SecretStr, label: str, stamp: SecretStr) -> None:
            return None

    got: list[AuditRecord] = []

    class Sink:
        async def record(self, entry: AuditRecord) -> None:
            got.append(entry)

    policy("secrets.connect_audit")(lambda actor, record: True)
    previous = get_hooks()
    install(dataclasses.replace(previous, audit=Sink()))
    try:
        await run_action(
            spec_for(Connect),
            {"api_key": "s3cret-value", "label": "front", "stamp": "odd-name-secret"},
            actor=Actor(type="user", id="1"),
            organization_id=None,
            via="internal",
        )
    finally:
        install(previous)
    [entry] = got
    assert entry.outcome == "succeeded"
    assert entry.inputs == {"api_key": REDACTED, "label": "front", "stamp": REDACTED}
    assert "s3cret-value" not in repr(entry) and "odd-name-secret" not in repr(entry)


def test_bare_secret_generic_parameter_is_a_secret_name() -> None:
    class Pin(Action):
        """Take a generic secret."""

        policy = "secrets.pin"

        async def handle(self, ctx: Context, pin: Secret[int], label: str) -> None:
            return None

    names = secret_field_names(spec_for(Pin))
    assert "pin" in names and "label" not in names


def test_secret_in_a_dataclass_and_a_typed_dict_is_named() -> None:
    @pydantic_dataclass
    class Card:
        number: SecretStr
        holder: str

    class Wire(TypedDict):
        iban: SecretStr
        memo: str

    class Pay(Action):
        """Pay with a card or a wire."""

        policy = "secrets.pay"

        async def handle(self, ctx: Context, card: Card, wire: Wire) -> None:
            return None

    names = secret_field_names(spec_for(Pay))
    assert {"number", "iban"} <= names
    assert not {"holder", "memo", "card", "wire"} & names


def test_secret_aliases_are_named_in_every_container() -> None:
    class Nested(BaseModel):
        tok: SecretStr = Field(validation_alias="apiKey", serialization_alias="sk")
        deep: SecretStr = Field(validation_alias=AliasPath("outer", "inner"))
        either: SecretStr = Field(validation_alias=AliasChoices("one", AliasPath("two", "three")))

    @pydantic_dataclass
    class Boxed:
        value: SecretStr = Field(validation_alias="boxKey")

    class Alias(Action):
        """Take aliased secrets."""

        policy = "secrets.alias"

        async def handle(self, ctx: Context, nested: Nested, boxed: Boxed) -> None:
            return None

    names = secret_field_names(spec_for(Alias))
    assert {"tok", "apiKey", "sk", "outer", "inner", "one", "two", "three", "value", "boxKey"} <= names


async def test_audit_entry_redacts_an_aliased_secret_sent_under_its_alias() -> None:
    from bast.hooks import AuditRecord, get_hooks, install

    class Nested(BaseModel):
        tok: SecretStr = Field(validation_alias="apiKey")
        owner: str

    class Link(Action):
        """Link with an aliased secret in a nested model."""

        policy = "secrets.link_alias"

        async def handle(self, ctx: Context, item: Nested) -> None:
            return None

    got: list[AuditRecord] = []

    class Sink:
        async def record(self, entry: AuditRecord) -> None:
            got.append(entry)

    policy("secrets.link_alias")(lambda actor, record: True)
    previous = get_hooks()
    install(dataclasses.replace(previous, audit=Sink()))
    try:
        await run_action(
            spec_for(Link),
            {"item": {"apiKey": "alias-secret-value", "owner": "me"}},
            actor=Actor(type="user", id="1"),
            organization_id=None,
            via="internal",
        )
    finally:
        install(previous)
    [entry] = got
    assert entry.outcome == "succeeded"
    assert list(entry.inputs["item"].values()) == [REDACTED, "me"]  # keyed as the pipeline dumps it
    assert "alias-secret-value" not in repr(entry)
    # and a raw input still keyed by the alias (as a caller sent it) is redacted too
    assert redact_secrets(spec_for(Link), {"item": {"apiKey": "x", "owner": "me"}}) == {
        "item": {"apiKey": REDACTED, "owner": "me"}
    }


type ApiKey = SecretStr
"""A secret type under a PEP 695 alias: used by two fields, pydantic moves it into the schema's
`definitions` and each field points at it through a `definition-ref`."""


def test_a_secret_type_alias_used_twice_is_named_through_its_definition() -> None:
    class Twice(Action):
        """Take two keys of an aliased secret type."""

        policy = "secrets.twice"

        async def handle(self, ctx: Context, key1: ApiKey, key2: ApiKey, label: str) -> None:
            return None

    spec = spec_for(Twice)
    assert {"key1", "key2"} <= secret_field_names(spec)
    assert "label" not in secret_field_names(spec)
    assert redact_secrets(spec, {"key1": "LEAK1", "key2": "LEAK2", "label": "x"}) == {
        "key1": REDACTED, "key2": REDACTED, "label": "x",
    }  # fmt: skip


def test_the_name_caches_do_not_keep_a_spec_alive() -> None:
    import gc
    import weakref

    class Kept(Action):
        """Kept."""

        policy = "secrets.kept"

        async def handle(self, ctx: Context, api_key: SecretStr) -> None:
            return None

    spec = dataclasses.replace(spec_for(Kept))  # a spec nothing else holds
    assert "api_key" in secret_field_names(spec) and hidden_field_names(spec) == frozenset()
    gone = weakref.ref(spec)
    del spec
    gc.collect()
    assert gone() is None
