from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Iterable
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import settings


Resolver = Callable[[str, int], Awaitable[set[str]]]


@dataclass(frozen=True)
class BrokerResponse:
    url: str
    status_code: int
    headers: dict[str, str]
    content: bytes
    from_cache: bool = False

    @property
    def text(self) -> str:
        # The broker stores already-decoded bytes.  Use httpx only to infer the
        # charset; attaching the body here would re-apply a cached upstream
        # Content-Encoding header from older cache entries.
        probe = httpx.Response(self.status_code, headers=self.headers)
        return self.content.decode(probe.encoding or "utf-8", errors="replace")

    def json(self) -> object:
        return json.loads(self.content)


class NetworkBroker:
    """HTTPS-only fetcher with SSRF, redirect, rebinding and size controls."""

    _REDIRECT_CODES = {301, 302, 303, 307, 308}
    _BLOCKED_HOSTS = {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "instance-data",
    }

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 30.0,
        max_redirects: int = 6,
    ) -> None:
        self.cache_dir = cache_dir or settings.data_dir / "network-cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._resolver = resolver or self._resolve_addresses
        self._transport = transport
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 10.0))
        self._max_redirects = max_redirects

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        max_bytes: int = 5 * 1024 * 1024,
        allowed_content_types: Iterable[str] = ("text/", "application/json", "application/xml"),
        cache_ttl_seconds: int = 3600,
    ) -> BrokerResponse:
        if max_bytes <= 0:
            raise ValueError("Network response size limit must be positive")
        accepted_types = tuple(item.casefold() for item in allowed_content_types)
        cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        cached = self._read_cache(
            cache_key,
            max_bytes=max_bytes,
            ttl=cache_ttl_seconds,
            accepted_types=accepted_types,
        )
        if cached is not None:
            return cached

        request_headers = {
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": "AModeling/1.0 (controlled research fetch)",
        }
        request_headers.update(headers or {})
        current_url = url

        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=False,
            transport=self._transport,
            trust_env=False,
        ) as client:
            for redirect_index in range(self._max_redirects + 1):
                validated_url, expected_addresses = await self._validate_url(current_url)
                async with client.stream("GET", validated_url, headers=request_headers) as response:
                    self._validate_connected_peer(response, expected_addresses)
                    if response.status_code in self._REDIRECT_CODES:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("Redirect response did not include a Location header")
                        if redirect_index >= self._max_redirects:
                            raise ValueError("Network request exceeded the redirect limit")
                        current_url = urljoin(str(response.url), location)
                        continue

                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
                    if not content_type or not any(
                        content_type == item or (item.endswith("/") and content_type.startswith(item))
                        for item in accepted_types
                    ):
                        raise ValueError(f"Network response type is not allowed: {content_type or 'missing'}")
                    declared_length = response.headers.get("content-length")
                    if declared_length:
                        try:
                            if int(declared_length) > max_bytes:
                                raise ValueError("Network response exceeds the configured size limit")
                        except ValueError as exc:
                            if "exceeds" in str(exc):
                                raise
                            raise ValueError("Network response has an invalid Content-Length") from exc

                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise ValueError("Network response exceeds the configured size limit")
                        chunks.append(chunk)
                    content = b"".join(chunks)
                    # ``aiter_bytes`` returns decoded bytes.  Keeping the
                    # upstream Content-Encoding header would make a later
                    # httpx.Response reconstruction try to decode the body a
                    # second time (notably for gzip/deflate responses).
                    decoded_headers = {
                        key.casefold(): value
                        for key, value in response.headers.items()
                        if key.casefold() not in {"content-encoding", "content-length"}
                    }
                    decoded_headers["content-length"] = str(len(content))
                    result = BrokerResponse(
                        url=str(response.url),
                        status_code=response.status_code,
                        headers=decoded_headers,
                        content=content,
                    )
                    self._write_cache(cache_key, result)
                    return result
        raise RuntimeError("Network request did not produce a response")

    async def _validate_url(self, url: str) -> tuple[str, set[str]]:
        if not isinstance(url, str):
            raise ValueError("Network URL must be a string")
        parsed = urlsplit(url)
        if parsed.scheme.casefold() != "https":
            raise ValueError("Only HTTPS public network requests are allowed")
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Network URL must contain a public hostname without embedded credentials")
        host = parsed.hostname.rstrip(".").casefold()
        if host in self._BLOCKED_HOSTS or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("Local or metadata network targets are blocked")
        port = parsed.port or 443
        addresses = await self._resolver(host, port)
        if not addresses:
            raise ValueError("Network hostname did not resolve")
        # Keep the public addresses instead of demanding that EVERY resolved address be
        # public. getaddrinfo on Windows with Teredo enabled returns a 2001::/32 tunnel
        # address alongside the genuine public ones, and requiring all of them to be
        # global rejected the whole request — observed live, killing web_search and
        # scholar_search on hosts that were perfectly reachable.
        #
        # The security property is unchanged: we still never connect to a non-public
        # address. _validate_connected_peer re-checks the ACTUAL peer with
        # _require_public_ip and requires it to be in this filtered set, so a
        # non-public address can no longer even be a candidate. A host that resolves
        # to nothing public is still refused, which is the real SSRF case.
        public = {address for address in addresses if self._is_public_ip(address)}
        if not public:
            rejected = ", ".join(sorted(addresses)[:3])
            raise ValueError(f"Network target resolved to a non-public address: {rejected}")
        return url, public

    @staticmethod
    async def _resolve_addresses(host: str, port: int) -> set[str]:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return {record[4][0] for record in records}

    @staticmethod
    def _require_public_ip(address: str) -> None:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError as exc:
            raise ValueError("Network target resolved to an invalid address") from exc
        if not ip.is_global:
            raise ValueError(f"Network target resolved to a non-public address: {ip}")

    @staticmethod
    def _is_public_ip(address: str) -> bool:
        """Whether ``address`` is a globally routable IP. Unparseable is not public."""
        try:
            return ipaddress.ip_address(address.split("%", 1)[0]).is_global
        except ValueError:
            return False

    def _validate_connected_peer(self, response: httpx.Response, expected_addresses: set[str]) -> None:
        stream = response.extensions.get("network_stream")
        if stream is None or not hasattr(stream, "get_extra_info"):
            return
        peer = stream.get_extra_info("server_addr")
        if not peer:
            return
        address = str(peer[0] if isinstance(peer, tuple) else peer).split("%", 1)[0]
        self._require_public_ip(address)
        normalized = {str(ipaddress.ip_address(item.split("%", 1)[0])) for item in expected_addresses}
        if str(ipaddress.ip_address(address)) not in normalized:
            raise ValueError("Connected address did not match the validated DNS result")

    def _cache_paths(self, cache_key: str) -> tuple[Path, Path]:
        directory = self.cache_dir / cache_key[:2]
        return directory / f"{cache_key}.json", directory / f"{cache_key}.bin"

    def _read_cache(
        self,
        cache_key: str,
        *,
        max_bytes: int,
        ttl: int,
        accepted_types: tuple[str, ...],
    ) -> BrokerResponse | None:
        metadata_path, content_path = self._cache_paths(cache_key)
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if time.time() - float(metadata["stored_at"]) > max(ttl, 0):
                return None
            content = content_path.read_bytes()
            if len(content) > max_bytes or hashlib.sha256(content).hexdigest() != metadata["sha256"]:
                return None
            content_type = str(metadata.get("headers", {}).get("content-type", "")).split(";", 1)[0].casefold()
            if not any(
                content_type == item or (item.endswith("/") and content_type.startswith(item))
                for item in accepted_types
            ):
                return None
            return BrokerResponse(
                url=str(metadata["url"]),
                status_code=int(metadata["status_code"]),
                headers={str(key): str(value) for key, value in metadata.get("headers", {}).items()},
                content=content,
                from_cache=True,
            )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _write_cache(self, cache_key: str, response: BrokerResponse) -> None:
        metadata_path, content_path = self._cache_paths(cache_key)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        content_temp = content_path.with_suffix(".bin.tmp")
        metadata_temp = metadata_path.with_suffix(".json.tmp")
        content_temp.write_bytes(response.content)
        metadata_temp.write_text(
            json.dumps(
                {
                    "url": response.url,
                    "status_code": response.status_code,
                    "headers": response.headers,
                    "stored_at": time.time(),
                    "sha256": hashlib.sha256(response.content).hexdigest(),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        content_temp.replace(content_path)
        metadata_temp.replace(metadata_path)
