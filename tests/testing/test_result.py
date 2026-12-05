"""`Result`: what a call through any door gives back, and `status_for`, the code-to-status map."""

import pytest

from bast.testing.result import Result, status_for


def result(**changes: object) -> Result:
    base: dict[str, object] = {"via": "rest", "data": None, "error": None, "message": None, "details": None, "status": 200, "raw": None}
    return Result(**{**base, **changes})  # pyright: ignore[reportArgumentType]


def test_result_ok_returns_data() -> None:
    assert result(data={"id": 1}).ok() == {"id": 1}


def test_result_ok_fails_with_code_and_message() -> None:
    failed = result(error="not_found", message="No such thing", status=404)
    with pytest.raises(AssertionError, match="not_found") as raised:
        failed.ok()
    assert "No such thing" in str(raised.value)


def test_failed_with_checks_the_door_status() -> None:
    assert result(via="rest", error="not_found", status=404).failed_with("not_found") is True
    assert result(via="rest", error="not_found", status=200).failed_with("not_found") is False
    assert result(via="graphql", error="not_found", status=200).failed_with("not_found") is True
    assert result(via="rest", error="forbidden", status=403).failed_with("not_found") is False


def test_assert_error_checks_code_and_details() -> None:
    failed = result(error="validation_error", status=422, details=[{"field": "name"}])
    failed.assert_error("validation_error")
    failed.assert_error("validation_error", details=[{"field": "name"}])
    with pytest.raises(AssertionError):
        failed.assert_error("validation_error", details=[])
    with pytest.raises(AssertionError, match="forbidden"):
        failed.assert_error("forbidden")


def test_status_for_known_codes() -> None:
    assert status_for("validation_error") == 422
    assert status_for("forbidden") == 403
    assert status_for("unauthenticated") == 401
    assert status_for("not_found") == 404
    assert status_for("busy") == 503


def test_status_for_unknown_code_is_500() -> None:
    assert status_for("no_such_code") == 500
