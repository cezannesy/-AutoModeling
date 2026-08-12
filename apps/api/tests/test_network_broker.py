from __future__ import annotations

import gzip
from pathlib import Path

import httpx
import pytest

from amodeling.services.network_broker import NetworkBroker


async def _public_resolver(host: str, port: int) -> set[str]:
    assert port == 443
    return {"93.184.216.34"}


@pytest.mark.asyncio
async def test_broker_rejects_non_https_before_request(tmp_path: Path) -> None:
    requested = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requested
        requested = True
        return httpx.Response(200, request=request, text="unexpected")

    broker = NetworkBroker(
        cache_dir=tmp_path,
        resolver=_public_resolver,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ValueError, match="Only HTTPS"):
        await broker.get("http://example.com/")
    assert requested is False


@pytest.mark.asyncio
async def test_broker_rejects_private_dns_result(tmp_path: Path) -> None:
    async def private_resolver(host: str, port: int) -> set[str]:
        return {"127.0.0.1"}

    broker = NetworkBroker(cache_dir=tmp_path, resolver=private_resolver)
    with pytest.raises(ValueError, match="non-public"):
        await broker.get("https://example.com/")


@pytest.mark.asyncio
async def test_broker_revalidates_redirect_target(tmp_path: Path) -> None:
    seen: list[str] = []

    async def resolver(host: str, port: int) -> set[str]:
        seen.append(host)
        return {"93.184.216.34"} if host == "example.com" else {"10.0.0.1"}

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            request=request,
            headers={"location": "https://private.example/result"},
        )

    broker = NetworkBroker(
        cache_dir=tmp_path,
        resolver=resolver,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ValueError, match="non-public"):
        await broker.get("https://example.com/")
    assert seen == ["example.com", "private.example"]


@pytest.mark.asyncio
async def test_broker_limits_type_and_size(tmp_path: Path) -> None:
    async def binary_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "application/octet-stream"},
            content=b"binary",
        )

    broker = NetworkBroker(
        cache_dir=tmp_path / "binary",
        resolver=_public_resolver,
        transport=httpx.MockTransport(binary_handler),
    )
    with pytest.raises(ValueError, match="type is not allowed"):
        await broker.get("https://example.com/data")

    async def large_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/plain"},
            content=b"123456",
        )

    broker = NetworkBroker(
        cache_dir=tmp_path / "large",
        resolver=_public_resolver,
        transport=httpx.MockTransport(large_handler),
    )
    with pytest.raises(ValueError, match="size limit"):
        await broker.get("https://example.com/large", max_bytes=5)


@pytest.mark.asyncio
async def test_broker_caches_verified_response(tmp_path: Path) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "application/json"},
            json={"ok": True},
        )

    broker = NetworkBroker(
        cache_dir=tmp_path,
        resolver=_public_resolver,
        transport=httpx.MockTransport(handler),
    )
    first = await broker.get("https://example.com/data", allowed_content_types=("application/json",))
    second = await broker.get("https://example.com/data", allowed_content_types=("application/json",))
    assert first.json() == {"ok": True}
    assert second.from_cache is True
    assert calls == 1


@pytest.mark.asyncio
async def test_broker_does_not_decode_compressed_response_twice(tmp_path: Path) -> None:
    body = "compressed page content".encode()

    async def resolver(host: str, port: int) -> set[str]:
        return {"93.184.216.34"}

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8", "content-encoding": "gzip"},
            content=gzip.compress(body),
            request=request,
        )

    broker = NetworkBroker(
        cache_dir=tmp_path,
        resolver=resolver,
        transport=httpx.MockTransport(handler),
    )
    response = await broker.get("https://example.com", allowed_content_types=("text/",))

    assert response.text == body.decode()
    assert "content-encoding" not in response.headers
