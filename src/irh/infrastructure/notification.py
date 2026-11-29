"""Secure, provider-neutral webhook transport primitives for W5."""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

from irh.infrastructure.retrieval.http import (
    RetrievalPolicyError,
    _normalized_host,
    _PinnedHTTPTransport,
    _resolve_twice,
)
from irh.ports.notification import WebhookResponse
from irh.ports.retrieval import DnsResolver, ValidatedHttpTarget


class WebhookPolicyError(ValueError):
    """Raised when a webhook target violates the explicit delivery policy."""


class WebhookUnknownAcceptanceError(RuntimeError):
    """Raised when a webhook request may have reached the endpoint."""


@dataclass(frozen=True)
class WebhookEndpoint:
    """An HTTPS endpoint plus its explicit host allowlist."""

    url: str
    allowed_hosts: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.url:
            raise ValueError("webhook URL must not be empty")
        if not self.allowed_hosts:
            raise ValueError("webhook host allowlist must not be empty")


def validate_webhook_target(
    endpoint: WebhookEndpoint,
    *,
    resolver: DnsResolver,
) -> ValidatedHttpTarget:
    """Validate HTTPS, host allowlist, and stable public DNS before POST."""
    url = endpoint.url
    if (
        not url
        or len(url) > 2048
        or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        raise WebhookPolicyError("webhook URL is empty or contains whitespace/control characters")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise WebhookPolicyError("webhook URL is malformed") from exc
    if parsed.scheme.lower() != "https":
        raise WebhookPolicyError("webhook URL must use https")
    if not parsed.hostname:
        raise WebhookPolicyError("webhook URL must contain a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise WebhookPolicyError("webhook URL must not contain userinfo")
    if parsed.fragment or "#" in url:
        raise WebhookPolicyError("webhook URL must not contain a fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise WebhookPolicyError("webhook URL has an invalid port") from exc
    if port not in (None, 443):
        raise WebhookPolicyError("webhook URL must use the standard https port")
    try:
        hostname = _normalized_host(parsed.hostname)
    except RetrievalPolicyError as exc:
        raise WebhookPolicyError(str(exc)) from exc
    try:
        allowlisted = {_normalized_host(host) for host in endpoint.allowed_hosts}
    except RetrievalPolicyError as exc:
        raise WebhookPolicyError(f"webhook allowlist is invalid: {exc}") from exc
    if hostname not in allowlisted:
        raise WebhookPolicyError("webhook host is not allowlisted")
    try:
        addresses = _resolve_twice(resolver, hostname, 443)
    except RetrievalPolicyError as exc:
        raise WebhookPolicyError(str(exc)) from exc
    if any(ipaddress.ip_address(address).is_private for address in addresses):
        raise WebhookPolicyError("webhook DNS resolved to a private address")
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    normalized_url = urlunsplit(("https", netloc, parsed.path or "/", parsed.query, ""))
    return ValidatedHttpTarget(
        url=normalized_url,
        scheme="https",
        hostname=hostname,
        port=443,
        addresses=addresses,
    )


class HttpxWebhookPort:
    """POST using the already pinned DNS target and never follow redirects."""

    def post(
        self,
        target: ValidatedHttpTarget,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> WebhookResponse:
        if target.scheme != "https" or target.port != 443:
            raise WebhookPolicyError("webhook transport requires standard HTTPS")
        client = httpx.Client(
            transport=_PinnedHTTPTransport(target),
            follow_redirects=False,
            trust_env=False,
        )
        try:
            request = client.build_request(
                "POST",
                target.url,
                content=body,
                headers=dict(headers),
                timeout=httpx.Timeout(
                    timeout_seconds,
                    connect=timeout_seconds,
                    read=timeout_seconds,
                    write=timeout_seconds,
                    pool=timeout_seconds,
                ),
            )
            response = client.send(request, stream=True, follow_redirects=False)
            try:
                return WebhookResponse(
                    status_code=response.status_code,
                    headers=dict(response.headers),
                    url=str(response.url),
                )
            finally:
                response.close()
        finally:
            client.close()


@dataclass(frozen=True)
class FixtureWebhookResult:
    """One deterministic fixture response or injected transport failure."""

    response: WebhookResponse | None = None
    error: BaseException | None = None


class FixtureWebhookPort:
    """Offline webhook port with explicit response/error sequencing."""

    def __init__(self, results: Sequence[FixtureWebhookResult]) -> None:
        self.results = list(results)
        self.calls: list[tuple[ValidatedHttpTarget, bytes, dict[str, str]]] = []

    def post(
        self,
        target: ValidatedHttpTarget,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> WebhookResponse:
        del timeout_seconds
        self.calls.append((target, body, dict(headers)))
        if not self.results:
            raise httpx.ConnectError("fixture webhook response queue is empty")
        result = self.results.pop(0)
        if result.error is not None:
            raise result.error
        if result.response is None:
            raise httpx.ConnectError("fixture webhook result has no response")
        return result.response
