"""Narrow ports used by the W2 retrieval application service."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Literal, Protocol

TargetResolutionMode = Literal["local_pinned", "proxy_hostname"]


@dataclass(frozen=True)
class ValidatedHttpTarget:
    """One URL plus the route-specific target resolution authorization."""

    url: str
    scheme: str
    hostname: str
    port: int
    addresses: tuple[str, ...]
    resolution_mode: TargetResolutionMode = "local_pinned"

    @property
    def host_header(self) -> str:
        """Return the original hostname for HTTP Host and TLS identity."""
        host = f"[{self.hostname}]" if ":" in self.hostname else self.hostname
        default_port = 443 if self.scheme == "https" else 80
        return host if self.port == default_port else f"{host}:{self.port}"

    @property
    def connection_key(self) -> tuple[str, str, int, tuple[str, ...], TargetResolutionMode]:
        """Return the immutable pool key, including the route authorization."""
        return self.scheme, self.hostname, self.port, self.addresses, self.resolution_mode


class HttpResponse(Protocol):
    """The bounded portion of an HTTP response the retriever may inspect."""

    status_code: int
    headers: Mapping[str, str]
    url: str

    def iter_bytes(self, chunk_size: int = 65_536) -> Iterator[bytes]:
        """Yield response body chunks without exposing an unbounded read API."""

    def close(self) -> None:
        """Release the underlying response/connection."""


class HttpPort(Protocol):
    """Streaming HTTP GET port with redirects handled by the caller."""

    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> AbstractContextManager[HttpResponse]:
        """Open one GET response; the caller validates every redirect hop."""

    def close(self) -> None:
        """Release client resources."""


class DnsResolver(Protocol):
    """Resolve a hostname to all candidate addresses for SSRF checks."""

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        """Return a deterministic, de-duplicated set of textual IP addresses."""
