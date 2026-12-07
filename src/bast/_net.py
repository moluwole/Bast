"""Network helpers shared by the mail transports, the storage disks and the settings."""

import ipaddress
from urllib.parse import urlsplit


def is_safe_endpoint(url: str) -> bool:
    """Whether `url` is https with a host, or plain http to this machine (localhost, 127.0.0.0/8,
    ::1; a local fake or relay): credentials sent to anything else over http travel in the clear."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return False
    if not host:
        return False
    scheme = parts.scheme.lower()
    if scheme == "https":
        return True
    if scheme != "http":
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_plain_http_endpoint(url: str) -> bool:
    """Whether `url` parses as plain http with a host (to any machine): what a development-only opt-in may allow."""
    try:
        parts = urlsplit(url.strip())
        return parts.scheme.lower() == "http" and bool(parts.hostname)
    except ValueError:
        return False


def endpoint_allowed(url: str, *, allow_http: bool) -> bool:
    """`is_safe_endpoint`, or with `allow_http` any plain-http URL with a host."""
    return is_safe_endpoint(url) or (allow_http and is_plain_http_endpoint(url))


def endpoint_refusal(label: str, *, allow_http: bool) -> str:
    """The error text for a refused endpoint, `label` naming the option or setting."""
    text = f"{label} must be an https URL (plain http only to localhost, 127.0.0.1 or ::1): credentials would travel in the clear"
    return text if allow_http else text + ". In development, STORAGE_ALLOW_HTTP_ENDPOINT=true with DEBUG=true allows plain http"
