"""The change log's diff and masking (17tnw2bu95x, item 5): `bast.change_log.diff` keeps only the keys that changed,
then masks. A key is masked when its column is a hidden field of the model (whatever it is called), or when its name is
a secret's (`bast._redaction.SENSITIVE_NAME`, at any depth), so a changed secret still shows as changed and its values
never reach the log. Models refuse the secret types as field types, so for a model the rule by type is `hidden=True`."""

import enum
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Model, field
from bast._redaction import REDACTED
from bast.auth.actions import Password
from bast.change_log import diff
from bast.errors import ConfigurationError
from bast.models import registry

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")


class Colour(enum.Enum):
    RED = "red"


@pytest.fixture
def model() -> Iterator[type[Model]]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class MaskedThing(Model):
            name: str = field(max_length=50)
            password_hash: str = field(hidden=True)
            pin_code: str = field(hidden=True)
            code: str = field(max_length=20)
            sku_code: str = field(max_length=20)
            settings: dict[str, Any]

            class Meta:
                global_model = True

        yield MaskedThing


def test_only_changed_keys(model: type[Model]) -> None:
    assert diff(model, {"name": "a", "code": "X"}, {"name": "b", "code": "X"}) == {
        "before": {"name": "a"},
        "after": {"name": "b"},
    }


def test_no_change_is_empty(model: type[Model]) -> None:
    assert diff(model, {"name": "a"}, {"name": "a"}) == {"before": {}, "after": {}}


def test_changed_secret_masked_both_sides(model: type[Model]) -> None:
    assert diff(model, {"password_hash": "old-hash"}, {"password_hash": "new-hash"}) == {
        "before": {"password_hash": REDACTED},
        "after": {"password_hash": REDACTED},
    }


def test_unchanged_secret_absent(model: type[Model]) -> None:
    assert diff(model, {"name": "a", "password_hash": "h"}, {"name": "b", "password_hash": "h"}) == {
        "before": {"name": "a"},
        "after": {"name": "b"},
    }


def test_hidden_field_any_name_masked(model: type[Model]) -> None:
    assert diff(model, None, {"pin_code": "1234", "name": "a"}) == {"after": {"pin_code": REDACTED, "name": "a"}}


def test_one_side_kept_whole_and_masked(model: type[Model]) -> None:
    assert diff(model, {"name": "a", "password_hash": "h", "code": "X"}, None) == {
        "before": {"name": "a", "password_hash": REDACTED, "code": "X"}
    }


def test_nested_secret_change_masked_both_sides(model: type[Model]) -> None:
    before = {"settings": {"api": {"token": "a"}, "theme": "dark"}}
    after = {"settings": {"api": {"token": "b"}, "theme": "dark"}}
    assert diff(model, before, after) == {
        "before": {"settings": {"api": {"token": REDACTED}, "theme": "dark"}},
        "after": {"settings": {"api": {"token": REDACTED}, "theme": "dark"}},
    }


def test_secret_name_masked_without_model() -> None:
    assert diff(None, {"mfa_code": "1"}, {"mfa_code": "2"}) == {
        "before": {"mfa_code": REDACTED},
        "after": {"mfa_code": REDACTED},
    }


def test_business_code_not_masked(model: type[Model]) -> None:
    assert diff(model, None, {"code": "WH-1", "sku_code": "SKU-9"}) == {"after": {"code": "WH-1", "sku_code": "SKU-9"}}


def test_values_json_safe() -> None:
    when = datetime(2026, 12, 18, 9, 30, tzinfo=UTC)
    ident = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert diff(None, None, {"amount": Decimal("1.50"), "at": when, "uid": ident, "colour": Colour.RED}) == {
        "after": {"amount": "1.50", "at": when.isoformat(), "uid": str(ident), "colour": "red"}
    }


def test_decimal_equal_values_are_not_a_change() -> None:
    assert diff(None, {"amount": Decimal("1.50")}, {"amount": Decimal("1.50")}) == {"before": {}, "after": {}}


@pytest.mark.parametrize("annotation", [SecretStr, Password])
def test_models_refuse_secret_field_types(annotation: Any) -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ConfigurationError, match="unsupported field type"):
            type("SecretThing", (Model,), {"__annotations__": {"secret": annotation}, "__module__": __name__})
