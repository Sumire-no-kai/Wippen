"""Destination policy for the managed outbound broker."""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import math
import re
from typing import Literal

Address = IPv4Address | IPv6Address
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_TRANSLATED = tuple(ip_network(network) for network in ("64:ff9b::/96", "64:ff9b:1::/48"))


def numeric_address(value: str) -> Address:
    address = ip_address(value)
    if isinstance(address, IPv6Address):
        if address.scope_id is not None:
            raise ValueError("Scoped IPv6 address is unavailable.")
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
    return address


@dataclass(frozen=True)
class Destination:
    host: str
    port: int

    def __post_init__(self):
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Invalid destination port.")
        host = self.host.lower().removesuffix(".")
        try:
            host = str(numeric_address(host))
        except ValueError:
            if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in host.split(".")):
                raise ValueError("Invalid destination hostname.") from None
        object.__setattr__(self, "host", host)

    @classmethod
    def from_authority(cls, authority: str) -> "Destination":
        host, separator, port = authority.rpartition(":")
        if not separator or not port.isascii() or not port.isdecimal() or len(port) > 5:
            raise ValueError("Use an exact host:port destination.")
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
            if ":" not in host:
                raise ValueError("Use brackets only for an IPv6 address.")
        elif ":" in host:
            raise ValueError("An IPv6 destination needs brackets.")
        return cls(host, int(port))

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"

    @property
    def local_name(self) -> bool:
        return self.host == "localhost" or self.host.endswith(".localhost")


@dataclass(frozen=True)
class EndpointGrant:
    destination: Destination
    expires_at: float | None
    private_addresses: frozenset[Address] = frozenset()
    loopback_only: bool = False
    by: Literal["policy", "user", "preapproved"] = "policy"
    scope: Literal["once", "session", "remembered_session"] | None = None

    def __post_init__(self):
        if self.expires_at is not None and not math.isfinite(self.expires_at):
            raise ValueError("A grant expiry must be finite.")
        # Capture the exact addresses authorized by the caller, including
        # IPv4-mapped literals supplied by trusted configuration.
        object.__setattr__(self, "private_addresses",
                           frozenset(numeric_address(str(address)) for address in self.private_addresses))


@dataclass(frozen=True)
class DestinationDecision:
    effect: Literal["allow", "ask", "deny"]
    addresses: tuple[Address, ...] = ()


def _public(address: Address) -> bool:
    if isinstance(address, IPv6Address) and (
        address.is_site_local or address.sixtofour is not None or address.teredo is not None
        or any(address in network for network in _TRANSLATED)
    ):
        return False
    return address.is_global and not address.is_private and not address.is_loopback and not address.is_link_local


def decide_destination(
    destination: Destination, grant: EndpointGrant | None, resolved: tuple[Address, ...] | None, *, now: float,
) -> DestinationDecision:
    """Check one exact endpoint and return only the numeric addresses safe to dial.

    Pass no resolved addresses for the pre-DNS decision. An unapproved hostname
    never reaches the resolver. A local name or literal needs a pre-admitted
    grant. Local names must resolve to loopback. Other private addresses
    require an explicit address in the grant.
    """
    # System resolvers also accept legacy numeric spellings. Require a
    # canonical IP literal when a name ends in a numeric label.
    last_label = destination.host.rsplit(".", 1)[-1]
    if last_label.isdecimal() or re.fullmatch(r"0x[0-9a-f]+", last_label):
        try:
            numeric_address(destination.host)
        except ValueError:
            return DestinationDecision("deny")
    live = grant is not None and grant.destination == destination and (grant.expires_at is None or now < grant.expires_at)
    if resolved is None:
        if live:
            return DestinationDecision("allow")
        try:
            literal = numeric_address(destination.host)
        except ValueError:
            if not destination.local_name:
                return DestinationDecision("ask")
        else:
            if _public(literal) and not literal.is_multicast and not literal.is_unspecified:
                return DestinationDecision("ask")
        return DestinationDecision("deny")
    if not live:
        return DestinationDecision("deny")
    assert grant is not None
    allowed = []
    for candidate in resolved:
        address = numeric_address(str(candidate))
        if address.is_multicast or address.is_unspecified:
            continue
        if grant.loopback_only:
            if address.is_loopback:
                allowed.append(address)
            continue
        if address in grant.private_addresses or (_public(address) and not destination.local_name):
            allowed.append(address)
    return DestinationDecision("allow", tuple(dict.fromkeys(allowed))) if allowed else DestinationDecision("deny")
