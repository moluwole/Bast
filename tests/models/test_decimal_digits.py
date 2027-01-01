"""A `Decimal` field's digits and places (17tnw2bu3a7): `field(max_digits=..., decimal_places=...)` reaches the column,
defaults to `NUMERIC(18, 2)` so an undeclared field is unchanged, and a declaration no supported database can hold
is refused when the model is defined."""

from decimal import Decimal
from typing import Annotated, Any

import pytest
from sqlalchemy import Numeric
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite

from bast import Model, field
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.fields import decimal_digits, fits_digits
from bast.types import AsString
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

ALL = frozenset(ALL_FEATURES)
DIALECTS = (postgresql.dialect(), mysql.dialect(), mssql.dialect(), sqlite.dialect())


def _digits(table: str, column: str) -> tuple[int | None, int | None]:
    sa_type = registry.metadata.tables[table].c[column].type
    assert isinstance(sa_type, Numeric)
    return sa_type.precision, sa_type.scale


def test_declared_digits_reach_the_column_and_the_spec() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsStock(Model):
            qty: Decimal = field(max_digits=18, decimal_places=4)
            rate: Decimal = field(max_digits=6, decimal_places=3)

        registry.configure(features=ALL)
        assert _digits("digits_stocks", "qty") == (18, 4)
        assert _digits("digits_stocks", "rate") == (6, 3)
        fields = DigitsStock.__bast__.fields
        assert decimal_digits(fields["qty"]) == (18, 4)
        assert decimal_digits(fields["rate"]) == (6, 3)


def test_an_undeclared_decimal_keeps_numeric_18_2() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsPlain(Model):
            total: Decimal

        registry.configure(features=ALL)
        sa_type = registry.metadata.tables["digits_plains"].c["total"].type
        for dialect in DIALECTS:
            assert str(sa_type.compile(dialect=dialect)) == str(Numeric(18, 2).compile(dialect=dialect))
        assert decimal_digits(DigitsPlain.__bast__.fields["total"]) == (18, 2)


def test_one_option_takes_the_other_s_default() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsHalf(Model):
            places: Decimal = field(decimal_places=4)
            digits: Decimal = field(max_digits=10)

        registry.configure(features=ALL)
        assert _digits("digits_halfs", "places") == (18, 4)
        assert _digits("digits_halfs", "digits") == (10, 2)


def test_digits_on_as_string_and_on_an_optional_field() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsShown(Model):
            shown: Annotated[Decimal, AsString] = field(max_digits=5, decimal_places=3, default=Decimal("0"))
            maybe: Decimal | None = field(max_digits=38, decimal_places=10, default=None)

        registry.configure(features=ALL)
        assert _digits("digits_showns", "shown") == (5, 3)
        assert _digits("digits_showns", "maybe") == (38, 10)


def test_a_field_inherited_from_an_abstract_model_keeps_its_digits() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsBase(Model, abstract=True):
            qty: Decimal = field(max_digits=12, decimal_places=4)

        class DigitsChild(DigitsBase):
            name: str

        registry.configure(features=ALL)
        assert _digits("digits_childs", "qty") == (12, 4)


@pytest.mark.parametrize(
    ("annotation", "options", "message"),
    [
        (int, {"max_digits": 10}, "only for a Decimal field"),
        (str, {"decimal_places": 2}, "only for a Decimal field"),
        (Decimal, {"max_digits": 0}, "max_digits is a whole number from 1 to 38"),
        (Decimal, {"max_digits": 39}, "max_digits is a whole number from 1 to 38"),
        (Decimal, {"max_digits": True}, "max_digits is a whole number from 1 to 38"),
        (Decimal, {"max_digits": "4"}, "max_digits is a whole number from 1 to 38"),
        (Decimal, {"decimal_places": -1}, "decimal_places is a whole number from 0 to 30"),
        (Decimal, {"max_digits": 38, "decimal_places": 31}, "decimal_places is a whole number from 0 to 30"),
        (Decimal, {"max_digits": 4, "decimal_places": 5}, "at most max_digits"),
        (Decimal, {"decimal_places": False}, "decimal_places is a whole number from 0 to 30"),
        (Decimal, {"max_digits": 18, "decimal_places": 4, "default": Decimal("1.23456")}, "does not fit"),
        (Decimal, {"max_digits": 6, "decimal_places": 3, "default": Decimal("1000")}, "does not fit"),
        (Decimal, {"max_digits": 6, "decimal_places": 3, "default": 1000}, "does not fit"),
    ],
)
def test_a_declaration_no_database_can_hold_is_refused(annotation: Any, options: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:

        class DigitsRefused(Model):
            value: annotation = field(**options)  # pyright: ignore[reportInvalidTypeForm]

    assert "DigitsRefused.value" in str(excinfo.value)
    assert message in str(excinfo.value)
    assert "DigitsRefused" not in registry.models


def test_digits_on_a_belongs_to_are_refused() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsOwner(Model):
            name: str

        with pytest.raises(ConfigurationError, match="DigitsItem.owner.*only for a Decimal field"):

            class DigitsItem(Model):
                owner: DigitsOwner = field(max_digits=10)


def test_a_default_that_fits_is_accepted() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsDefault(Model):
            rate: Decimal = field(max_digits=6, decimal_places=3, default=Decimal("-999.990"))
            whole: Decimal = field(max_digits=6, decimal_places=3, default=999)

        registry.configure(features=ALL)
        assert _digits("digits_defaults", "rate") == (6, 3)


@pytest.mark.parametrize(
    ("value", "digits", "places", "fits"),
    [
        (Decimal("9999999999999999999999999999.9999999999"), 38, 10, True),  # 38 digits: past the 28-digit context
        (Decimal("-9999999999999999999999999999.9999999999"), 38, 10, True),
        (Decimal("99999999999999999999999999999999999999"), 38, 0, True),
        (Decimal("0.123456789012345678901234567890"), 38, 30, True),
        (Decimal("1.00000000000000000000000000001"), 10, 4, False),  # 29 places: not rounded away
        (Decimal("123456789012345678901234567890.123"), 38, 2, False),
        (Decimal("1.1234567890123456789012345678901"), 38, 30, False),
        (Decimal("1E+1000000"), 18, 2, False),  # no Overflow
        (Decimal("1E-1000000"), 18, 2, False),
        (Decimal("1.23450"), 18, 4, True),  # trailing zeros do not count
        (Decimal("1E+2"), 6, 3, True),
        (Decimal("1E+3"), 6, 3, False),
        (Decimal("0"), 3, 3, True),
        (Decimal("-0.000"), 3, 3, True),
        (Decimal("0.999"), 3, 3, True),
        (Decimal("1"), 3, 3, False),
        (Decimal("NaN"), 18, 2, False),
        (Decimal("Infinity"), 18, 2, False),
        (100, 4, 2, False),
        (99, 4, 2, True),
    ],
)
def test_fits_digits_counts_without_rounding(value: Decimal | int, digits: int, places: int, fits: bool) -> None:
    assert fits_digits(value, digits, places) is fits


def test_a_38_digit_default_that_fits_is_accepted() -> None:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class DigitsWideDefault(Model):
            wide: Decimal = field(max_digits=38, decimal_places=10, default=Decimal("9999999999999999999999999999.9999999999"))
            frac: Decimal = field(max_digits=38, decimal_places=30, default=Decimal("0.123456789012345678901234567890"))

        registry.configure(features=ALL)
        assert _digits("digits_wide_defaults", "wide") == (38, 10)


def test_digits_on_a_generated_id_column_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="DigitsTenant.organization_id: a generated id column takes no .*max_digits"):

        class DigitsTenant(Model):
            name: str
            organization_id: int = field(max_digits=10)
