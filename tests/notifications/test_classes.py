"""`Notification`, `MailContent` and `InAppContent`: what a class declares and what its content may hold."""

import gc
from typing import Any
from types import MappingProxyType

import pytest

from bast.errors import ConfigurationError, InvalidInput
from bast.notifications import (
    InAppContent,
    MailContent,
    Notification,
    notification_classes,
)


def _in_app(self: Notification, user: object) -> InAppContent:
    return InAppContent(title="t")


def test_the_default_channel_is_in_app_and_the_kind_is_the_snake_cased_class_name() -> None:
    class InvoicePaid(Notification):
        def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="Paid")

    assert InvoicePaid.channels == ("in_app",)
    assert InvoicePaid.kind == "invoice_paid"


def test_a_class_sets_its_own_kind_and_channels() -> None:
    class Receipt(Notification):
        channels = ("mail", "in_app")
        kind = "invoice.paid"

        def to_mail(self, user: object) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="s", text="t")

        def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="t")

    assert Receipt.kind == "invoice.paid"
    assert Receipt.channels == ("mail", "in_app")
    assert Receipt in notification_classes()


def test_a_subclass_inherits_the_methods_its_parent_overrode() -> None:
    class Base(Notification):
        def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="t")

    class Child(Base):
        pass

    assert Child.kind == "child"


def test_empty_channels_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="Quiet.*channels"):
        type("Quiet", (Notification,), {"channels": ()})


def test_an_unknown_channel_is_named() -> None:
    with pytest.raises(ConfigurationError, match="Pager.*'sms'"):
        type("Pager", (Notification,), {"channels": ("sms",)})


def test_a_duplicate_channel_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Twice.*more than once"):
        type("Twice", (Notification,), {"channels": ("in_app", "in_app"), "to_in_app": _in_app})


def test_channels_must_be_a_tuple() -> None:
    with pytest.raises(ConfigurationError, match="Listy.*tuple"):
        type("Listy", (Notification,), {"channels": ["in_app"], "to_in_app": _in_app})


@pytest.mark.parametrize("channel, method", [("mail", "to_mail"), ("in_app", "to_in_app")])
def test_a_listed_channel_needs_its_method(channel: str, method: str) -> None:
    namespace = {"channels": (channel,)}
    with pytest.raises(ConfigurationError, match=f"Mute.*{channel}.*{method}"):
        type("Mute", (Notification,), namespace)


def test_a_channel_not_listed_needs_no_method() -> None:
    class OnlyMail(Notification):
        channels = ("mail",)

        def to_mail(self, user: object) -> MailContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return MailContent(subject="s", text="t")

    assert OnlyMail.channels == ("mail",)


def test_a_kind_over_128_characters_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Long.*128"):
        type("Long", (Notification,), {"kind": "k" * 129, "to_in_app": _in_app})


def test_a_kind_holding_a_nul_character_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Nul.*kind.*NUL"):
        type("Nul", (Notification,), {"kind": "a\x00b", "to_in_app": _in_app})


def test_a_kind_that_is_not_valid_utf8_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="Lone.*kind.*UTF-8"):
        type("Lone", (Notification,), {"kind": "a\ud800b", "to_in_app": _in_app})


def test_a_kind_must_be_text() -> None:
    with pytest.raises(ConfigurationError, match="Odd.*kind"):
        type("Odd", (Notification,), {"kind": 3, "to_in_app": _in_app})


def test_the_base_methods_are_not_implemented() -> None:
    with pytest.raises(NotImplementedError):
        Notification().to_mail(object())  # pyright: ignore[reportArgumentType]
    with pytest.raises(NotImplementedError):
        Notification().to_in_app(object())  # pyright: ignore[reportArgumentType]


def test_notification_classes_lists_live_subclasses_only() -> None:
    class Fleeting(Notification):
        def to_in_app(self, user: object) -> InAppContent:  # pyright: ignore[reportIncompatibleMethodOverride]
            return InAppContent(title="t")

    assert Fleeting in notification_classes()
    del Fleeting
    gc.collect()
    assert all(cls.__name__ != "Fleeting" for cls in notification_classes())


def test_mail_content_needs_text_or_html() -> None:
    with pytest.raises(InvalidInput, match="text or html"):
        MailContent(subject="Hi")
    assert MailContent(subject="Hi", text="x").text == "x"
    assert MailContent(subject="Hi", html="<p>x</p>", mailer="billing").mailer == "billing"


def test_mail_content_needs_a_subject() -> None:
    with pytest.raises(InvalidInput, match="subject"):
        MailContent(subject="", text="x")


def test_mail_content_is_frozen() -> None:
    content = MailContent(subject="Hi", text="x")
    with pytest.raises(AttributeError):
        content.subject = "other"  # pyright: ignore[reportAttributeAccessIssue]


def test_in_app_content_defaults() -> None:
    content = InAppContent(title="Paid")
    assert content.body is None and content.data == {}


@pytest.mark.parametrize("title", ["", "   "])
def test_an_empty_title_is_refused(title: str) -> None:
    with pytest.raises(InvalidInput, match="title"):
        InAppContent(title=title)


def test_a_title_over_255_characters_is_refused() -> None:
    assert InAppContent(title="t" * 255).title == "t" * 255
    with pytest.raises(InvalidInput, match="255"):
        InAppContent(title="t" * 256)


def test_data_must_be_json() -> None:
    with pytest.raises(InvalidInput, match="data"):
        InAppContent(title="t", data={"when": object()})
    with pytest.raises(InvalidInput, match="data"):
        InAppContent(title="t", data={"x": float("nan")})
    with pytest.raises(InvalidInput, match="data"):
        InAppContent(title="t", data={1: "x"})  # pyright: ignore[reportArgumentType]


def test_data_is_limited_to_16_kib_of_compact_json() -> None:
    at_limit = {"k": "x" * (16 * 1024 - len('{"k":""}'))}
    assert InAppContent(title="t", data=at_limit).data == at_limit
    with pytest.raises(InvalidInput, match="16 KiB"):
        InAppContent(title="t", data={"k": "x" * (16 * 1024)})


def test_data_is_copied_so_later_changes_do_not_reach_the_content() -> None:
    data = {"a": 1}
    content = InAppContent(title="t", data=data)
    data["a"] = 2
    assert content.data == {"a": 1}


def test_a_lone_surrogate_is_invalid_input_not_a_crash() -> None:
    with pytest.raises(InvalidInput, match="data"):
        InAppContent(title="t", data={"a": "\ud800"})
    with pytest.raises(InvalidInput, match="title"):
        InAppContent(title="\ud800")
    with pytest.raises(InvalidInput, match="body"):
        InAppContent(title="t", body="\ud800")
    with pytest.raises(InvalidInput, match="subject"):
        MailContent(subject="\ud800", text="x")
    with pytest.raises(InvalidInput, match="text"):
        MailContent(subject="s", text="\ud800")
    with pytest.raises(InvalidInput, match="html"):
        MailContent(subject="s", html="\ud800")


def test_mappings_in_data_become_plain_dicts() -> None:
    content = InAppContent(title="t", data=MappingProxyType({"a": MappingProxyType({"b": (1, 2)}), "c": [MappingProxyType({"d": 1})]}))
    assert content.data == {"a": {"b": [1, 2]}, "c": [{"d": 1}]}
    assert type(content.data) is dict and type(content.data["a"]) is dict


def test_non_text_title_and_subject_are_invalid_input() -> None:
    with pytest.raises(InvalidInput, match="title"):
        InAppContent(title=3)  # pyright: ignore[reportArgumentType]
    with pytest.raises(InvalidInput, match="subject"):
        MailContent(subject=None, text="x")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("text, html", [("", None), ("  \n", None), (None, ""), ("", "  ")])
def test_blank_text_and_html_count_as_no_body(text: str | None, html: str | None) -> None:
    with pytest.raises(InvalidInput, match="text or html"):
        MailContent(subject="s", text=text, html=html)


def test_one_blank_body_is_fine_beside_a_real_one() -> None:
    assert MailContent(subject="s", text="", html="<p>x</p>").html == "<p>x</p>"


def test_deeply_nested_data_is_invalid_input_not_a_recursion_error() -> None:
    from bast.notifications.notification import MAX_DATA_DEPTH

    data: dict[str, Any] = {}
    for _ in range(MAX_DATA_DEPTH + 1):
        data = {"a": data}
    with pytest.raises(InvalidInput, match="nested"):
        InAppContent(title="t", data=data)
    deep: Any = []
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(InvalidInput, match="nested"):
        InAppContent(title="t", data={"a": deep})


def test_data_nested_to_the_cap_is_accepted() -> None:
    from bast.notifications.notification import MAX_DATA_DEPTH

    data: Any = 1
    for _ in range(MAX_DATA_DEPTH - 1):
        data = {"a": data}
    assert InAppContent(title="t", data={"a": data}).data


def test_the_default_organization_reads_well_in_help() -> None:
    import inspect

    from bast.notifications import notify

    assert str(inspect.signature(notify)).endswith("= <the context's organization>) -> None")
