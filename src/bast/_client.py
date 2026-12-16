"""Who the client is behind reverse proxies, and the bucket its requests are counted in.

The ASGI server reports the socket peer, which behind a proxy is the proxy. `X-Forwarded-For` names the
real client (so does the standard `Forwarded`, per `TRUSTED_PROXY_HEADER`), but anyone can send that header:
it is believed only when the peer is a proxy the operator listed in `TRUSTED_PROXIES`, and then only the
part the trusted proxies appended (read right to left)."""

import ipaddress
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from bast.settings import Settings

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network
type ProxyHeader = Literal["x-forwarded-for", "forwarded"]

FORWARDED_FOR: Final = "x-forwarded-for"
FORWARDED: Final = "forwarded"
MAX_ENTRY_LENGTH: Final = 64
"""The longest address value believed (an `X-Forwarded-For` entry, a `Forwarded` `for` value): no address
with a port is longer, so a longer one is malformed."""
MAX_PEER_LENGTH: Final = 45
"""The longest peer that is not an IP kept as its label (the audit column's width)."""
MAX_HOPS: Final = 32
"""The most entries (right to left) one walk examines; at the limit the answer is the last address trusted."""
PEER_CACHE_SIZE: Final = 4096
"""How many peers' normal forms `ClientAddresses.resolve` remembers (no trusted proxy): bounded, so a flood of
addresses costs at most this many short strings."""
_IPV4_WITH_PORT = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}):\d+")
_BRACKETED_IPV6 = re.compile(r"\[([^\]]+)\](?::\d+)?")
_MAPPED = ipaddress.IPv6Network("::ffff:0:0/96")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"', re.DOTALL)
_ESCAPE = re.compile(r"\\(.)", re.DOTALL)


def parse_trusted(value: str) -> tuple[Network, ...]:
    """The networks of a `TRUSTED_PROXIES` value: comma-separated addresses or CIDR ranges, whitespace
    and empty entries ignored, a bare address meaning that one host. Raises ValueError naming a bad entry."""
    networks: list[Network] = []
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ValueError(f"TRUSTED_PROXIES entry {entry!r} is not an IP address or network") from None
        # Addresses are matched as IPv4 once unmapped (see `_parse`), so a mapped network must be one too.
        if isinstance(network, ipaddress.IPv6Network) and network.prefixlen >= 96 and network.subnet_of(_MAPPED):
            network = ipaddress.IPv4Network((int(network.network_address) & 0xFFFFFFFF, network.prefixlen - 96))
        networks.append(network)
    return tuple(networks)


def _parse(text: str) -> Address | None:
    """`text` as an address, else None. A port is dropped where it is unambiguous (`1.2.3.4:80`, `[v6]:80`,
    which some proxies write), an IPv6 scope id always (it is client-chosen text that would reach logs), and
    an IPv4-mapped IPv6 address becomes its IPv4, so it matches IPv4 networks."""
    text = text.strip()
    if (match := _IPV4_WITH_PORT.fullmatch(text) or _BRACKETED_IPV6.fullmatch(text)) is not None:
        text = match.group(1)
    if ":" in text:
        text = text.partition("%")[0]
    try:
        address = ipaddress.ip_address(text)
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


def _forwarded_elements(headers: Mapping[str, str]) -> Iterator[str | None]:
    """Every element of every `Forwarded` header, right to left (last line first); None for a malformed one,
    which ends the walk. A quoted string (with `\\` escapes) may hold commas, so a proxy's own `host="a,b"`
    stays in its element; read from the right, a client's unclosed quote on the left of the proxy's element
    is reached only after that element is whole, so it cannot swallow it."""
    lines = [value for name, value in headers.items() if name.lower() == FORWARDED]
    for line in reversed(lines):
        yield from _elements_from_right(line)


def _elements_from_right(line: str) -> Iterator[str | None]:
    """The elements of one `Forwarded` line, right to left: split on the commas outside quoted strings, a
    quote escaped when an odd number of backslashes precede it; an element left inside an unclosed quote is
    None. Linear: each `rfind` scans a stretch no other one does."""
    end = len(line)
    quote, comma = line.rfind('"'), line.rfind(",")
    quoted = False
    while True:
        if not quoted and comma > quote:
            yield line[comma + 1 : end]
            end = comma
            comma = line.rfind(",", 0, comma)
            continue
        if quote < 0:
            break
        start = quote
        while start > 0 and line[start - 1] == "\\":
            start -= 1
        if (quote - start) % 2 == 0:
            quoted = not quoted
        if comma > quote:  # it was inside the quoted string just left
            comma = line.rfind(",", 0, quote)
        quote = line.rfind('"', 0, quote)
    yield None if quoted else line[:end]


def _parameters(element: str) -> list[str]:
    """The `name=value` pairs of one element: split on the semicolons outside quoted strings (a backslash
    escapes the next character)."""
    pairs: list[str] = []
    start, quoted, escaped = 0, False, False
    for index, char in enumerate(element):
        if escaped:
            escaped = False
        elif char == "\\":  # as `_elements_from_right` reads it: an odd run of backslashes escapes
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            pairs.append(element[start:index])
            start = index + 1
    pairs.append(element[start:])
    return pairs


def _forwarded_address(element: str | None) -> Address | None:
    """The `for=` address of one `Forwarded` element, None when the element is malformed: no `for`, two of
    them, `unknown`, an obfuscated `_name`, a value over `MAX_ENTRY_LENGTH`, or anything that is not an IP.
    Every other parameter (`by`, `proto`, `host`) is ignored, whatever its length."""
    if element is None:
        return None
    if ";" not in element and '"' not in element:  # the common `for=1.2.3.4`: no need to walk it
        pairs = [element]
    else:
        pairs = _parameters(element)
    values = [value.strip() for pair in pairs for name, _, value in [pair.partition("=")] if name.strip().lower() == "for"]
    if len(values) != 1:
        return None
    value = values[0]
    if value.startswith('"'):
        if (match := _QUOTED.fullmatch(value)) is None:
            return None
        value = _ESCAPE.sub(r"\1", match.group(1))
    elif '"' in value:
        return None
    return None if len(value) > MAX_ENTRY_LENGTH else _parse(value)


def _peer_label(peer: str) -> str | None:
    """A peer that is not an IP (a test client's `testclient`) as it is, or None when it cannot be a label:
    empty, longer than `MAX_PEER_LENGTH`, or holding a character that is not printable (a NUL, a newline)."""
    if not peer or len(peer) > MAX_PEER_LENGTH or not peer.isprintable():
        return None
    return peer


def client_address(
    peer: str | None, headers: Mapping[str, str], trusted: tuple[Network, ...], header: ProxyHeader = FORWARDED_FOR
) -> str | None:
    """The client's address: `peer`, unless it is a trusted proxy, in which case the nearest address in the
    `header` (`X-Forwarded-For` or `Forwarded`, never both) that is not itself a trusted proxy (all of them
    trusted: the left-most).

    A malformed entry (an address over `MAX_ENTRY_LENGTH`, a `Forwarded` element without one `for`) ends the
    walk: what lies left of it was not written by a proxy we trust, so the last well-formed address is the
    answer (the peer when there is none). So does the `MAX_HOPS`th entry, answering the last address trusted.
    An IP is returned normalized; a peer that is not one (a test client's `testclient`) is returned as it is,
    unless it cannot be a label (`_peer_label`): then None."""
    if peer is None:
        return None
    current = _parse(peer)
    if current is None:
        return _peer_label(peer)
    if not trusted or not _is_trusted(current, trusted):
        return str(current)
    candidates: Iterator[Address | None]
    if header == FORWARDED:
        candidates = (_forwarded_address(element) for element in _forwarded_elements(headers))
    else:
        candidates = (
            None if len(entry := raw.strip()) > MAX_ENTRY_LENGTH else _parse(entry)
            for raw in reversed(_forwarded_for(headers))
        )
    for candidate in islice(candidates, MAX_HOPS):
        if candidate is None:
            break
        current = candidate
        if not _is_trusted(candidate, trusted):
            break
    return str(current)


@lru_cache(maxsize=PEER_CACHE_SIZE)
def _peer_form(peer: str) -> str | None:
    """`peer` as `client_address` answers it with no trusted proxy: normalized when it is an IP, else its label."""
    parsed = _parse(peer)
    return _peer_label(peer) if parsed is None else str(parsed)


@dataclass(frozen=True)
class ClientAddresses:
    """The resolver an app is configured with: which proxies are trusted and which header they write."""

    trusted: tuple[Network, ...] = ()
    header: ProxyHeader = FORWARDED_FOR

    def resolve(self, peer: str | None, headers: Mapping[str, str]) -> str | None:
        """`client_address` with this resolver's networks and header. Trusting no proxy (the default), the
        peer's normal form, remembered: every door resolves every request, so this path must stay cheap."""
        if not self.trusted:
            return None if peer is None else _peer_form(peer)
        return client_address(peer, headers, self.trusted, self.header)

    @classmethod
    def from_settings(cls, settings: "Settings") -> "ClientAddresses":
        return cls(parse_trusted(settings.trusted_proxies), settings.trusted_proxy_header)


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
