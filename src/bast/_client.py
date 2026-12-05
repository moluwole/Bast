"""Who the client is behind reverse proxies, and the bucket its requests are counted in.

The ASGI server reports the socket peer, which behind a proxy is the proxy. `X-Forwarded-For` names the
real client, but anyone can send that header: it is believed only when the peer is a proxy the operator
listed in `TRUSTED_PROXIES`, and then only the part the trusted proxies appended (read right to left)."""

import ipaddress
from collections.abc import Mapping

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network

FORWARDED_FOR = "x-forwarded-for"


def parse_trusted(value: str) -> tuple[Network, ...]:
    """The networks of a `TRUSTED_PROXIES` value: comma-separated addresses or CIDR ranges, whitespace
    and empty entries ignored, a bare address meaning that one host. Raises ValueError naming a bad entry."""
    networks: list[Network] = []
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            raise ValueError(f"TRUSTED_PROXIES entry {entry!r} is not an IP address or network") from None
    return tuple(networks)


def _parse(text: str) -> Address | None:
    """`text` as an address (an IPv4-mapped IPv6 one as its IPv4, so it matches IPv4 networks), else None."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_trusted(address: Address, trusted: tuple[Network, ...]) -> bool:
    return any(address in network for network in trusted if network.version == address.version)


def _forwarded_for(headers: Mapping[str, str]) -> list[str]:
    """Every entry of every `X-Forwarded-For` header, in order. A proxy may add its own copy of the header
    rather than extend the client's, and a Starlette `Headers` answers `get` with the first copy only, so
    all copies are read through `items()` (a mapping that already joined them has one value to split)."""
    entries: list[str] = []
    for name, value in headers.items():
        if name.lower() == FORWARDED_FOR:
            entries.extend(value.split(","))
    return entries


def client_address(peer: str | None, headers: Mapping[str, str], trusted: tuple[Network, ...]) -> str | None:
    """The client's address: `peer`, unless it is a trusted proxy, in which case the nearest address in
    `X-Forwarded-For` that is not itself a trusted proxy (all of them trusted: the left-most).

    A malformed entry ends the walk: what lies left of it was not written by a proxy we trust, so the
    last well-formed address is the answer (the peer when there is none). An IP is returned normalized;
    a peer that is not one (a test client's `testclient`) is returned as it is."""
    if peer is None:
        return None
    current = _parse(peer)
    if current is None:
        return peer
    if not trusted or not _is_trusted(current, trusted):
        return str(current)
    for entry in reversed(_forwarded_for(headers)):
        candidate = _parse(entry)
        if candidate is None:
            break
        current = candidate
        if not _is_trusted(candidate, trusted):
            break
    return str(current)


def address_bucket(address: str | None) -> str:
    """What requests are counted against: an IPv6 address by its /64 (one subscriber holds a whole /64, so
    counting single addresses would let one client dodge a limit), an IPv4-mapped one as its IPv4, an
    IPv4 address as itself; anything that is not an IP as it is, and no address as `unknown`."""
    if address is None:
        return "unknown"
    parsed = _parse(address)
    if parsed is None:
        return address
    if isinstance(parsed, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return str(parsed)
