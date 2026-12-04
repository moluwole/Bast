"""AWS Signature Version 4: the published test vector and the properties SES relies on."""

import hashlib
from datetime import UTC, datetime, timedelta, timezone

from bast.mail.sigv4 import sign_request

NOW = datetime(2015, 8, 30, 12, 36, 0, tzinfo=UTC)
KEY = "AKIDEXAMPLE"
SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"


def test_sigv4_matches_aws_example() -> None:
    """AWS's "post-vanilla" case from the Signature Version 4 test suite (credential scope
    20150830/us-east-1/service, signed headers host;x-amz-date, empty body):
    https://docs.aws.amazon.com/general/latest/gr/signature-v4-test-suite.html (also in aws-c-auth,
    tests/aws-signing-test-suite/v4/post-vanilla/)
    The suite's requests carry no X-Amz-Content-Sha256 header, so it is switched off here."""
    added = sign_request(
        method="POST",
        url="https://example.amazonaws.com/",
        headers={},
        body=b"",
        key=KEY,
        secret=SECRET,
        region="us-east-1",
        service="service",
        now=NOW,
        include_content_sha256=False,
    )
    assert added == {
        "X-Amz-Date": "20150830T123600Z",
        "Authorization": (
            "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
            "SignedHeaders=host;x-amz-date, "
            "Signature=5da7c1a2acd57cee7505fc6676e4e544621c30862966e37dddb68e92efbe5d6b"
        ),
    }


def test_sigv4_adds_the_payload_hash_and_signs_it() -> None:
    body = b'{"a": 1}'
    added = sign_request(
        method="POST", url="https://email.eu-west-1.amazonaws.com/v2/email/outbound-emails",
        headers={"Content-Type": "application/json"}, body=body, key=KEY, secret=SECRET,
        region="eu-west-1", service="ses", now=NOW,
    )
    assert added["X-Amz-Content-Sha256"] == hashlib.sha256(body).hexdigest()
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date," in added["Authorization"]
    assert "Credential=AKIDEXAMPLE/20150830/eu-west-1/ses/aws4_request" in added["Authorization"]
    assert "X-Amz-Security-Token" not in added


def test_sigv4_signs_the_session_token() -> None:
    plain = sign_request(
        method="POST", url="https://email.us-east-1.amazonaws.com/x", headers={}, body=b"",
        key=KEY, secret=SECRET, region="us-east-1", service="ses", now=NOW,
    )
    with_token = sign_request(
        method="POST", url="https://email.us-east-1.amazonaws.com/x", headers={}, body=b"",
        key=KEY, secret=SECRET, region="us-east-1", service="ses", now=NOW, token="SESSION",
    )
    assert with_token["X-Amz-Security-Token"] == "SESSION"
    assert "x-amz-security-token" in with_token["Authorization"].split("SignedHeaders=")[1].split(",")[0].split(";")
    assert with_token["Authorization"] != plain["Authorization"]


def test_sigv4_is_deterministic_and_depends_on_body_and_time() -> None:
    def sign(body: bytes, now: datetime) -> str:
        return sign_request(
            method="POST", url="https://email.us-east-1.amazonaws.com/x", headers={}, body=body,
            key=KEY, secret=SECRET, region="us-east-1", service="ses", now=now,
        )["Authorization"]

    assert sign(b"a", NOW) == sign(b"a", NOW)
    assert sign(b"a", NOW) != sign(b"b", NOW)
    assert sign(b"a", NOW) != sign(b"a", NOW + timedelta(seconds=1))


def test_sigv4_uses_utc_whatever_the_timezone_of_now() -> None:
    zone = timezone(timedelta(hours=5))
    local = NOW.astimezone(zone)
    args = dict(method="POST", url="https://email.us-east-1.amazonaws.com/x", headers={}, body=b"",
                key=KEY, secret=SECRET, region="us-east-1", service="ses")
    assert sign_request(**args, now=local) == sign_request(**args, now=NOW)  # type: ignore[arg-type]
