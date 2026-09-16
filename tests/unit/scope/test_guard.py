from uuid import uuid4

import httpx
import pytest

from app.core.errors import ScopeViolation
from app.domain.enums import ScopeMode
from app.scope.guard import ScopeGuard, ScopePolicyData
from app.scope.http import ScopedHttpClient


def policy(
    mode: ScopeMode = ScopeMode.LOCAL_ONLY,
    *,
    hosts: tuple[str, ...] = (),
    cidrs: tuple[str, ...] = (),
    blocked_ports: tuple[int, ...] = (),
) -> ScopePolicyData:
    return ScopePolicyData(
        id=uuid4(),
        mode=mode,
        allowed_hosts=hosts,
        allowed_cidrs=cidrs,
        blocked_ports=blocked_ports,
        allowed_schemes=("http", "https"),
    )


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8000", "http://127.0.0.1", "http://[::1]:8080"],
)
def test_local_only_allows_loopback(url: str) -> None:
    guard = ScopeGuard(policy(), resolver=lambda _host, _port: ["127.0.0.1"])
    assert guard.evaluate(url).allowed


def test_local_only_rejects_public_and_mixed_dns_answers() -> None:
    public = ScopeGuard(policy(), resolver=lambda _host, _port: ["93.184.216.34"])
    mixed = ScopeGuard(policy(), resolver=lambda _host, _port: ["127.0.0.1", "93.184.216.34"])
    assert not public.evaluate("https://example.test").allowed
    assert not mixed.evaluate("https://mixed.test").allowed


def test_private_network_and_explicit_allowlist() -> None:
    private = ScopeGuard(policy(ScopeMode.PRIVATE_NETWORK), resolver=lambda *_: ["10.2.3.4"])
    explicit_host = ScopeGuard(
        policy(ScopeMode.EXPLICIT_ALLOWLIST, hosts=("target.test",)),
        resolver=lambda *_: ["93.184.216.34"],
    )
    explicit_cidr = ScopeGuard(
        policy(ScopeMode.EXPLICIT_ALLOWLIST, cidrs=("192.0.2.0/24",)),
        resolver=lambda *_: ["192.0.2.9"],
    )
    assert private.evaluate("http://private.test").allowed
    assert explicit_host.evaluate("https://target.test").allowed
    assert explicit_cidr.evaluate("https://cidr.test").allowed


def test_blocked_port_and_invalid_scheme() -> None:
    guard = ScopeGuard(policy(blocked_ports=(8080,)), resolver=lambda *_: ["127.0.0.1"])
    assert guard.evaluate("http://localhost:8080").reason_codes == ("PORT_BLOCKED",)
    assert not guard.evaluate("file:///etc/passwd").allowed


def test_redirect_destination_is_revalidated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://public.test/escape"})

    resolver = lambda host, _port: [  # noqa: E731
        "127.0.0.1" if host == "allowed.test" else "93.184.216.34"
    ]
    client = ScopedHttpClient(
        ScopeGuard(policy(), resolver=resolver),
        timeout=1,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ScopeViolation):
        client.request("GET", "http://allowed.test/start")
    client.close()


def test_dns_change_before_connection_is_rejected() -> None:
    answers = iter((["127.0.0.1"], ["127.0.0.2"]))
    guard = ScopeGuard(policy(), resolver=lambda *_: next(answers))
    first = guard.evaluate("http://changing.test")
    second = guard.revalidate("http://changing.test", first)
    assert not second.allowed
    assert second.reason_codes == ("DNS_RESULTS_CHANGED",)
