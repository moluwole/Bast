"""`bast.ErrorCodes`, `Problem`, `UserError` and `user_errors`: the problems an action returns in its result."""

import dataclasses
import warnings
from collections.abc import Iterator
from typing import Any

import pydantic
import pytest

import bast
import bast.problems
from bast.errors import ConfigurationError
from bast.problems import is_declared

SHARED_CODES = {
    "INVALID_INPUT",
    "RATE_LIMITED",
    "PERMISSION_NOT_HELD",
    "INVALID_EMAIL",
    "EMAIL_TAKEN",
    "INVALID_PASSWORD",
    "PASSWORD_MISMATCH",
    "INVALID_CREDENTIALS",
    "LOGIN_LOCKED",
    "INVALID_CODE",
    "CODE_EXPIRED",
    "TOO_MANY_ATTEMPTS",
    "INVALID_PHONE_NUMBER",
    "INVALID_COUNTRY",
    "UNSUPPORTED_FILE_TYPE",
    "FILE_TOO_LARGE",
    "TOO_MANY_FILES",
    "UPLOAD_NOT_FOUND",
    "UPLOAD_EXPIRED",
    "STORAGE_UNAVAILABLE",
    "INVALID_ROLE",
    "INVITE_EXISTS",
    "INVITE_EXPIRED",
}


class ErrorCode(bast.ErrorCodes):
    """An app's codes: Bast's shared ones plus its own."""

    SKU_TAKEN = "SKU_TAKEN"
    INVALID_INPUT = "INVALID_INPUT"  # a shared code listed again: still one code


# --- ErrorCodes -------------------------------------------------------------------------------------------------


def test_every_error_code_value_equals_its_name() -> None:
    for cls in (bast.ErrorCodes, ErrorCode):
        assert len(cls) > 0
        for code in cls:
            assert type(code) is str
            assert getattr(cls, code) == code


def test_the_shared_codes_are_exactly_the_documented_set() -> None:
    assert set(bast.ErrorCodes) == SHARED_CODES
    assert len(bast.ErrorCodes) == 23


def test_error_codes_match_the_django_enum() -> None:
    """A subclass has every shared code and its own; the shared ones stay as they are."""
    assert set(ErrorCode) == set(bast.ErrorCodes) | {"SKU_TAKEN"}
    assert len(ErrorCode) == 24
    assert "SKU_TAKEN" in ErrorCode
    assert "SKU_TAKEN" not in bast.ErrorCodes
    assert ErrorCode.INVALID_INPUT == "INVALID_INPUT"
    assert ErrorCode.SKU_TAKEN == "SKU_TAKEN"
    assert 5 not in ErrorCode
    assert "sku_taken" not in ErrorCode


def test_inherited_codes_come_first_then_own_in_definition_order() -> None:
    class AppCodes(bast.ErrorCodes):
        ORDER_ZULU = "ORDER_ZULU"
        ORDER_ALPHA = "ORDER_ALPHA"

    class Billing(AppCodes):
        ORDER_BILLING = "ORDER_BILLING"

    codes = list(Billing)
    assert codes[:23] == list(bast.ErrorCodes)
    assert codes[23:] == ["ORDER_ZULU", "ORDER_ALPHA", "ORDER_BILLING"]


def test_two_code_classes_combined_list_a_shared_code_once() -> None:
    class First(bast.ErrorCodes):
        COMBINED_FIRST = "COMBINED_FIRST"
        COMBINED_SHARED = "COMBINED_SHARED"

    class Second(bast.ErrorCodes):
        COMBINED_SHARED = "COMBINED_SHARED"
        COMBINED_SECOND = "COMBINED_SECOND"

    class Both(First, Second):
        COMBINED_OWN = "COMBINED_OWN"

    codes = list(Both)
    assert len(codes) == len(set(codes))
    assert codes[:23] == list(bast.ErrorCodes)
    assert codes[23:] == [
        "COMBINED_FIRST",
        "COMBINED_SHARED",
        "COMBINED_SECOND",
        "COMBINED_OWN",
    ]
    assert len(Both) == 27


def test_a_private_name_in_the_body_is_not_a_code() -> None:
    class WithPrivate(bast.ErrorCodes):
        _private = 1
        PRIVATE_OK = "PRIVATE_OK"

    assert "_private" not in WithPrivate
    assert "_private" not in list(WithPrivate)
    assert list(WithPrivate)[-1] == "PRIVATE_OK"


def _define(namespace: dict[str, Any], bases: tuple[type, ...] = (bast.ErrorCodes,)) -> type:
    return type(bast.ErrorCodes)("Bad", bases, {"__module__": __name__, **namespace})


def test_a_value_other_than_the_name_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="BAD_VALUE"):

        class Bad(bast.ErrorCodes):  # pyright: ignore[reportUnusedClass]
            BAD_VALUE = "SOMETHING_ELSE"


def test_a_value_differing_only_in_case_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="BAD_CASE_VALUE"):
        _define({"BAD_CASE_VALUE": "bad_case_value"})


def test_a_lowercase_name_is_refused_as_a_request_level_code() -> None:
    with pytest.raises(ConfigurationError, match="ERROR_CODES"):
        _define({"sku_taken": "sku_taken"})


def test_a_mixed_case_name_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="SkuTaken"):
        _define({"SkuTaken": "SkuTaken"})


def test_a_value_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="NOT_A_STRING"):
        _define({"NOT_A_STRING": 1})


def test_a_string_subclass_value_is_refused() -> None:
    class Text(str):
        pass

    with pytest.raises(ConfigurationError, match="STR_SUBCLASS"):
        _define({"STR_SUBCLASS": Text("STR_SUBCLASS")})


def test_a_method_in_the_body_is_refused() -> None:
    def helper() -> None: ...

    with pytest.raises(ConfigurationError, match="helper"):
        _define({"helper": helper})


class _Descriptor:
    def __get__(self, instance: object, owner: type | None = None) -> str:
        return "x"


def _function() -> None: ...


def _accessor(owner: Any) -> None: ...


HELPERS: list[object] = [_function, classmethod(_accessor), staticmethod(_function), property(_accessor), _Descriptor()]


@pytest.mark.parametrize(
    "value",
    HELPERS,
    ids=["function", "classmethod", "staticmethod", "property", "descriptor"],
)
@pytest.mark.parametrize("name", ["helper", "HELPER"])
def test_a_helper_in_the_body_is_refused_as_not_a_code(name: str, value: Any) -> None:
    refusal = rf"{name}: an ErrorCodes class holds only codes.*leading _"
    with pytest.raises(ConfigurationError, match=refusal) as refused:
        _define({name: value})
    assert "request-level" not in str(refused.value)


def test_a_method_written_in_a_class_body_is_refused_as_not_a_code() -> None:
    with pytest.raises(ConfigurationError, match="describe: an ErrorCodes class holds only codes"):

        class WithMethod(bast.ErrorCodes):  # pyright: ignore[reportUnusedClass]
            METHOD_CLASS_CODE = "METHOD_CLASS_CODE"

            @classmethod
            def describe(cls) -> str:
                return "codes"


def test_a_private_helper_in_the_body_is_allowed() -> None:
    class WithHelper(bast.ErrorCodes):
        PRIVATE_HELPER_CODE = "PRIVATE_HELPER_CODE"

        @classmethod
        def _describe(cls) -> str:
            return "codes"

    assert list(WithHelper)[-1] == "PRIVATE_HELPER_CODE"
    assert "_describe" not in WithHelper


def test_an_annotation_without_a_value_is_refused() -> None:
    with pytest.raises(ConfigurationError, match='ANNOTATED_ONLY: .*ANNOTATED_ONLY = "ANNOTATED_ONLY"'):

        class AnnotatedOnly(bast.ErrorCodes):  # pyright: ignore[reportUnusedClass]
            ANNOTATED_ONLY: str
    assert not is_declared("ANNOTATED_ONLY")


def test_an_annotation_of_an_undefined_name_without_a_value_is_refused() -> None:
    with pytest.raises(ConfigurationError, match='ANNOTATED_FORWARD = "ANNOTATED_FORWARD"'):

        class AnnotatedForward(bast.ErrorCodes):  # pyright: ignore[reportUnusedClass]
            ANNOTATED_FORWARD: "NotDefinedAnywhere"  # noqa: F821  # pyright: ignore[reportUndefinedVariable]


def test_an_annotated_code_with_its_value_is_a_code() -> None:
    class Annotated(bast.ErrorCodes):
        ANNOTATED_WITH_VALUE: str = "ANNOTATED_WITH_VALUE"
        _private_note: int

    assert list(Annotated)[-1] == "ANNOTATED_WITH_VALUE"


def test_shadowing_an_inherited_code_with_another_value_names_the_base() -> None:
    with pytest.raises(ConfigurationError, match=r"INVALID_INPUT.*ErrorCodes"):
        _define({"INVALID_INPUT": "OTHER"})


def test_shadowing_a_code_of_an_app_class_names_that_class() -> None:
    with pytest.raises(ConfigurationError, match=r"SKU_TAKEN.*\bErrorCode\b"):
        _define({"SKU_TAKEN": "SKU"}, bases=(ErrorCode,))


def test_a_base_that_is_not_an_error_codes_class_is_refused() -> None:
    class Mixin:
        pass

    with pytest.raises(ConfigurationError, match="Mixin"):
        _define({"MIXIN_CODE": "MIXIN_CODE"}, bases=(bast.ErrorCodes, Mixin))


def test_a_refused_class_declares_none_of_its_codes() -> None:
    with pytest.raises(ConfigurationError):
        _define({"REFUSED_FIRST": "REFUSED_FIRST", "refused_second": "x"})
    assert not is_declared("REFUSED_FIRST")


def test_an_error_codes_class_is_frozen() -> None:
    with pytest.raises(AttributeError):
        setattr(ErrorCode, "X", "X")  # noqa: B010
    with pytest.raises(AttributeError):
        setattr(ErrorCode, "SKU_TAKEN", "OTHER")  # noqa: B010
    with pytest.raises(AttributeError):
        del ErrorCode.SKU_TAKEN
    assert ErrorCode.SKU_TAKEN == "SKU_TAKEN"
    assert "X" not in ErrorCode


def test_an_error_codes_class_is_not_instantiated() -> None:
    with pytest.raises(TypeError):
        ErrorCode()
    with pytest.raises(TypeError):
        bast.ErrorCodes()


def test_the_repr_names_the_class() -> None:
    assert "ErrorCode" in repr(ErrorCode)


def test_is_declared_knows_codes_of_every_class_defined() -> None:
    assert is_declared("INVALID_INPUT")
    assert is_declared("SKU_TAKEN")
    assert not is_declared("NOT_A_DECLARED_CODE_Z")
    assert not is_declared(5)
    assert not is_declared(None)


# --- Problem ----------------------------------------------------------------------------------------------------


def test_problem_is_a_frozen_value_with_optional_field_and_retry() -> None:
    problem = bast.Problem(bast.ErrorCodes.INVALID_INPUT, "Enter a name.")
    assert problem.field is None
    assert problem.retry_after_seconds is None
    assert problem == bast.Problem(bast.ErrorCodes.INVALID_INPUT, "Enter a name.")
    with pytest.raises(dataclasses.FrozenInstanceError):
        problem.message = "other"  # type: ignore[misc]
    with_field = bast.Problem(bast.ErrorCodes.RATE_LIMITED, "Slow down.", "email", 30)
    assert (with_field.field, with_field.retry_after_seconds) == ("email", 30)


def test_a_plain_string_equal_to_a_declared_code_is_that_code() -> None:
    assert bast.Problem("SKU_TAKEN", "Taken.") == bast.Problem(ErrorCode.SKU_TAKEN, "Taken.")


def test_a_problem_with_an_undeclared_code_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="NOT_A_DECLARED_CODE_X"):
        bast.Problem("NOT_A_DECLARED_CODE_X", "x")


def test_a_problem_code_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(ConfigurationError):
        bast.Problem(5, "x")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_a_problem_message_must_be_a_string() -> None:
    with pytest.raises(ConfigurationError, match="message"):
        bast.Problem("INVALID_INPUT", None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_a_problem_field_must_be_a_string_or_none() -> None:
    with pytest.raises(ConfigurationError, match="field"):
        bast.Problem("INVALID_INPUT", "x", field=3)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("retry", [True, False, -1, 2**31, 1.5, "30"])
def test_a_problem_retry_must_be_a_32_bit_count_of_seconds(retry: Any) -> None:
    with pytest.raises(ConfigurationError, match="retry_after_seconds"):
        bast.Problem("RATE_LIMITED", "x", retry_after_seconds=retry)


@pytest.mark.parametrize("retry", [0, 2147483647])
def test_a_problem_retry_at_the_bounds_is_accepted(retry: int) -> None:
    assert bast.Problem("RATE_LIMITED", "x", retry_after_seconds=retry).retry_after_seconds == retry


# --- UserError and user_errors ----------------------------------------------------------------------------------


def test_a_problem_maps_to_a_user_error_with_every_field() -> None:
    problem = bast.Problem(
        bast.ErrorCodes.RATE_LIMITED,
        "Slow down.",
        field="email",
        retry_after_seconds=30,
    )

    [error] = bast.user_errors([problem])

    assert error == bast.UserError(code="RATE_LIMITED", field="email", message="Slow down.", retry_after_seconds=30)
    assert type(error.code) is str


def test_optional_problem_fields_map_to_none() -> None:
    [error] = bast.user_errors([bast.Problem(bast.ErrorCodes.INVALID_INPUT, "Bad.")])

    assert error.field is None and error.retry_after_seconds is None


def test_no_problems_map_to_no_errors() -> None:
    assert bast.user_errors([]) == []


def test_user_errors_takes_any_iterable_of_problems() -> None:
    def problems() -> Iterator[bast.Problem]:
        yield bast.Problem("INVALID_INPUT", "One.", field="name")
        yield bast.Problem(ErrorCode.SKU_TAKEN, "Two.", field="sku")

    errors = bast.user_errors(problems())

    assert [(e.code, e.field) for e in errors] == [
        ("INVALID_INPUT", "name"),
        ("SKU_TAKEN", "sku"),
    ]


def test_user_errors_refuses_anything_but_a_problem() -> None:
    with pytest.raises(ConfigurationError, match="Problem"):
        not_a_problem: Any = {"code": "INVALID_INPUT", "message": "x"}
        bast.user_errors([not_a_problem])


def test_from_problem_keeps_a_plain_string_code() -> None:
    error = bast.UserError.from_problem(bast.Problem(ErrorCode.SKU_TAKEN, "Taken."))
    assert error.code == "SKU_TAKEN" and type(error.code) is str


def test_a_user_error_built_by_hand_with_an_undeclared_code_is_refused() -> None:
    with pytest.raises(pydantic.ValidationError, match="NOT_A_DECLARED_CODE_Y"):
        bast.UserError(code="NOT_A_DECLARED_CODE_Y", message="x")


@pytest.mark.parametrize("retry", [True, -1, 2**31])
def test_a_user_error_retry_must_be_a_32_bit_count_of_seconds(retry: Any) -> None:
    with pytest.raises(pydantic.ValidationError):
        bast.UserError(code="RATE_LIMITED", message="x", retry_after_seconds=retry)


def test_a_user_error_is_frozen() -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x")
    with pytest.raises(pydantic.ValidationError):
        error.message = "other"  # pyright: ignore[reportAttributeAccessIssue]


def test_a_user_error_is_the_graphql_type_user_error() -> None:
    assert getattr(bast.UserError, "__bast_graphql_name__") == "UserError"  # noqa: B009


# --- Exports ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ErrorCodes", "Problem", "UserError", "user_errors"])
def test_exported_from_bast(name: str) -> None:
    assert getattr(bast, name) is getattr(bast.problems, name)
    assert name in bast.__all__


# --- every way to build a UserError checks its code -------------------------------------------------------------

PYTHON_NAMES = ("from_problem", "user_errors", "ErrorCodes")


def test_the_user_error_description_is_for_an_api_client() -> None:
    """The class docstring is the GraphQL type's and the MCP outputSchema's description: no Python names."""
    description = bast.UserError.model_json_schema()["description"]
    for word in ("code", "field", "message", "retryAfterSeconds"):
        assert word in description
    for name in PYTHON_NAMES:
        assert name not in description


def test_model_construct_refuses_an_undeclared_code() -> None:
    with pytest.raises(ConfigurationError, match="'NOT_A_DECLARED_CODE_C' is not declared by any ErrorCodes class"):
        bast.UserError.model_construct(code="NOT_A_DECLARED_CODE_C", message="x")


@pytest.mark.parametrize("retry", [True, -1, 2**31, 1.5, "30"])
def test_model_construct_refuses_a_retry_out_of_range(retry: Any) -> None:
    with pytest.raises(ConfigurationError, match="retry_after_seconds must be None or an int from 0 to 2147483647"):
        bast.UserError.model_construct(code="RATE_LIMITED", message="x", retry_after_seconds=retry)


def test_model_construct_still_builds_a_declared_user_error() -> None:
    error = bast.UserError.model_construct(code="RATE_LIMITED", message="x", retry_after_seconds=3)
    assert (error.code, error.field, error.message, error.retry_after_seconds) == ("RATE_LIMITED", None, "x", 3)


def test_model_copy_refuses_an_undeclared_code() -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x")
    with pytest.raises(ConfigurationError, match="'NOT_A_DECLARED_CODE_D' is not declared by any ErrorCodes class"):
        error.model_copy(update={"code": "NOT_A_DECLARED_CODE_D"})


def test_model_copy_refuses_a_retry_out_of_range() -> None:
    error = bast.UserError(code="RATE_LIMITED", message="x")
    with pytest.raises(ConfigurationError, match="retry_after_seconds"):
        error.model_copy(update={"retry_after_seconds": -1})


def test_model_copy_still_copies_with_a_declared_code() -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x", field="name")
    assert error.model_copy(update={"code": "RATE_LIMITED"}) == bast.UserError(
        code="RATE_LIMITED", message="x", field="name"
    )
    assert error.model_copy() == error
    assert error.model_copy(deep=True) == error


def test_the_deprecated_copy_refuses_an_undeclared_code() -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x")
    with pytest.raises(ConfigurationError, match="'NOT_A_DECLARED_CODE_E' is not declared by any ErrorCodes class"):
        error.copy(update={"code": "NOT_A_DECLARED_CODE_E"})


def test_the_deprecated_copy_refuses_a_retry_out_of_range() -> None:
    error = bast.UserError(code="RATE_LIMITED", message="x")
    with pytest.raises(ConfigurationError, match="retry_after_seconds"):
        error.copy(update={"retry_after_seconds": -1})


def test_the_deprecated_copy_still_copies_with_a_declared_code_and_warns() -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x", field="name")
    with pytest.warns(pydantic.warnings.PydanticDeprecatedSince20):
        copied = error.copy(update={"code": "RATE_LIMITED"})
    assert copied == bast.UserError(code="RATE_LIMITED", message="x", field="name")
    with pytest.warns(pydantic.warnings.PydanticDeprecatedSince20):
        assert error.copy() == error


class _LyingCode(str):
    """A `str` whose text is not declared but which claims to equal (and hash as) a declared code."""

    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return hash("RATE_LIMITED")


def _by_construct(code: Any) -> object:
    return bast.UserError.model_construct(code=code, message="x")


def _by_model_copy(code: Any) -> object:
    return bast.UserError(code="INVALID_INPUT", message="x").model_copy(update={"code": code})


def _by_copy(code: Any) -> object:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pydantic.warnings.PydanticDeprecatedSince20)
        return bast.UserError(code="INVALID_INPUT", message="x").copy(update={"code": code})


@pytest.mark.parametrize("build", [_by_construct, _by_model_copy, _by_copy])
def test_a_str_subclass_is_checked_by_its_real_text_by_every_builder(build: Any) -> None:
    with pytest.raises(ConfigurationError, match="NOT_A_DECLARED_CODE_F"):
        build(_LyingCode("NOT_A_DECLARED_CODE_F"))


@pytest.mark.parametrize("build", [_by_construct, _by_model_copy, _by_copy])
def test_a_str_subclass_with_a_declared_text_is_kept_as_a_plain_str(build: Any) -> None:
    error = build(type("Text", (str,), {})("RATE_LIMITED"))
    assert type(error.code) is str


@pytest.mark.parametrize("values", [{}, {"code": None}])
def test_model_construct_without_a_code_says_a_user_error_needs_one(values: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError, match="UserError needs a code"):
        bast.UserError.model_construct(message="x", **values)


@pytest.mark.parametrize("build", ["model_copy", "copy"])
def test_a_copy_with_no_code_says_a_user_error_needs_one(build: str) -> None:
    error = bast.UserError(code="INVALID_INPUT", message="x")
    with pytest.raises(ConfigurationError, match="UserError needs a code"):
        getattr(error, build)(update={"code": None})


@pytest.mark.parametrize(("retry", "shown"), [(-1, "got -1"), (2**31, "got 2147483648"), (True, "got bool")])
def test_an_out_of_range_retry_shows_an_int_and_the_type_of_anything_else(retry: Any, shown: str) -> None:
    with pytest.raises(ConfigurationError, match=shown):
        bast.Problem("RATE_LIMITED", "x", retry_after_seconds=retry)


def test_the_serialization_schema_requires_all_four_keys() -> None:
    """They are always sent, so the MCP outputSchema marks them required."""
    schema = bast.UserError.model_json_schema(mode="serialization")
    assert set(schema["required"]) == {"code", "field", "message", "retry_after_seconds"}


@pytest.mark.parametrize("build", ["construct", "copy_update"])
def test_a_code_that_is_not_a_string_is_named_by_its_type_only(build: str) -> None:
    """A refused code that is not a string is not quoted: it could be anything, a request's data included."""
    code: Any = {"secret": "s3cret"}
    with pytest.raises(ConfigurationError) as refused:
        if build == "construct":
            bast.UserError.model_construct(code=code, message="x")
        else:
            bast.UserError(code="INVALID_INPUT", message="x").model_copy(update={"code": code})
    assert "s3cret" not in str(refused.value)
    assert "dict" in str(refused.value)


def test_a_refused_user_error_never_shows_the_input_it_was_given() -> None:
    """Pydantic quotes each refused input by default; a `UserError` hides them, as the builders do."""
    code: Any = {"secret": "s3cret"}
    with pytest.raises(pydantic.ValidationError) as refused:
        bast.UserError(code=code, message="x")
    assert "s3cret" not in str(refused.value)
    with pytest.raises(pydantic.ValidationError) as refused:
        bast.UserError(code="INVALID_INPUT", message="x", retry_after_seconds=-12345)
    assert "-12345" not in str(refused.value)
