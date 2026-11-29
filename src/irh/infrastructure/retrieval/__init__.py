"""W2 retrieval infrastructure: HTTP, DNS, robots and source adapters."""

from irh.infrastructure.retrieval.http import (
    FixtureDnsResolver,
    FixtureHttpPort,
    HttpxHttpPort,
    SystemDnsResolver,
    canonicalize_url,
    validate_source_target,
    validate_source_url,
)
from irh.infrastructure.retrieval.socks5 import (
    Socks5TlsSession,
    Socks5Transport,
    Socks5Tunnel,
)
from irh.infrastructure.retrieval.socks5_http import Socks5HttpPort

__all__ = [
    "FixtureDnsResolver",
    "FixtureHttpPort",
    "HttpxHttpPort",
    "SystemDnsResolver",
    "canonicalize_url",
    "validate_source_target",
    "validate_source_url",
    "Socks5TlsSession",
    "Socks5Transport",
    "Socks5Tunnel",
    "Socks5HttpPort",
]
