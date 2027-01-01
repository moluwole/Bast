"""`DeliveryRefused`'s reason is the code of its `details` entry (17tnw2bvm2r), so it must be snake_case."""

import pytest

from bast.organizations.delivery import DeliveryRefused


def test_the_reason_is_the_code_of_the_email_entry() -> None:
    refused = DeliveryRefused("daily_cap", "Try again tomorrow")
    assert refused.reason == "daily_cap"
    assert refused.details == {"email": [{"code": "daily_cap", "message": "Try again tomorrow"}]}


@pytest.mark.parametrize("reason", ["limit", "daily_cap", "cap2", "a" * 64])
def test_a_snake_case_reason_of_up_to_64_characters_is_taken(reason: str) -> None:
    assert DeliveryRefused(reason).reason == reason


@pytest.mark.parametrize("reason", ["", "Daily cap", "daily-cap", "DailyCap", "2nd_try", "_cap", "a" * 65, "é"])
def test_any_other_reason_is_refused(reason: str) -> None:
    with pytest.raises(ValueError, match="snake_case"):
        DeliveryRefused(reason)
