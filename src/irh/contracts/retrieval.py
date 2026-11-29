"""Public contracts for the W2 retrieval boundary."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from irh.contracts.automation import (
    FetchAttempt,
    FetchResultClass,
    SourceCursor,
    _utc_timestamp,
)
from irh.infrastructure.artifacts.store import ArtifactRecord

_CONTACT_URL_RE = re.compile(r"\b[A-Z][A-Z0-9+.-]*://[^\s()<>]+", re.IGNORECASE)
_CONTACT_EMAIL_RE = re.compile(
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+",
    re.IGNORECASE,
)


def validate_contact_user_agent(value: str) -> str:
    """Require a bounded User-Agent to carry a public contact URL or email."""
    normalized = value.strip()
    if not normalized:
        raise ValueError("user-agent must be non-empty")

    url_spans: list[tuple[int, int]] = []
    for match in _CONTACT_URL_RE.finditer(normalized):
        url_spans.append(match.span())
        contact_url = match.group(0).rstrip(".,;:")
        try:
            parsed = urlsplit(contact_url)
            hostname = (parsed.hostname or "").lower().rstrip(".")
            try:
                address = ipaddress.ip_address(hostname)
            except ValueError:
                address_is_public = True
            else:
                address_is_public = not (
                    address.is_private
                    or address.is_loopback
                    or address.is_link_local
                    or address.is_reserved
                    or address.is_multicast
                )
        except ValueError:
            continue
        if (
            parsed.scheme.lower() == "https"
            and hostname
            and "." in hostname
            and address_is_public
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
        ):
            return normalized

    # Do not let an email-shaped substring inside an invalid URL containing
    # URL userinfo bypass URL checks.
    masked = list(normalized)
    for start, end in url_spans:
        masked[start:end] = " " * (end - start)
    for match in _CONTACT_EMAIL_RE.finditer("".join(masked)):
        domain = match.group(0).rsplit("@", 1)[-1].lower().rstrip(".")
        try:
            address = ipaddress.ip_address(domain)
        except ValueError:
            address_is_public = True
        else:
            address_is_public = not (
                address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_reserved
                or address.is_multicast
            )
        if domain and domain != "localhost" and address_is_public:
            return normalized

    raise ValueError("user-agent must include a public HTTPS contact URL or email")


class RetrievalContract(BaseModel):
    """Strict configuration shared by W2 retrieval result models."""

    model_config = ConfigDict(extra="forbid")


class RetrievalPolicy(RetrievalContract):
    """Bounded request policy for one probe operation.

    ``allow_insecure_loopback_http_for_tests`` is deliberately false by
    default and only has an effect together with the source's persisted
    test-only flag.  It is never inferred from the workspace mode.
    """

    request_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    max_redirects: int = Field(default=5, ge=0, le=20)
    max_requests_per_probe: int = Field(default=8, ge=1, le=100)
    max_candidates_per_probe: int = Field(default=256, ge=1, le=10_000)
    max_dns_resolutions_per_probe: int = Field(default=1_024, ge=1, le=20_000)
    max_robots_bytes: int = Field(default=256_000, gt=0, le=2_000_000)
    max_response_header_value_length: int = Field(default=512, ge=1, le=8_192)
    robots_cache_ttl_seconds: int = Field(default=86_400, ge=0, le=604_800)
    per_host_interval_seconds: float = Field(default=0.0, ge=0, le=3600)
    retry_after_default_seconds: int = Field(default=60, ge=1, le=86_400)
    max_retry_after_seconds: int = Field(default=86_400, ge=1, le=86_400)
    user_agent: str = Field(default="irh/0.2", min_length=1, max_length=128)
    allow_insecure_loopback_http_for_tests: bool = False


class RetrievedCandidate(RetrievalContract):
    """A safe, validated follow-up URL emitted by a source adapter."""

    url: str = Field(min_length=1, max_length=2048)
    canonical_url: str = Field(min_length=1, max_length=2048)
    title: str | None = Field(default=None, max_length=512)
    locator: str | None = Field(default=None, max_length=512)


class RobotsSnapshot(RetrievalContract):
    """Durable, bounded robots policy metadata for one source host."""

    source_id: str = Field(min_length=1)
    artifact_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    fetched_at: str
    etag: str | None = Field(default=None, max_length=512)
    last_modified: str | None = Field(default=None, max_length=512)
    allowed: bool
    crawl_delay_seconds: float | None = Field(default=None, ge=0, le=86_400)
    request_rate_requests: int | None = Field(default=None, gt=0, le=1_000_000)
    request_rate_seconds: int | None = Field(default=None, gt=0, le=86_400)
    parser_version: str = Field(default="urllib.robotparser", min_length=1, max_length=128)

    _validate_fetched_at = field_validator("fetched_at")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_request_rate_pair(self) -> RobotsSnapshot:
        if (self.request_rate_requests is None) != (self.request_rate_seconds is None):
            raise ValueError("robots request rate requires both requests and seconds")
        return self


class RetrievalResult(RetrievalContract):
    """Bounded result of one source probe, including its durable summaries."""

    source_id: str = Field(min_length=1)
    result_class: FetchResultClass
    attempt: FetchAttempt
    cursor: SourceCursor
    artifact: ArtifactRecord | None = None
    robots_snapshot: RobotsSnapshot | None = None
    candidates: list[RetrievedCandidate] = Field(default_factory=list)
    request_count: int = Field(default=0, ge=0)
    requested_urls: list[str] = Field(default_factory=list)
    dns_call_count: int = Field(default=0, ge=0)
    discovered_candidate_count: int = Field(default=0, ge=0)
    accepted_candidate_count: int = Field(default=0, ge=0)
    rejected_candidate_count: int = Field(default=0, ge=0)
    candidate_rejection_codes: list[str] = Field(default_factory=list, max_length=64)
    candidate_truncated: bool = False
    adapter: str = Field(default="", max_length=128)
    robots_allowed: bool = False
    error_code: str | None = Field(default=None, max_length=128)
    run_record_id: str | None = Field(default=None, min_length=1)
