"""`build_mime` refuses a header the `email` package cannot parse with a `PermanentMailError` on every
Python, including the patch releases whose parser crashes instead of refusing (CPython 3.12.3, Ubuntu
24.04's system Python, raises IndexError on an address with an empty domain; every 3.12 raises
AttributeError or UnboundLocalError on an unterminated domain literal)."""

import email._header_value_parser as header_parser
import email.headerregistry as header_registry
from collections.abc import Callable
from typing import Any

import pytest

from bast.mail import mime
from bast.mail.message import Message
from bast.mail.transport import PermanentMailError

MESSAGE = Message(to=("a@example.com",), subject="Hi", text="Body")
_real_get_domain: Callable[[str], Any] = header_parser.get_domain


@pytest.fixture
def py3123_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """The header parser as CPython 3.12.3 has it: `get_domain` reads `value[0]` of an empty domain."""

    def get_domain(value: str) -> Any:
        if not value:
            raise IndexError("string index out of range")
        return _real_get_domain(value)

    monkeypatch.setattr(header_parser, "get_domain", get_domain)


@pytest.mark.parametrize("sender", ["shop@", "Shop <shop@>", "Bast test <postmaster@"])
def test_a_sender_with_no_domain_is_refused_the_same_way_on_3_12_3(py3123_parser: None, sender: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mime, "make_msgid", lambda **kwargs: pytest.fail("make_msgid called with no domain"))  # pyright: ignore[reportUnknownLambdaType]
    with pytest.raises(PermanentMailError, match="domain"):
        mime.build_mime(MESSAGE, sender=sender)


@pytest.mark.parametrize(
    ("name", "value"),
    [("Resent-From", "shop@"), ("Resent-To", "Shop <shop@"), ("Resent-Sender", "x@"), ("Message-ID", "<x@")],
)
def test_a_header_with_no_domain_is_a_permanent_error_on_3_12_3(py3123_parser: None, name: str, value: str) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="Body", headers={name: value})
    with pytest.raises(PermanentMailError, match="could not be built") as info:
        mime.build_mime(message, sender="shop@example.com")
    assert value not in str(info.value)


@pytest.mark.parametrize("crash", [IndexError, AttributeError, UnboundLocalError])
@pytest.mark.parametrize("name", ["Resent-From", "Message-ID"])
def test_any_known_parser_crash_is_a_permanent_error(monkeypatch: pytest.MonkeyPatch, crash: type[Exception], name: str) -> None:
    def crashing(real: Callable[[str], Any]) -> Callable[[str], Any]:
        def parse(value: str) -> Any:
            if value == "<crash@example.com>":
                raise crash("parser bug")
            return real(value)

        return parse

    # Address headers look the parser up when they parse; MessageIDHeader holds it from import time.
    monkeypatch.setattr(header_parser, "get_address_list", crashing(header_parser.get_address_list))
    monkeypatch.setattr(header_registry.MessageIDHeader, "value_parser", staticmethod(crashing(header_registry.MessageIDHeader.value_parser)))
    message = Message(to=("a@example.com",), subject="Hi", text="Body", headers={name: "<crash@example.com>"})
    with pytest.raises(PermanentMailError, match="could not be built"):
        mime.build_mime(message, sender="shop@example.com")


# The real parser, no patching: these crash it on some interpreter (IndexError on 3.12.3; IndexError,
# AttributeError or UnboundLocalError on every 3.12). The answer must be built or a PermanentMailError.
CRASHERS = ["shop@", "Shop <shop@", "<x@", "<", '"', "a@[", "a@[1.2.3.4", "<x@[", "<@x.com>", "<>"]


@pytest.mark.parametrize("value", CRASHERS)
@pytest.mark.parametrize("name", ["Resent-From", "Resent-To", "Resent-Sender", "Message-ID"])
def test_a_header_the_parser_cannot_read_is_never_a_crash(name: str, value: str) -> None:
    message = Message(to=("a@example.com",), subject="Hi", text="Body", headers={name: value})
    try:
        mime.build_mime(message, sender="shop@example.com")
    except PermanentMailError:
        pass


@pytest.mark.parametrize("sender", CRASHERS)
def test_a_sender_the_parser_cannot_read_is_never_a_crash(sender: str) -> None:
    try:
        mime.build_mime(MESSAGE, sender=sender)
    except PermanentMailError:
        pass
