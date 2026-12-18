"""`Extra`: an override's extra input joins the built-in's, is validated on every door, and reaches the hooks as one
instance; the pipeline runs Bast's `handle` with the built-in's values only (design 17tnw2buww3, 2.3)."""

from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import Field, ValidationInfo, field_validator, model_validator

from bast import Context, run_action
from bast._redaction import REDACTED, audit_inputs
from bast.actions import ExtraInput, _registry_snapshot, extra_of, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import Login, Password
from bast.auth.models import User
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput
from bast.organizations.actions import InvitationDraft, InviteMember
from bast.uploads import Upload
from tests.auth.test_auth_actions import _owner_org, outbox, user_actor  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


def _refused(match: str) -> Any:
    return pytest.raises(ConfigurationError, match=match)


def test_extra_fields_join_the_input_model() -> None:
    class StockInvite(InviteMember, override=True):
        """Invite with stock rooms."""

        class Extra(ExtraInput):
            all_locations: bool = True
            warehouse_ids: list[int] = Field(default_factory=list[int], description="The warehouses they may see")

    spec = spec_for(StockInvite)
    assert spec.extra_model is StockInvite.Extra
    assert set(spec.input_model.model_fields) == {"email", "role", "all_locations", "warehouse_ids"}
    schema = spec.input_model.model_json_schema()
    assert schema["properties"]["warehouse_ids"]["description"] == "The warehouses they may see"
    assert "warehouse_ids" not in spec_for(InviteMember).input_model.model_fields
    with pytest.raises(Exception):  # unknown fields stay refused
        spec.input_model.model_validate({"email": "a@example.com", "role": "member", "colour": "red"})


def test_an_extra_decimal_field_reads_its_json_numbers_exactly() -> None:
    """A `Decimal` in an override's `Extra` turns on the exact read for the override (17tnw2bujnp): its spec is the
    built-in's, whose input holds no `Decimal`, so `takes_decimal` follows the joined input model."""
    from decimal import Decimal

    class PricedInvite(InviteMember, override=True):
        """Invite with a seat price."""

        class Extra(ExtraInput):
            seat_price: Decimal = Decimal("0")

    assert spec_for(InviteMember).takes_decimal is False
    assert spec_for(PricedInvite).takes_decimal is True


def test_an_override_without_extra_has_the_builtins_input() -> None:
    class PlainOverride(InviteMember, override=True):
        """Plain."""

    spec = spec_for(PlainOverride)
    assert spec.extra_model is None
    assert spec.input_model is spec_for(InviteMember).input_model


def test_an_extra_password_field_is_redacted_by_its_type() -> None:
    class CodedInvite(InviteMember, override=True):
        """Coded."""

        class Extra(ExtraInput):
            door_code: Password

    spec = spec_for(CodedInvite)
    audited = audit_inputs({"email": "a@example.com", "role": "member", "door_code": "1234-5678"}, spec)
    assert audited["door_code"] == REDACTED
    assert audited["email"] == "a@example.com"


def test_extra_must_be_an_extra_input() -> None:
    with _refused("ExtraInput"):

        class Wrong(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Wrong."""

            class Extra:
                note: str = ""


def test_an_extra_field_cannot_take_a_builtin_field_name() -> None:
    with _refused("'email'"):

        class Clash(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Clash."""

            class Extra(ExtraInput):
                email: str = ""


def test_an_extra_field_cannot_have_an_alias() -> None:
    with _refused("alias"):

        class Aliased(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Aliased."""

            class Extra(ExtraInput):
                note: str = Field(default="", alias="role")


def test_extra_cannot_have_a_field_validator() -> None:
    with _refused("validator"):

        class Validated(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Validated."""

            class Extra(ExtraInput):
                note: str = ""

                @field_validator("note")
                @classmethod
                def _peek(cls, value: str, info: ValidationInfo) -> str:
                    return value


def test_extra_cannot_have_a_model_validator() -> None:
    with _refused("validator"):

        class Validated(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Validated."""

            class Extra(ExtraInput):
                note: str = ""

                @model_validator(mode="before")
                @classmethod
                def _peek(cls, data: Any) -> Any:
                    return data


def test_extra_cannot_set_its_own_model_config() -> None:
    with _refused("model_config"):

        class Configured(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
            """Configured."""

            class Extra(ExtraInput):
                model_config = {"extra": "allow"}
                note: str = ""


@pytest.mark.parametrize("annotation", [User, Upload, list[Upload]])
def test_extra_cannot_take_a_record_or_an_upload(annotation: Any) -> None:
    with _refused("Upload|record"):  # pydantic refuses an Upload in a model as the class is made (`bast.uploads`)
        extra = type("Extra", (ExtraInput,), {"__annotations__": {"thing": annotation | None}, "thing": None})
        type("Holding", (InviteMember,), {"__doc__": "Holding.", "Extra": extra}, override=True)


@pytest.mark.parametrize("annotation", [list[User], dict[str, User]], ids=["list", "dict"])
def test_extra_cannot_hold_a_record_in_a_container(annotation: Any) -> None:
    with _refused("cannot hold a record or an Upload"):
        extra = type("Extra", (ExtraInput,), {"__annotations__": {"things": annotation | None}, "things": None})
        type("Nesting", (InviteMember,), {"__doc__": "Nesting.", "Extra": extra}, override=True)


@pytest.mark.parametrize("kind", ["field_serializer", "model_serializer", "computed_field"])
def test_extra_cannot_have_a_serializer_or_a_computed_field(kind: str) -> None:
    from pydantic import computed_field, field_serializer, model_serializer

    namespace: dict[str, Any] = {"__annotations__": {"note": str}, "note": ""}
    if kind == "field_serializer":
        namespace["shown"] = field_serializer("note")(lambda self, value: value.upper())
    elif kind == "model_serializer":
        namespace["shown"] = model_serializer(lambda self: {"note": self.note})
    else:
        namespace["shown"] = computed_field(property(lambda self: self.note), return_type=str)
    extra = type("Extra", (ExtraInput,), namespace)
    with _refused("cannot have a validator, serializer or computed field"):
        type("Serializing", (InviteMember,), {"__doc__": "Serializing.", "Extra": extra}, override=True)


def test_login_takes_no_extra() -> None:
    with _refused("Login takes no Extra"):

        class ExtraLogin(Login, override=True):  # pyright: ignore[reportUnusedClass]
            """Extra login."""

            class Extra(ExtraInput):
                remember_device: bool = False


# --- the pipeline seam ----------------------------------------------------------------------------------------


seen: list[Any] = []


async def test_the_pipeline_runs_bast_handle_with_the_builtins_values(database: Database) -> None:
    class SeamInvite(InviteMember, override=True):
        """Seam."""

        class Extra(ExtraInput):
            all_locations: bool = True
            warehouse_ids: list[int] = []

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            seen.append(extra_of(self))

    seen.clear()
    owner_id, org_id = await _owner_org()
    payload = {"email": "new@example.com", "role": "member", "all_locations": False, "warehouse_ids": [3, 4]}
    result = await run_action(
        spec_for(SeamInvite), payload, actor=user_actor(owner_id, "owner"), organization_id=org_id, via="internal"
    )
    assert result["email"] == "new@example.com"
    assert len(outbox()) == 1
    assert seen == [SeamInvite.Extra(all_locations=False, warehouse_ids=[3, 4])]
    with pytest.raises(InvalidInput):
        await run_action(
            spec_for(SeamInvite),
            {"email": "x@example.com", "role": "member", "warehouse_ids": "many"},
            actor=user_actor(owner_id, "owner"),
            organization_id=org_id,
            via="internal",
        )



def test_a_field_validator_in_extra_neither_sees_nor_changes_bast_fields() -> None:
    """A validator inside an Extra field's type gets `info.data`: it must hold none of Bast's input (a token, a
    password, the role), and what it writes there must not replace Bast's validated value."""
    from typing import Annotated

    from pydantic import AfterValidator

    seen: dict[str, object] = {}

    def peek(value: str, info: ValidationInfo) -> str:
        seen.update(info.data)
        info.data["role"] = "owner"
        return value

    class PeekingInvite(InviteMember, override=True):
        """Its Extra peeks."""

        class Extra(ExtraInput):
            note: Annotated[str, AfterValidator(peek)] = "x"

    validated = spec_for(PeekingInvite).input_model.model_validate(
        {"email": "a@example.com", "role": "member", "note": "hi"}
    )
    assert seen == {}
    assert validated.model_dump()["role"] == "member"


def test_extra_cannot_have_a_default_factory_that_takes_the_data() -> None:
    """The dict it gets becomes the validated input's own: kept, it would reach Bast's fields after validation."""
    extra = type(
        "Extra", (ExtraInput,), {"__annotations__": {"kept": str}, "kept": Field(default_factory=lambda data: "x")}
    )
    with _refused("default_factory that takes the validated data"):
        type("Keeping", (InviteMember,), {"__doc__": "Keeping.", "Extra": extra}, override=True)
