"""Small HTTP/1.1 GET adapter over the PXY2 SOCKS5 TLS transport."""

from __future__ import annotations

import http.client
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from urllib.parse import urlsplit

from irh.contracts.network_profile import NetworkProfile
from irh.infrastructure.retrieval.socks5 import Socks5Transport
from irh.ports.proxy import ProxyTransportError
from irh.ports.retrieval import HttpResponse, ValidatedHttpTarget


class _Socks5HttpResponse:
    def __init__(self, response: http.client.HTTPResponse, target: ValidatedHttpTarget) -> None:
        self._response = response
        self.status_code = response.status
        self.headers: Mapping[str, str] = {
            str(name): str(value) for name, value in response.getheaders()
        }
        self.url = target.url

    def iter_bytes(self, chunk_size: int = 65_536) -> Iterator[bytes]:
        size = max(1, chunk_size)
        while True:
            chunk = self._response.read(size)
            if not chunk:
                return
            yield chunk

    def close(self) -> None:
        self._response.close()


class Socks5HttpPort:
    """Issue one origin-form GET over a verified SOCKS5 TLS session."""

    def __init__(
        self,
        profile: NetworkProfile,
        *,
        transport: Socks5Transport | None = None,
    ) -> None:
        self._transport = transport or Socks5Transport(profile)
        self.proxy_peer: tuple[str, int] | None = None
        self.socks_atyp: int | None = None
        self.socks_destination_ip: str | None = None
        self.socks_destination_host: str | None = None
        self.tls_sni: str | None = None
        self.tls_host: str | None = None
        self.certificate_hostname: str | None = None

    @contextmanager
    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> Iterator[HttpResponse]:
        parsed = urlsplit(target.url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        request_headers = {"Host": target.host_header, "Connection": "close"}
        for name, value in (headers or {}).items():
            if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                raise ProxyTransportError(
                    "proxy_protocol_error", "HTTP header contains control characters"
                )
            if name.casefold() != "host":
                request_headers[name] = value

        try:
            with self._transport.open_tls(target) as session:
                self.proxy_peer = session.handshake.proxy_peer
                self.socks_atyp = session.handshake.socks_atyp
                self.socks_destination_ip = session.handshake.destination_ip
                self.socks_destination_host = session.handshake.destination_host
                self.tls_sni = session.tls_binding.sni
                self.tls_host = session.tls_binding.http_host
                self.certificate_hostname = session.tls_binding.certificate_hostname
                session.socket.settimeout(timeout_seconds)
                lines = [f"GET {path} HTTP/1.1"]
                lines.extend(f"{name}: {value}" for name, value in request_headers.items())
                session.socket.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
                response = http.client.HTTPResponse(session.socket)
                response.begin()
                adapted = _Socks5HttpResponse(response, target)
                try:
                    yield adapted
                finally:
                    adapted.close()
        except ProxyTransportError:
            raise
        except (http.client.HTTPException, OSError, TimeoutError) as exc:
            raise ProxyTransportError("proxy_protocol_error", "HTTP exchange failed") from exc

    def close(self) -> None:
        return None
