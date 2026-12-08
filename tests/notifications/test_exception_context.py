"""A refusal of a notification's content keeps no earlier error: `from None` inside an `except` still leaves
it in `__context__`, and a `UnicodeEncodeError` holds the whole text (`.object`), title, body or data."""

import math
from typing import Any

import pytest

from bast.errors import ConfigurationError, InvalidInput
from bast.notifications import InAppContent, MailContent, Notification

SECRET = "hunter2-do-not-keep"
LONE_SURROGATE = f"{SECRET}\ud800"  # does not encode as UTF-8


def assert_unchained(error: BaseException) -> None:
    assert [error.__cause__, error.__context__] == [None, None]


def assert_says_only_where_and_why(error: BaseException) -> None:
    assert SECRET not in str(error)
    assert SECRET not in repr(error.args)


def _in_app(self: Notification, user: object) -> InAppContent:
    return InAppContent(title="t")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(lambda: InAppContent(title=LONE_SURROGATE), id="in-app title"),
        pytest.param(lambda: InAppContent(title="t", body=LONE_SURROGATE), id="in-app body"),
        pytest.param(lambda: InAppContent(title="t", data={"note": LONE_SURROGATE}), id="in-app data value"),
        pytest.param(lambda: InAppContent(title="t", data={LONE_SURROGATE: 1}), id="in-app data key"),
        pytest.param(lambda: InAppContent(title="t", data={"a": [{"b": LONE_SURROGATE}]}), id="nested data"),
        pytest.param(lambda: MailContent(subject=LONE_SURROGATE, text="t"), id="mail subject"),
        pytest.param(lambda: MailContent(subject="s", text=LONE_SURROGATE), id="mail text"),
        pytest.param(lambda: MailContent(subject="s", html=LONE_SURROGATE), id="mail html"),
        pytest.param(lambda: MailContent(subject="s", text="t", mailer=LONE_SURROGATE), id="mail mailer"),
    ],
)
def test_text_that_is_not_utf8_is_refused_without_keeping_it(content: Any) -> None:
    with pytest.raises(InvalidInput, match="is not valid text \\(it holds a lone surrogate\\)") as raised:
        content()
    assert_unchained(raised.value)
    assert_says_only_where_and_why(raised.value)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        pytest.param({"note": {SECRET}}, "Object of type set is not JSON serializable", id="not serializable"),
        pytest.param({"note": math.nan}, "Out of range float values are not JSON compliant", id="nan"),
        pytest.param({"note": math.inf}, "Out of range float values are not JSON compliant", id="infinity"),
    ],
)
def test_data_that_is_not_json_is_refused_without_keeping_the_encoder_error(data: Any, reason: str) -> None:
    with pytest.raises(InvalidInput, match=f"^An in-app notification's data must be JSON: {reason}") as raised:
        InAppContent(title="t", data=data)
    assert_unchained(raised.value)
    assert_says_only_where_and_why(raised.value)


@pytest.mark.parametrize(
    ("key", "named"),
    [
        pytest.param(SECRET.encode(), "bytes", id="bytes key"),
        pytest.param((SECRET,), "tuple", id="tuple key"),
    ],
)
def test_a_key_that_is_not_text_is_refused_by_its_type_not_its_value(key: Any, named: str) -> None:
    with pytest.raises(
        InvalidInput, match=f"^An in-app notification's data must be JSON: a key is a {named}, not text$"
    ) as raised:
        InAppContent(title="t", data={key: 1})
    assert_unchained(raised.value)
    assert_says_only_where_and_why(raised.value)


def test_a_kind_that_is_not_utf8_is_refused_without_keeping_it() -> None:
    with pytest.raises(ConfigurationError, match=r"Bad\.kind is not valid UTF-8 text") as raised:
        type("Bad", (Notification,), {"kind": LONE_SURROGATE, "to_in_app": _in_app})
    assert_unchained(raised.value)
    assert_says_only_where_and_why(raised.value)
