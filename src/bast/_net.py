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
