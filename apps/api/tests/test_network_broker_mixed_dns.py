"""A host that also resolves to a non-public address must stay reachable.

getaddrinfo on Windows with Teredo enabled returns a 2001::/32 tunnel address next to
the genuine public ones. Requiring EVERY resolved address to be global therefore
rejected the whole request — observed live as
``Network target resolved to a non-public address: 2001::9df0:824`` on web_search and
scholar_search, for hosts that were perfectly reachable. Two such failures appeared in
one workflow, which would have silently disabled the industry-reference-value lookups
comp-modeling and comp-code now depend on.
"""

from __future__ import annotations

import pytest

from amodeling.services.network_broker import NetworkBroker


def _broker(addresses: set[str]) -> NetworkBroker:
    async def resolver(host: str, port: int) -> set[str]:
        return addresses

    return NetworkBroker(resolver=resolver)


@pytest.mark.asyncio
async def test_public_addresses_survive_a_teredo_sibling() -> None:
    broker = _broker({"93.184.216.34", "2001::9df0:824"})
    _, validated = await broker._validate_url("https://example.com/x")
    # The tunnel address is dropped, not treated as a reason to refuse the host.
    assert validated == {"93.184.216.34"}


@pytest.mark.asyncio
async def test_a_purely_non_public_host_is_still_refused() -> None:
    """The real SSRF case must keep failing."""
    broker = _broker({"127.0.0.1", "10.0.0.5", "2001::9df0:824"})
    with pytest.raises(ValueError, match="non-public address"):
        await broker._validate_url("https://internal.example.com/x")


@pytest.mark.asyncio
async def test_ordinary_public_resolution_is_unchanged() -> None:
    broker = _broker({"93.184.216.34", "2606:4700:4700::1111"})
    _, validated = await broker._validate_url("https://example.com/x")
    assert validated == {"93.184.216.34", "2606:4700:4700::1111"}


@pytest.mark.asyncio
async def test_unresolvable_host_still_fails() -> None:
    broker = _broker(set())
    with pytest.raises(ValueError, match="did not resolve"):
        await broker._validate_url("https://example.com/x")


def test_a_non_public_address_can_no_longer_be_an_expected_peer() -> None:
    """Filtering tightens peer validation rather than loosening it.

    _validate_connected_peer requires the actual peer to be in the validated set, so
    excluding non-public addresses from that set means one can no longer pass the
    membership check even hypothetically.
    """
    assert not NetworkBroker._is_public_ip("2001::9df0:824")
    assert not NetworkBroker._is_public_ip("127.0.0.1")
    assert not NetworkBroker._is_public_ip("169.254.169.254")  # cloud metadata
    assert not NetworkBroker._is_public_ip("not-an-ip")
    assert NetworkBroker._is_public_ip("93.184.216.34")
    assert NetworkBroker._is_public_ip("2606:4700:4700::1111")
