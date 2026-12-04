"""The shared HTTP pieces: classification of responses and exceptions, and the secret-free error message."""

import httpx
import pytest

from bast.errors import ConfigurationError
from bast.mail.transport import PermanentMailError, RetryableMailError, Sent
from bast.mail.transports.http import classify_exception, classify_response, error_message, require_httpx


def response(status: int, **kwargs: object) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", "https://x.test/"), **kwargs)  # type: ignore[arg-type]


def test_success_takes_the_provider_id() -> None:
    assert classify_response("Resend", response(200, json={"id": "abc"}), secrets=()) == Sent("abc")
    assert classify_response("SES", response(200, json={"MessageId": "m1"}), secrets=(), id_field="MessageId") == Sent("m1")


@pytest.mark.parametrize("content", [b"", b"not json", b"[1]", b'{"id": 5}'])
def test_success_without_a_usable_id_is_still_sent(content: bytes) -> None:
    assert classify_response("Resend", response(202, content=content), secrets=()) == Sent(None)


def test_redirects_are_permanent() -> None:
    error = classify_response("Resend", response(302, headers={"location": "https://evil.test"}), secrets=())
    assert isinstance(error, PermanentMailError)


def test_error_message_has_status_and_short_text_only() -> None:
    text = error_message("Mailgun", response(422, json={"message": "x" * 500}), secrets=())
    assert text.startswith("Mailgun API returned 422: ")
    assert len(text.removeprefix("Mailgun API returned 422: ")) == 200


@pytest.mark.parametrize(
    "body",
    [{"message": "a"}, {"error": "a"}, {"error": {"message": "a"}}, {"detail": "a"}],
)
def test_error_text_comes_from_the_usual_provider_fields(body: dict[str, object]) -> None:
    assert error_message("P", response(400, json=body), secrets=()) == "P API returned 400: a"


def test_error_message_never_echoes_an_unstructured_body_or_secret() -> None:
    text = error_message("P", response(502, content=b"<html>secret-token internals</html>"), secrets=("secret-token",))
    assert "secret-token" not in text and "internals" not in text
    redacted = error_message("P", response(401, json={"message": "bad key secret-token"}), secrets=("secret-token",))
    assert "secret-token" not in redacted


def test_exceptions_classify() -> None:
    assert isinstance(classify_exception("P", httpx.ReadTimeout("slow")), RetryableMailError)
    assert isinstance(classify_exception("P", httpx.ConnectError("no")), RetryableMailError)
    assert isinstance(classify_exception("P", httpx.InvalidURL("bad")), PermanentMailError)


def test_require_httpx_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(__import__("sys").modules, "httpx", None)
    with pytest.raises(ConfigurationError, match=r"the ses transport needs bast\[ses\]: pip install 'bast\[ses\]'"):
        require_httpx("ses", "ses")


def test_a_logged_provider_error_is_masked_and_capped(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    text = error_message(
        "P", response(401, json={"message": "bad key secret-token " + "y" * 500}), secrets=("secret-token",)
    )
    logging.getLogger("bast.mail").error("Mail failed: %s", text)
    assert "secret-token" not in caplog.text
    assert len(text.removeprefix("P API returned 401: ")) == 200
