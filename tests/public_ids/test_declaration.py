"""Declaring a public id: `Meta.public_id` per model, `public_ids` per app, and what the output then shows."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from bast import Model, field
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.fields import PortableUUID
from tests.conftest import ALL_FEATURES

ALL = frozenset(ALL_FEATURES)
NOW = datetime(2026, 12, 15, tzinfo=UTC)


def test_meta_public_id_names_the_field() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Gadget(Model):
            uid: UUID = field(unique=True, default=uuid4, read_only=True)
            name: str

            class Meta:
                global_model = True
                public_id = "uid"

        registry.configure(features=ALL)
        assert Gadget.__bast__.public_id == "uid"


def test_no_public_id_by_default() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Widget(Model):
            name: str

            class Meta:
                global_model = True

        registry.configure(features=ALL)
        assert Widget.__bast__.public_id is None
        assert "id" in Widget.output_model().model_fields
        assert Widget.output_model().model_fields["id"].annotation is int


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ("missing", "public_id names 'uid', which is not a field"),
        ("not_unique", "must be unique"),
        ("nullable", "cannot be nullable"),
        ("hidden", "cannot be hidden"),
        ("number", "must be a UUID or a str"),
        ("not_text", "must be a string"),
    ],
)
def test_a_public_id_field_must_identify_a_record(declaration: str, message: str) -> None:
    fields = {
        "missing": {},
        "not_unique": {"uid": (UUID, field(default=uuid4))},
        "nullable": {"uid": (UUID | None, field(unique=True, default=None))},
        "hidden": {"uid": (UUID, field(unique=True, default=uuid4, hidden=True))},
        "number": {"uid": (int, field(unique=True, default=0))},
        "not_text": {"uid": (str, field(unique=True, max_length=10))},
    }[declaration]
    public = 5 if declaration == "not_text" else "uid"
    namespace: dict[str, object] = {
        "__annotations__": {name: tp for name, (tp, _) in fields.items()},
        **{name: value for name, (_, value) in fields.items()},
        "Meta": type("Meta", (), {"global_model": True, "public_id": public}),
    }
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match=message):
            type("Faulty", (Model,), namespace)
            registry.configure(features=ALL)


def test_a_slug_can_be_the_public_id() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Topic(Model):
            slug: str = field(unique=True, max_length=60, read_only=True)

            class Meta:
                global_model = True
                public_id = "slug"

        registry.configure(features=ALL)
        output = Topic.output_model()
        record = Topic(slug="hello")
        record.id, record.created_at, record.updated_at = 7, NOW, NOW
        assert output.model_validate(record).model_dump(mode="json") == {
            "id": "hello",
            "created_at": "2026-12-15T00:00:00Z",
            "updated_at": "2026-12-15T00:00:00Z",
        }


def test_the_output_shows_the_public_id_as_id_and_never_the_pk() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Gizmo(Model):
            uid: UUID = field(unique=True, default=uuid4, read_only=True)
            name: str

            class Meta:
                global_model = True
                public_id = "uid"

        registry.configure(features=ALL)
        record = Gizmo(name="a")
        record.id, record.created_at, record.updated_at = 41, NOW, NOW
        dumped = Gizmo.output_model().model_validate(record).model_dump(mode="json")
        assert dumped == {
            "id": str(record.uid),
            "name": "a",
            "created_at": "2026-12-15T00:00:00Z",
            "updated_at": "2026-12-15T00:00:00Z",
        }
        assert 41 not in dumped.values()


def test_app_wide_public_ids_generate_the_field_on_every_model() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Plain(Model):
            name: str

            class Meta:
                global_model = True

        registry.configure(features=ALL, public_ids="uid")
        try:
            for model in (Plain, registry.models["User"], registry.models["Organization"]):
                info = model.__bast__
                assert info.public_id == "uid", model
                spec = info.fields["uid"]
                assert spec.python_type is UUID and spec.unique and spec.read_only and spec.default_is_factory
                assert isinstance(model.__table__.c["uid"].type, PortableUUID)
            assert Plain().uid != Plain().uid  # pyright: ignore[reportAttributeAccessIssue]
        finally:
            registry.configure(features=ALL)
        assert "uid" not in Plain.__bast__.fields
        assert "uid" not in registry.metadata.tables["plains"].c


def test_app_wide_public_ids_use_a_field_the_model_declares() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Own(Model):
            uid: UUID = field(unique=True, default=uuid4, read_only=True)

            class Meta:
                global_model = True

        registry.configure(features=ALL, public_ids="uid")
        try:
            assert Own.__bast__.public_id == "uid"
            assert Own.__bast__.fields["uid"] is Own.__bast__.declared_fields["uid"]  # as declared
        finally:
            registry.configure(features=ALL)


def test_meta_public_id_wins_over_the_app_wide_name() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Tag(Model):
            slug: str = field(unique=True, max_length=40, read_only=True)

            class Meta:
                global_model = True
                public_id = "slug"

        registry.configure(features=ALL, public_ids="uid")
        try:
            assert Tag.__bast__.public_id == "slug"
            assert "uid" not in Tag.__bast__.fields
        finally:
            registry.configure(features=ALL)


def test_app_wide_public_ids_refuse_a_declared_field_that_cannot_be_one() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Clash(Model):
            uid: str

            class Meta:
                global_model = True

        with pytest.raises(ConfigurationError, match=r"Clash\.uid.*must be unique"):
            registry.configure(features=ALL, public_ids="uid")
    registry.configure(features=ALL)


def test_a_belongs_to_a_model_without_a_public_id_is_refused() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Owner(Model):
            name: str

            class Meta:
                global_model = True

        class Pet(Model):
            uid: UUID = field(unique=True, default=uuid4, read_only=True)
            owner: Owner

            class Meta:
                global_model = True
                public_id = "uid"

        with pytest.raises(ConfigurationError, match=r"Pet\.owner.*Owner has no public id"):
            registry.configure(features=ALL)
    registry.configure(features=ALL)


def test_a_text_public_id_refuses_what_is_not_one() -> None:
    """A text public id takes a non-empty str within its length; an int is never one, in or out."""
    from pydantic import BaseModel, ValidationError

    from bast.errors import validation_details
    from bast.models.ids import model_ref, shown_ref

    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class Topic(Model):
            slug: str = field(unique=True, max_length=60, read_only=True)

            class Meta:
                global_model = True
                public_id = "slug"

        registry.configure(features=ALL)

        class In(BaseModel):
            topic: model_ref("Topic")  # pyright: ignore[reportInvalidTypeForm]

        class Out(BaseModel):
            id: shown_ref("Topic")  # pyright: ignore[reportInvalidTypeForm]

        for model, given, message in (
            (In, {"topic": 7}, "Input should be a valid Topic id"),
            (In, {"topic": "x" * 61}, "Input should be a valid Topic id"),
            (Out, {"id": 7}, "A Topic id shown to a client is its public id"),
        ):
            with pytest.raises(ValidationError) as refused:
                model.model_validate(given)
            [field_name] = given
            assert validation_details(refused.value.errors(include_input=False), given) == {
                field_name: [{"code": "public_id", "message": message}]
            }
        assert In.model_validate({"topic": "hello"}).topic == "hello"
