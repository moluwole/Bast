"""AWS Signature Version 4 request signing, for the AWS HTTP APIs Bast calls without an SDK.

Implements the documented algorithm (canonical request, string to sign, a signing key derived
from `AWS4` + secret through date, region and service) and returns the headers to add to the request.
Nothing here logs or raises with the secret in it.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote, urlsplit

ALGORITHM = "AWS4-HMAC-SHA256"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _encode(value: str) -> str:
    return quote(value, safe="-_.~")


def _host(url: str) -> str:
    """The Host header an HTTP client sends for `url`: no userinfo, no default port."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme):
        host = f"{host}:{port}"
    return host


def sign_request(
    *,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    key: str,
    secret: str,
    region: str,
    service: str,
    now: datetime,
    token: str | None = None,
    include_content_sha256: bool = True,
) -> dict[str, str]:
    """The headers to add to the request so AWS accepts it: `Authorization`, `X-Amz-Date`,
    `X-Amz-Content-Sha256` (unless `include_content_sha256` is off) and, with a session `token`,
    `X-Amz-Security-Token`.

    `headers` are the request's own headers; they are signed too (lowercased, trimmed), and `host` is
    taken from `url` when not given. Send exactly the signed values."""
    parts = urlsplit(url)
    moment = now.astimezone(UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    day = moment.strftime("%Y%m%d")
    payload_hash = _sha256(body)

    added: dict[str, str] = {"X-Amz-Date": amz_date}
    if include_content_sha256:
        added["X-Amz-Content-Sha256"] = payload_hash
    if token:
        added["X-Amz-Security-Token"] = token

    signed: dict[str, str] = {"host": _host(url)}
    for name, value in {**headers, **added}.items():
        signed[name.lower()] = " ".join(value.split())
    names = sorted(signed)

    path = quote(parts.path or "/", safe="/~")  # the path is encoded a second time for every service but S3
    query = "&".join(f"{k}={v}" for k, v in sorted((_encode(k), _encode(v)) for k, v in parse_qsl(parts.query, keep_blank_values=True)))
    canonical = "\n".join(
        [
            method.upper(),
            path,
            query,
            "".join(f"{name}:{signed[name]}\n" for name in names),
            ";".join(names),
            payload_hash,
        ]
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, _sha256(canonical.encode("utf-8"))])
    signing_key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret).encode("utf-8"), day), region), service), "aws4_request")
    signature = hmac.new(signing_key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    added["Authorization"] = f"{ALGORITHM} Credential={key}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}"
    return added
