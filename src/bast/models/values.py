"""What each field of a model holds, as one rule per field: the check `save()` makes as a flush begins
(`bast.models.persistence`), the one `Query.update()` makes of its values (`bast.models.bulk`), the one the change log
makes of its own rows, and the one a declared default passes.

The rules are the model's, so a wrong value is refused the same way on every database, before it is sent, and nothing is
converted: `"5"` is not an int, 1 is not a bool, a float is not a Decimal, and a Decimal with more places than its field
is refused, never rounded. What loses nothing is accepted: an int for a float or a Decimal, a `str` or `int` enum member
(it is a str or an int), and a datetime with no time zone, which is UTC.

A refusal names the field and its rule, never the value. A hidden field's rule is not told: its entry is `invalid_value`.

One limit is SQL Server's: it counts a character outside the Basic Multilingual Plane (an emoji) as two, so a text these
rules accept by its characters can still be too long there. The database then refuses it (`bast.database.refusal`).
"""

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, NamedTuple
from uuid import UUID

from sqlalchemy.orm import InstanceState
from sqlalchemy.sql import ClauseElement

from bast.errors import FieldError, InvalidInput
from bast.models.fields import FieldSpec, decimal_digits, fits_digits, is_json_dict, literal_values

if TYPE_CHECKING:
    from bast.models.base import Model

type Check = Callable[[Any], InvalidInput | None]
"""The refusal of a value, naming its field, or None when the field holds it as it is."""

_INT64: Final = 2**63


class Rule(NamedTuple):
    """What one column holds, and when None may stand in it."""

    check: Check
    nullable: bool
    has_default: bool
    """None on a new record takes the field's default, as the insert gives it."""
    relation: str | None
    """The belongs-to whose held record gives this column its id at the flush."""


@dataclass(frozen=True)
class ModelRules:
    columns: dict[str, Rule]
    parents: dict[str, str]
    """Each required belongs-to, by name, with its column: taking the record away leaves the column with no value."""


def value_rules(model: type["Model"]) -> dict[str, Rule]:
    """The rule of every column of `model` as its app's features and extensions left it, by name."""
    return _rules(model).columns


def field_check(spec: FieldSpec) -> Check:
    """The rule of one field, telling a hidden one's as any other's (for the app's developer, not a client)."""
    check = _type_check(spec)
    if spec.nullable:
        return lambda value: None if value is None else check(value)
    return lambda value: _missing(spec.name) if value is None else check(value)


def check_values(obj: "Model", state: InstanceState[Any]) -> None:
    """InvalidInput naming every field of `obj` whose value its model does not hold. A new record is checked whole, a
    loaded one only where it changed, so a row already holding a wrong value still saves its other fields. A SQL
    expression is left to the database."""
    rules = type(obj).__bast__.value_rules or _rules(type(obj))
    values = state.dict
    found: list[InvalidInput] = []
    if state.key is None:
        for name, (check, nullable, has_default, relation) in rules.columns.items():
            value = values.get(name)
            if value is None and has_default and not nullable:
                values.pop(name, None)  # not given: a JSON column would store None as `null`, not take its default
                continue
            if value is None and (nullable or has_default or (relation is not None and values.get(relation) is not None)):
                continue
            refused = check(value)
            if refused is not None and not _is_expression(value):
                found.append(refused)
    else:
        for name in tuple(state.committed_state):
            if name not in values:
                continue
            value = values[name]
            rule = rules.columns.get(name)
            if rule is None:
                column = rules.parents.get(name)
                if column is not None and value is None and state.attrs[name].history.has_changes():
                    found.append(_missing(column))
                continue
            if value is None and (rule.nullable or _gets_its_id(rule, state)):
                continue
            refused = rule.check(value)
            if refused is not None and not _is_expression(value) and state.attrs[name].history.has_changes():
                found.append(refused)
    if found:
        raise _all_of(type(obj).__name__, found)


def _gets_its_id(rule: Rule, state: InstanceState[Any]) -> bool:
    """Whether the flush fills this column of a loaded record from a parent assigned to it, not one it held already."""
    name = rule.relation
    return name is not None and state.dict.get(name) is not None and state.attrs[name].history.has_changes()


def check_row(model: type["Model"], row: Mapping[str, Any]) -> None:
    """`check_values` for a row Bast inserts itself (column name to value), with no record of `model`."""
    columns = value_rules(model)
    found: list[InvalidInput] = []
    for name, value in row.items():
        rule = columns[name]
        refused = None if value is None and rule.nullable else rule.check(value)
        if refused is not None:
            found.append(refused)
    if found:
        raise _all_of(model.__name__, found)


def _all_of(model: str, found: list[InvalidInput]) -> InvalidInput:
    """One error with the entries of every refusal in `found`."""
    details = {name: entries for refused in found for name, entries in (refused.details or {}).items()}
    error = InvalidInput(f"This {model} has {'an invalid value' if len(details) == 1 else 'invalid values'}: {', '.join(details)}")
    error.details = details
    return error


def _is_expression(value: Any) -> bool:
    return isinstance(value, ClauseElement) or hasattr(value, "__clause_element__")


def _rules(model: type["Model"]) -> ModelRules:
    info = model.__bast__
    if info.value_rules is None:
        columns = {
            "id": _rule(FieldSpec("id", int, nullable=True)),  # None: the database gives it
            "created_at": _rule(FieldSpec("created_at", datetime, nullable=False), has_default=True),
            "updated_at": _rule(FieldSpec("updated_at", datetime, nullable=False), has_default=True),
        }
        if info.tenant:
            columns["organization_id"] = _rule(FieldSpec("organization_id", int, nullable=False))
        columns.update({name: _rule(spec) for name, spec in info.fields.items()})
        parents = {
            name: relation.column
            for name, relation in info.relations.items()
            if relation.kind == "belongs_to" and relation.column is not None and not relation.nullable
        }
        info.value_rules = ModelRules(columns, parents)
    return info.value_rules


def _rule(spec: FieldSpec, *, has_default: bool = False) -> Rule:
    told = _type_check(spec)

    def check(value: Any) -> InvalidInput | None:
        return _missing(spec.name) if value is None else told(value)

    def untold(value: Any) -> InvalidInput | None:
        if value is not None and told(value) is None:
            return None
        return InvalidInput(details={spec.name: FieldError(code="invalid_value", message="Invalid value")})

    return Rule(untold if spec.hidden else check, spec.nullable, has_default or spec.has_default, spec.relation)


def _missing(name: str) -> InvalidInput:
    return InvalidInput(details={name: FieldError(code="missing", message="A value is required")})


def _type_check(spec: FieldSpec) -> Check:
    """The rule for a value, not None, of `spec`'s type."""
    python_type = spec.python_type
    if python_type is str:
        return _text(spec.name, spec.max_length)
    if python_type is int:
        return _whole_number(spec.name)
    if python_type is float:
        return _number(spec.name)
    if python_type is Decimal:
        return _decimal(spec.name, *decimal_digits(spec))
    if python_type is datetime:
        return _datetime(spec.name)
    if python_type is date:
        return _date(spec.name)
    if is_json_dict(python_type):
        return _json(spec.name)
    choices = literal_values(python_type)
    if choices is not None:
        return _choice(spec.name, choices)
    return _boolean(spec.name) if python_type is bool else _uuid(spec.name)


def _text(name: str, max_length: int | None) -> Check:
    longest = sys.maxsize if max_length is None else max_length

    def check(value: Any) -> InvalidInput | None:
        if not isinstance(value, str):
            return InvalidInput(details={name: FieldError(code="string_type", message="Input should be a valid string")})
        if len(value) > longest:
            plural = "" if longest == 1 else "s"
            return InvalidInput(details={name: FieldError(code="string_too_long", message=f"String should have at most {longest} character{plural}")})
        if "\0" in value:
            return InvalidInput(details={name: FieldError(code="nul_character", message="String should hold no NUL character")})
        if not value.isascii() and not _is_unicode(value):
            return InvalidInput(details={name: FieldError(code="string_unicode", message="String should be valid Unicode")})
        return None

    return check


def _is_unicode(value: str) -> bool:
    """Whether `value` can be written as UTF-8: it holds no lone surrogate."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _choice(name: str, choices: tuple[str, ...]) -> Check:
    named = [repr(choice) for choice in choices]
    expected = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} or {named[-1]}"

    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, str) and value in choices:
            return None
        return InvalidInput(details={name: FieldError(code="literal_error", message=f"Input should be {expected}")})

    return check


def _bigint_range(name: str) -> InvalidInput:
    return InvalidInput(details={name: FieldError(code="bigint_range", message="Must fit in 64 bits, as a signed integer")})


def _whole_number(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if not isinstance(value, int) or isinstance(value, bool):
            return InvalidInput(details={name: FieldError(code="int_type", message="Input should be a valid integer")})
        return None if -_INT64 <= value < _INT64 else _bigint_range(name)

    return check


def _not_finite(name: str) -> InvalidInput:
    return InvalidInput(details={name: FieldError(code="finite_number", message="Input should be a finite number")})


def _number(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, float):
            return None if value - value == 0 else _not_finite(name)  # NaN and the infinities give NaN
        if not isinstance(value, int) or isinstance(value, bool):
            return InvalidInput(details={name: FieldError(code="float_type", message="Input should be a valid number")})
        return None if -_INT64 <= value < _INT64 else _bigint_range(name)  # as an int field, not a number no float can be

    return check


def _decimal(name: str, digits: int, places: int) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if not isinstance(value, Decimal | int) or isinstance(value, bool):
            return InvalidInput(details={name: FieldError(code="decimal_type", message="Input should be a Decimal or a whole number")})
        if fits_digits(value, digits, places):
            return None
        if isinstance(value, Decimal) and not value.is_finite():
            return _not_finite(name)
        if not fits_digits(value, sys.maxsize, places):
            plural = "" if places == 1 else "s"
            return InvalidInput(details={name: FieldError(code="decimal_max_places", message=f"Decimal input should have no more than {places} decimal place{plural}")})
        whole = digits - places
        plural = "" if whole == 1 else "s"
        return InvalidInput(details={name: FieldError(code="decimal_whole_digits", message=f"Decimal input should have no more than {whole} digit{plural} before the decimal point")})

    return check


def _boolean(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, bool):
            return None
        return InvalidInput(details={name: FieldError(code="bool_type", message="Input should be a valid boolean")})

    return check


def _datetime(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, datetime):
            return None
        return InvalidInput(details={name: FieldError(code="datetime_type", message="Input should be a valid datetime")})

    return check


def _date(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, date) and not isinstance(value, datetime):
            return None
        return InvalidInput(details={name: FieldError(code="date_type", message="Input should be a valid date")})

    return check


def _uuid(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, UUID):
            return None
        return InvalidInput(details={name: FieldError(code="uuid_type", message="Input should be a UUID")})

    return check


def _json(name: str) -> Check:
    def check(value: Any) -> InvalidInput | None:
        if isinstance(value, dict):
            return None
        return InvalidInput(details={name: FieldError(code="dict_type", message="Input should be a valid dictionary")})

    return check
