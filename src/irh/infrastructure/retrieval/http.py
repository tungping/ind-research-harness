"""Bounded HTTP and DNS primitives for the W2 retrieval boundary."""

from __future__ import annotations

import base64
import ipaddress
import json
import socket
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit, urlunsplit

import httpcore
import httpx

from irh.contracts.automation import SourceDefinition
from irh.contracts.retrieval import RetrievalPolicy
from irh.ports.retrieval import (
    DnsResolver,
    HttpResponse,
    TargetResolutionMode,
    ValidatedHttpTarget,
)


class RetrievalPolicyError(ValueError):
    """Raised when a URL or resolved address violates source policy."""


def _normalized_host(hostname: str) -> str:
    """Normalize a DNS name without accepting path/port ambiguity."""
    value = hostname.strip().lower().rstrip(".")
    if not value or any(character.isspace() for character in value):
        raise RetrievalPolicyError("hostname is empty or contains whitespace")
    try:
        return value.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise RetrievalPolicyError("hostname is not a valid IDNA name") from exc


def _is_loopback_host(hostname: str) -> bool:
    if hostname.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        return None


def _unsafe_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a stable reason for an address that must never be fetched."""
    if address.is_loopback:
        return "loopback_address"
    if address.is_private:
        return "private_address"
    if address.is_link_local:
        return "link_local_address"
    if address.is_multicast:
        return "multicast_address"
    if address.is_reserved:
        return "reserved_address"
    if address.is_unspecified:
        return "unspecified_address"
    if getattr(address, "is_site_local", False):
        return "site_local_address"

    networks: tuple[str, ...]
    if address.version == 4:
        networks = (
            "100.64.0.0/10",  # shared/CGN address space
            "169.254.169.254/32",  # cloud metadata endpoint
            "198.18.0.0/15",  # benchmarking networks
            "192.0.0.0/24",  # IETF protocol assignments
        )
    else:
        networks = ("::ffff:0:0/96",)
    if any(address in ipaddress.ip_network(network) for network in networks):
        return "reserved_or_metadata_address"
    return None


def _resolve_twice(
    resolver: DnsResolver,
    hostname: str,
    port: int,
    *,
    allow_loopback: bool = False,
) -> tuple[str, ...]:
    """Resolve twice and fail closed when answers change during one decision."""
    try:
        first = tuple(sorted(set(resolver.resolve(hostname, port))))
        second = tuple(sorted(set(resolver.resolve(hostname, port))))
    except (OSError, ValueError) as exc:
        raise RetrievalPolicyError(f"dns_resolution_failed:{hostname}") from exc
    if not first or first != second:
        raise RetrievalPolicyError(f"dns_rebinding_detected:{hostname}")
    normalized_addresses: list[str] = []
    for raw_address in first:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise RetrievalPolicyError(f"dns_returned_invalid_address:{hostname}") from exc
        reason = _unsafe_address(address)
        if reason == "loopback_address" and allow_loopback:
            normalized_addresses.append(str(address))
            continue
        if reason is not None:
            raise RetrievalPolicyError(f"dns_{reason}:{hostname}")
        normalized_addresses.append(str(address))
    return tuple(sorted(set(normalized_addresses)))


def _url_parts(url: str) -> tuple[SplitResult, str, int, bool]:
    if (
        not url
        or len(url) > 2048
        or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        raise RetrievalPolicyError("url is empty or contains whitespace/control characters")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise RetrievalPolicyError("url is malformed") from exc
    if parsed.scheme not in {"https", "http"}:
        raise RetrievalPolicyError("url must use https")
    if not parsed.hostname:
        raise RetrievalPolicyError("url must contain a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise RetrievalPolicyError("url must not contain userinfo")
    if "#" in url or parsed.fragment:
        raise RetrievalPolicyError("url must not contain a fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RetrievalPolicyError("url has an invalid port") from exc
    default_port = 443 if parsed.scheme == "https" else 80
    if port not in (None, default_port):
        raise RetrievalPolicyError("url must use the standard scheme port")
    hostname = _normalized_host(parsed.hostname)
    return parsed, hostname, port or default_port, parsed.scheme == "http"


def validate_source_target(
    url: str,
    source: SourceDefinition,
    *,
    resolver: DnsResolver,
    policy: RetrievalPolicy,
    initial_url: str | None = None,
    resolution_mode: TargetResolutionMode = "local_pinned",
) -> ValidatedHttpTarget:
    """Validate one URL and bind it to local or trusted-proxy name resolution."""
    if resolution_mode not in {"local_pinned", "proxy_hostname"}:
        raise RetrievalPolicyError("unsupported_target_resolution_mode")
    parsed, hostname, port, is_http = _url_parts(url)
    literal = _parse_ip_literal(hostname)
    allow_loopback_fixture = (
        source.allow_loopback_http_for_tests
        and policy.allow_insecure_loopback_http_for_tests
        and is_http
        and _is_loopback_host(hostname)
    )
    if initial_url is not None:
        initial_parts, initial_host, initial_port, _ = _url_parts(initial_url)
        if source.redirect_policy.value == "same_host" and hostname != initial_host:
            raise RetrievalPolicyError("redirect_host_escape")
        if source.redirect_policy.value == "same_origin":
            if (
                parsed.scheme != initial_parts.scheme
                or hostname != initial_host
                or port != initial_port
            ):
                raise RetrievalPolicyError("redirect_origin_escape")

    if is_http and not allow_loopback_fixture:
        raise RetrievalPolicyError("http_requires_explicit_loopback_fixture_policy")
    if literal is not None and not allow_loopback_fixture:
        raise RetrievalPolicyError("ip_literal_not_allowed")
    if hostname not in source.allowed_hosts:
        raise RetrievalPolicyError(f"host_not_allowlisted:{hostname}")

    if allow_loopback_fixture or resolution_mode == "local_pinned":
        # The exception is narrow: it still requires an actual loopback DNS
        # answer and never permits a public or private non-loopback address.
        answers = _resolve_twice(
            resolver,
            hostname,
            port,
            allow_loopback=allow_loopback_fixture,
        )
        if allow_loopback_fixture and not all(
            ipaddress.ip_address(answer).is_loopback for answer in answers
        ):
            raise RetrievalPolicyError("fixture_loopback_policy_requires_loopback_dns")
    else:
        # The configured trusted SOCKS5 proxy receives the hostname with
        # ATYP=DOMAIN and owns upstream DNS. No local answer is invented or
        # persisted for this route.
        answers = ()

    # Rebuild the URL with a normalized host and no fragment.  This is the
    # identity used for candidate deduplication and does not hide policy input.
    netloc = hostname
    if ":" in hostname:
        netloc = f"[{hostname}]"
    if port not in (443, 80):
        netloc = f"{netloc}:{port}"
    normalized_url = urlunsplit(
        (parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, "")
    )
    return ValidatedHttpTarget(
        url=normalized_url,
        scheme=parsed.scheme.lower(),
        hostname=hostname,
        port=port,
        addresses=answers,
        resolution_mode=resolution_mode,
    )


def validate_source_hostname_target(
    url: str,
    source: SourceDefinition,
    *,
    resolver: DnsResolver,
    policy: RetrievalPolicy,
    initial_url: str | None = None,
) -> ValidatedHttpTarget:
    """Validate official-site policy while delegating hostname DNS to SOCKS5."""
    return validate_source_target(
        url,
        source,
        resolver=resolver,
        policy=policy,
        initial_url=initial_url,
        resolution_mode="proxy_hostname",
    )


def validate_source_url(
    url: str,
    source: SourceDefinition,
    *,
    resolver: DnsResolver,
    policy: RetrievalPolicy,
    initial_url: str | None = None,
) -> str:
    """Compatibility wrapper returning only the normalized URL."""
    return validate_source_target(
        url,
        source,
        resolver=resolver,
        policy=policy,
        initial_url=initial_url,
    ).url


def canonicalize_url(url: str) -> str:
    """Canonicalize URL syntax after the caller has applied source policy."""
    parsed = urlsplit(url)
    if not parsed.hostname:
        return url
    hostname = _normalized_host(parsed.hostname)
    try:
        port = parsed.port
    except ValueError:
        return url
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))


class SystemDnsResolver:
    """Resolve every address family through the host resolver."""

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        results = socket.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
        return tuple(sorted({str(item[4][0]) for item in results}))


class FixtureDnsResolver:
    """Deterministic resolver for explicit offline fixture execution."""

    def __init__(self, answers: Mapping[str, tuple[str, ...] | list[str]] | None = None) -> None:
        self.answers = {
            _normalized_host(host): tuple(addresses) for host, addresses in (answers or {}).items()
        }
        self.calls: list[tuple[str, int]] = []

    @classmethod
    def from_json(cls, payload: Mapping[str, Any], allowed_hosts: list[str]) -> FixtureDnsResolver:
        raw_answers = payload.get("dns", {})
        if not isinstance(raw_answers, dict):
            raise ValueError("fixture dns must be an object")
        answers: dict[str, tuple[str, ...]] = {}
        for host in allowed_hosts:
            raw = raw_answers.get(host)
            if raw is None:
                raw = ["127.0.0.1"] if _is_loopback_host(host) else ["93.184.216.34"]
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
                raise ValueError(f"fixture dns answer for {host} must be a string list")
            answers[host] = tuple(raw)
        return cls(answers)

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        normalized = _normalized_host(hostname)
        self.calls.append((normalized, port))
        if normalized not in self.answers:
            raise OSError(f"fixture has no DNS answer for {normalized}")
        return self.answers[normalized]


class _HttpxResponse:
    """Adapt HTTPX's response to the intentionally small HttpResponse port."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self.status_code = response.status_code
        self.headers: Mapping[str, str] = response.headers
        self.url = str(response.url)

    def iter_bytes(self, chunk_size: int = 65_536) -> Iterator[bytes]:
        yield from self._response.iter_bytes(chunk_size=chunk_size)

    def close(self) -> None:
        self._response.close()


_VALIDATED_TARGET_EXTENSION = "irh_validated_http_target"


class _PinnedNetworkBackend(httpcore.NetworkBackend):
    """Connect only to the addresses authorized by one DNS policy decision."""

    def __init__(
        self,
        addresses: tuple[str, ...],
        *,
        backend: httpcore.NetworkBackend | None = None,
    ) -> None:
        normalized: list[str] = []
        for raw_address in addresses:
            try:
                normalized.append(str(ipaddress.ip_address(raw_address)))
            except ValueError as exc:
                raise ValueError("pinned network backend requires IP addresses") from exc
        self._addresses = tuple(dict.fromkeys(normalized))
        if not self._addresses:
            raise ValueError("pinned network backend requires at least one address")
        self._backend = backend or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        """Ignore hostname resolution and fail closed on an unexpected peer."""
        del host
        failures: list[BaseException] = []
        for address in self._addresses:
            try:
                stream = self._backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
                peer = stream.get_extra_info("server_addr")
                peer_address = peer[0] if isinstance(peer, tuple) and peer else None
                if not isinstance(peer_address, str):
                    stream.close()
                    raise httpcore.ConnectError("connected peer address is unavailable")
                try:
                    peer_ip = str(ipaddress.ip_address(peer_address))
                except ValueError:
                    stream.close()
                    raise httpcore.ConnectError("connected peer address is invalid") from None
                if peer_ip not in self._addresses:
                    stream.close()
                    raise httpcore.ConnectError("connected peer is outside validated DNS set")
                return stream
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                failures.append(exc)
        if failures:
            raise failures[-1]
        raise httpcore.ConnectError("no validated TCP address available")


class _PinnedHTTPTransport(httpx.HTTPTransport):
    """HTTPX transport with a connection pool bound to one validated target."""

    def __init__(self, target: ValidatedHttpTarget) -> None:
        super().__init__(
            verify=True,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=10,
                keepalive_expiry=5.0,
            ),
            retries=0,
        )
        original_pool = self._pool
        self._pool = httpcore.ConnectionPool(
            ssl_context=original_pool._ssl_context,
            proxy=None,
            max_connections=original_pool._max_connections,
            max_keepalive_connections=original_pool._max_keepalive_connections,
            keepalive_expiry=original_pool._keepalive_expiry,
            http1=original_pool._http1,
            http2=original_pool._http2,
            retries=original_pool._retries,
            local_address=original_pool._local_address,
            uds=None,
            network_backend=_PinnedNetworkBackend(target.addresses),
            socket_options=original_pool._socket_options,
        )
        original_pool.close()
        self._target = target

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.extensions["sni_hostname"] = self._target.hostname
        return super().handle_request(request)


class _DynamicPinnedTransport(httpx.BaseTransport):
    """Select a pinned pool for each immutable validated target."""

    def __init__(self) -> None:
        self._transports: dict[
            tuple[str, str, int, tuple[str, ...], TargetResolutionMode], _PinnedHTTPTransport
        ] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raw_target = request.extensions.get(_VALIDATED_TARGET_EXTENSION)
        if not isinstance(raw_target, ValidatedHttpTarget):
            raise RuntimeError("HTTP request is missing a validated target")
        transport = self._transports.get(raw_target.connection_key)
        if transport is None:
            transport = _PinnedHTTPTransport(raw_target)
            self._transports[raw_target.connection_key] = transport
        return transport.handle_request(request)

    def close(self) -> None:
        for transport in self._transports.values():
            transport.close()
        self._transports.clear()


class HttpxHttpPort:
    """HTTPX-backed streaming GET port; redirect following remains caller-owned."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        if client is not None:
            raise ValueError(
                "HttpxHttpPort does not accept custom clients; validated targets must control TCP"
            )
        self._owns_client = True
        # Do not inherit ambient proxy, credential, or netrc environment from
        # the host.  The transport itself binds every request to its validated
        # DNS answer set; a caller cannot inject a bypass client.
        self._client = httpx.Client(
            transport=_DynamicPinnedTransport(),
            follow_redirects=False,
            trust_env=False,
        )

    @contextmanager
    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> Iterator[HttpResponse]:
        request_headers = dict(headers or {})
        request_headers.setdefault("Host", target.host_header)
        request = self._client.build_request(
            "GET",
            target.url,
            headers=request_headers,
            timeout=httpx.Timeout(
                timeout_seconds,
                connect=timeout_seconds,
                read=timeout_seconds,
                write=timeout_seconds,
                pool=timeout_seconds,
            ),
        )
        request.extensions[_VALIDATED_TARGET_EXTENSION] = target
        response = self._client.send(request, stream=True, follow_redirects=False)
        try:
            yield _HttpxResponse(response)
        finally:
            response.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


@dataclass(frozen=True)
class FixtureResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    url: str


class _FixtureResponse:
    def __init__(self, response: FixtureResponse) -> None:
        self.status_code = response.status_code
        self.headers: Mapping[str, str] = response.headers
        self.url = response.url
        self._body = response.body
        self.closed = False

    def iter_bytes(self, chunk_size: int = 65_536) -> Iterator[bytes]:
        for offset in range(0, len(self._body), max(1, chunk_size)):
            yield self._body[offset : offset + max(1, chunk_size)]

    def close(self) -> None:
        self.closed = True


class FixtureHttpPort:
    """File-backed deterministic HTTP port for CLI probes and unit tests."""

    def __init__(self, responses: Mapping[str, list[FixtureResponse]]) -> None:
        self.responses = {url: list(items) for url, items in responses.items()}
        self.requested_urls: list[str] = []

    @classmethod
    def from_file(cls, path: Path) -> tuple[FixtureHttpPort, dict[str, Any]]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("responses"), dict):
            raise ValueError("HTTP fixture must contain a responses object")
        responses: dict[str, list[FixtureResponse]] = {}
        for raw_url, raw_value in payload["responses"].items():
            entries = raw_value if isinstance(raw_value, list) else [raw_value]
            parsed_entries: list[FixtureResponse] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f"fixture response for {raw_url} must be an object")
                raw_body = entry.get("body", "")
                if "body_base64" in entry:
                    raw_body = base64.b64decode(str(entry["body_base64"]))
                elif not isinstance(raw_body, str):
                    raise ValueError(f"fixture body for {raw_url} must be text or base64")
                body = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")
                raw_headers = entry.get("headers", {})
                if not isinstance(raw_headers, dict):
                    raise ValueError(f"fixture headers for {raw_url} must be an object")
                parsed_entries.append(
                    FixtureResponse(
                        status_code=int(entry.get("status_code", 200)),
                        headers={str(k): str(v) for k, v in raw_headers.items()},
                        body=body,
                        url=str(entry.get("url", raw_url)),
                    )
                )
            responses[str(raw_url)] = parsed_entries
        return cls(responses), payload

    @contextmanager
    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> Iterator[HttpResponse]:
        del headers, timeout_seconds
        url = target.url
        self.requested_urls.append(url)
        queue = self.responses.get(url)
        if not queue:
            raise httpx.ConnectError(f"fixture route not found: {url}")
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        fixture_response = _FixtureResponse(response)
        try:
            yield fixture_response
        finally:
            fixture_response.close()

    def close(self) -> None:
        return None
