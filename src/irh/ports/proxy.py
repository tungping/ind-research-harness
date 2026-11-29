"""Ports and durable metadata for the explicit proxy transport boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ProxyErrorCode = Literal[
    "proxy_config_invalid",
    "proxy_endpoint_dns_rejected",
    "proxy_connect_refused",
    "proxy_connect_timeout",
    "proxy_auth_required",
    "proxy_auth_failed",
    "proxy_auth_unavailable",
    "proxy_tls_failed",
    "proxy_protocol_error",
    "proxy_tunnel_target_rejected",
    "proxy_remote_dns_forbidden",
    "proxy_target_binding_unverified",
]

PROXY_INCIDENT_CODES: frozenset[str] = frozenset(
    {
        "proxy_config_invalid",
        "proxy_endpoint_dns_rejected",
        "proxy_connect_refused",
        "proxy_connect_timeout",
        "proxy_auth_required",
        "proxy_auth_failed",
        "proxy_auth_unavailable",
        "proxy_tls_failed",
        "proxy_protocol_error",
        "proxy_tunnel_target_rejected",
        "proxy_remote_dns_forbidden",
        "proxy_target_binding_unverified",
    }
)


class ProxyTransportError(OSError):
    """Stable, secret-free failure from the explicit SOCKS5 boundary."""

    def __init__(self, code: ProxyErrorCode, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Socks5Handshake:
    """What the client can prove about one local SOCKS5 handshake."""

    proxy_peer: tuple[str, int]
    socks_atyp: Literal[1, 3, 4]
    destination_ip: str | None
    destination_port: int
    validated_addresses: tuple[str, ...]
    destination_host: str | None = None


@dataclass(frozen=True)
class TlsBinding:
    """Target identity carried through the tunneled TLS connection."""

    sni: str
    http_host: str
    certificate_hostname: str
