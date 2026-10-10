import ipaddress
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import SplitResult, urlsplit, urlunsplit
from uuid import UUID

from app.core.config import get_settings
from app.domain.enums import ScopeMode

AddressResolver = Callable[[str, int], Iterable[str]]

_METADATA_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)


class ScopePolicyLike(Protocol):
    id: UUID
    mode: ScopeMode
    allowed_hosts: list[str]
    allowed_cidrs: list[str]
    blocked_ports: list[int]
    allowed_schemes: list[str]


@dataclass(frozen=True, slots=True)
class ScopePolicyData:
    id: UUID
    mode: ScopeMode
    allowed_hosts: tuple[str, ...]
    allowed_cidrs: tuple[str, ...]
    blocked_ports: tuple[int, ...]
    allowed_schemes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    allowed: bool
    reason_codes: tuple[str, ...]
    normalized_destination: str | None
    resolved_addresses: tuple[str, ...]
    policy_id: UUID


def system_resolver(hostname: str, port: int) -> Iterable[str]:
    return {
        str(item[4][0])
        for item in socket.getaddrinfo(
            hostname, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
        )
    }


class ScopeGuard:
    def __init__(
        self,
        policy: ScopePolicyData,
        *,
        resolver: AddressResolver = system_resolver,
        admin_allowed_unsafe_cidrs: Iterable[str] = (),
    ) -> None:
        self.policy = policy
        self.resolver = resolver
        self._allowed_networks = self._parse_networks(policy.allowed_cidrs)
        self._admin_allowed_unsafe_networks = self._parse_networks(
            admin_allowed_unsafe_cidrs
        )

    @classmethod
    def from_model(
        cls,
        policy: ScopePolicyLike,
        *,
        resolver: AddressResolver = system_resolver,
        admin_allowed_unsafe_cidrs: Iterable[str] | None = None,
    ) -> "ScopeGuard":
        data = ScopePolicyData(
            id=policy.id,
            mode=ScopeMode(policy.mode),
            allowed_hosts=tuple(policy.allowed_hosts),
            allowed_cidrs=tuple(policy.allowed_cidrs),
            blocked_ports=tuple(policy.blocked_ports),
            allowed_schemes=tuple(policy.allowed_schemes),
        )
        administrator_networks = (
            get_settings().scope_admin_allowed_unsafe_cidrs
            if admin_allowed_unsafe_cidrs is None
            else admin_allowed_unsafe_cidrs
        )
        return cls(
            data,
            resolver=resolver,
            admin_allowed_unsafe_cidrs=administrator_networks,
        )

    @staticmethod
    def _parse_networks(
        values: Iterable[str],
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for value in values:
            networks.append(ipaddress.ip_network(value, strict=False))
        return tuple(networks)

    def evaluate(self, destination: str) -> ScopeDecision:
        try:
            parsed = urlsplit(destination)
        except ValueError:
            return self._deny("INVALID_URL")
        scheme = parsed.scheme.lower()
        if scheme not in {value.lower() for value in self.policy.allowed_schemes}:
            return self._deny("SCHEME_NOT_ALLOWED")
        if scheme not in {"http", "https"}:
            return self._deny("UNSUPPORTED_SCHEME")
        if not parsed.hostname or parsed.username or parsed.password:
            return self._deny("INVALID_DESTINATION")
        hostname = parsed.hostname.rstrip(".").lower()
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError:
            return self._deny("INVALID_PORT")
        if port in self.policy.blocked_ports:
            return self._deny("PORT_BLOCKED", self._normalize(parsed, hostname, port))
        normalized = self._normalize(parsed, hostname, port)
        try:
            addresses = self._resolve(hostname, port)
        except (OSError, ValueError):
            return self._deny("DNS_RESOLUTION_FAILED", normalized)
        if not addresses:
            return self._deny("DNS_NO_RESULTS", normalized)
        host_allowed = self._host_allowed(hostname)
        if self.policy.mode == ScopeMode.EXPLICIT_ALLOWLIST and host_allowed:
            invalid = [address for address in addresses if not self._host_address_allowed(address)]
        else:
            invalid = [address for address in addresses if not self._address_allowed(address)]
        if invalid:
            return ScopeDecision(
                allowed=False,
                reason_codes=("UNSAFE_OR_OUT_OF_SCOPE_ADDRESS",),
                normalized_destination=normalized,
                resolved_addresses=tuple(str(address) for address in addresses),
                policy_id=self.policy.id,
            )
        if self.policy.mode == ScopeMode.EXPLICIT_ALLOWLIST:
            cidr_allowed = all(self._in_allowed_networks(address) for address in addresses)
            if not host_allowed and not cidr_allowed:
                return ScopeDecision(
                    allowed=False,
                    reason_codes=("DESTINATION_NOT_ALLOWLISTED",),
                    normalized_destination=normalized,
                    resolved_addresses=tuple(str(address) for address in addresses),
                    policy_id=self.policy.id,
                )
        return ScopeDecision(
            allowed=True,
            reason_codes=("ALLOWED",),
            normalized_destination=normalized,
            resolved_addresses=tuple(str(address) for address in addresses),
            policy_id=self.policy.id,
        )

    def revalidate(self, destination: str, previous: ScopeDecision) -> ScopeDecision:
        current = self.evaluate(destination)
        if not current.allowed:
            return current
        if set(previous.resolved_addresses) != set(current.resolved_addresses):
            return ScopeDecision(
                allowed=False,
                reason_codes=("DNS_RESULTS_CHANGED",),
                normalized_destination=current.normalized_destination,
                resolved_addresses=current.resolved_addresses,
                policy_id=self.policy.id,
            )
        return current

    def _resolve(
        self, hostname: str, port: int
    ) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            raw_addresses = self.resolver(hostname, port)
        else:
            raw_addresses = (str(literal),)
        return tuple(sorted({ipaddress.ip_address(value) for value in raw_addresses}, key=str))

    def _address_allowed(self, address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        address = self._classification_address(address)
        if self._always_forbidden(address):
            return False
        if self.policy.mode == ScopeMode.LOCAL_ONLY:
            return address.is_loopback
        if self._unsafe_address(address):
            if not self._in_admin_allowed_unsafe_networks(address):
                return False
            if self.policy.mode == ScopeMode.PRIVATE_NETWORK:
                return True
            return self._in_allowed_networks(address)
        if self.policy.mode == ScopeMode.PRIVATE_NETWORK:
            return False
        return self._in_allowed_networks(address)

    def _host_address_allowed(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> bool:
        address = self._classification_address(address)
        if self._always_forbidden(address):
            return False
        if self._unsafe_address(address):
            return self._in_allowed_networks(
                address
            ) and self._in_admin_allowed_unsafe_networks(address)
        return True

    @staticmethod
    def _unsafe_address(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        return (
            address.is_loopback
            or address.is_link_local
            or address.is_private
            or address.is_reserved
        )

    @staticmethod
    def _classification_address(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            return address.ipv4_mapped
        return address

    @staticmethod
    def _always_forbidden(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        return (
            address in _METADATA_ADDRESSES
            or address.is_unspecified
            or address.is_multicast
        )

    def _in_allowed_networks(self, address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return any(
            address.version == network.version and address in network
            for network in self._allowed_networks
        )

    def _in_admin_allowed_unsafe_networks(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> bool:
        return any(
            address.version == network.version and address in network
            for network in self._admin_allowed_unsafe_networks
        )

    def _host_allowed(self, hostname: str) -> bool:
        for pattern in self.policy.allowed_hosts:
            normalized = pattern.rstrip(".").lower()
            if normalized.startswith("*."):
                suffix = normalized[1:]
                if hostname.endswith(suffix) and hostname != suffix[1:]:
                    return True
            elif hostname == normalized:
                return True
        return False

    @staticmethod
    def _normalize(parsed: SplitResult, hostname: str, port: int) -> str:
        scheme = parsed.scheme.lower()
        default_port = 443 if scheme == "https" else 80
        host_display = f"[{hostname}]" if ":" in hostname else hostname
        netloc = host_display if port == default_port else f"{host_display}:{port}"
        return urlunsplit(
            (
                scheme,
                netloc,
                parsed.path or "/",
                parsed.query,
                "",
            )
        )

    def _deny(self, reason: str, normalized: str | None = None) -> ScopeDecision:
        return ScopeDecision(
            allowed=False,
            reason_codes=(reason,),
            normalized_destination=normalized,
            resolved_addresses=(),
            policy_id=self.policy.id,
        )
