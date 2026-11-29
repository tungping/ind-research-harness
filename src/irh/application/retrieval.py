"""Safe, bounded source retrieval for MVP v0.2 W2."""

from __future__ import annotations

import hashlib
import json
import math
import time
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from sqlalchemy import select

from irh.application.automation_service import AutomationStateService
from irh.application.failure_attribution import append_failure_signal
from irh.application.recovery import RecoveryCoordinator
from irh.application.workspace import load_workspace_config
from irh.contracts.automation import (
    AutomationSchedule,
    BreakerState,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    HttpSummary,
    RecoveryPolicy,
    RobotsPolicy,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    TriggerSource,
)
from irh.contracts.retrieval import (
    RetrievalPolicy,
    RetrievalResult,
    RetrievedCandidate,
    RobotsSnapshot,
)
from irh.domain.common import IdFactory
from irh.infrastructure.artifacts.store import ArtifactRecord, ArtifactStore
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import RunModel, RunRecordModel
from irh.infrastructure.retrieval.adapters import (
    AdapterError,
    ParsedLink,
    adapter_for,
    content_type_allowed,
    normalize_content_type,
)
from irh.infrastructure.retrieval.http import (
    RetrievalPolicyError,
    SystemDnsResolver,
    canonicalize_url,
    validate_source_target,
)
from irh.infrastructure.retrieval.robots import RobotsDecision, parse_robots
from irh.ports.automation import AutomationConflictError
from irh.ports.clock import Clock, SystemClock
from irh.ports.proxy import ProxyTransportError
from irh.ports.retrieval import DnsResolver, HttpPort, ValidatedHttpTarget

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
TargetValidator = Callable[..., ValidatedHttpTarget]


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _record_payload(record: RunRecordModel) -> dict[str, object]:
    try:
        payload = json.loads(record.payload_json)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _retrieval_recovery_matches_failure(
    failure: RunRecordModel, failure_payload: dict[str, object], recovery_payload: dict[str, object]
) -> bool:
    source_id = failure_payload.get("source_id")
    failure_finished_at = _parse_utc_timestamp(failure_payload.get("finished_at"))
    recovery_started_at = _parse_utc_timestamp(recovery_payload.get("started_at"))
    return (
        recovery_payload.get("recovered_from_record_id") == failure.record_id
        and isinstance(source_id, str)
        and bool(source_id.strip())
        and recovery_payload.get("source_id") == source_id
        and failure_finished_at is not None
        and recovery_started_at is not None
        and failure_finished_at <= recovery_started_at
    )


class RetrievalError(Exception):
    """Base error for controlled retrieval outcomes."""


class RetrievalTransportError(RetrievalError):
    """A transport or timeout failure that is retryable."""


@dataclass(frozen=True)
class _ResponseCapture:
    status_code: int | None
    final_url: str | None
    headers: dict[str, str]
    body: bytes | None
    content_length: int | None
    redirect_count: int
    truncated: bool = False


@dataclass
class _RequestTracker:
    policy: RetrievalPolicy
    clock: Clock
    sleeper: Callable[[float], None]
    requested_urls: list[str]
    _last_request_at: dict[str, datetime]
    source_interval_seconds: float
    robots_interval_seconds: float
    dns_call_count: int

    @classmethod
    def create(
        cls,
        policy: RetrievalPolicy,
        clock: Clock,
        sleeper: Callable[[float], None],
        source_interval_seconds: float = 0.0,
    ) -> _RequestTracker:
        return cls(policy, clock, sleeper, [], {}, source_interval_seconds, 0.0, 0)

    @property
    def minimum_interval_seconds(self) -> float:
        return max(
            self.policy.per_host_interval_seconds,
            self.source_interval_seconds,
            self.robots_interval_seconds,
        )

    def set_robots_limits(
        self,
        *,
        crawl_delay_seconds: float | None,
        request_rate_requests: int | None,
        request_rate_seconds: int | None,
    ) -> None:
        intervals = [self.policy.per_host_interval_seconds]
        if crawl_delay_seconds is not None:
            intervals.append(crawl_delay_seconds)
        if request_rate_requests is not None and request_rate_seconds is not None:
            intervals.append(request_rate_seconds / request_rate_requests)
        self.robots_interval_seconds = max(intervals)

    def prepare_request(self, url: str) -> None:
        if len(self.requested_urls) >= self.policy.max_requests_per_probe:
            raise RetrievalError("request_budget_exceeded")
        hostname = urlsplit(url).hostname or ""
        previous = self._last_request_at.get(hostname.lower().rstrip("."))
        if previous is not None and self.minimum_interval_seconds > 0:
            elapsed = (self.clock.now() - previous).total_seconds()
            wait_seconds = self.minimum_interval_seconds - elapsed
            if wait_seconds > 0:
                self.sleeper(wait_seconds)

    def next_eligible_at(self, url: str) -> str | None:
        hostname = urlsplit(url).hostname or ""
        previous = self._last_request_at.get(hostname.lower().rstrip("."))
        if previous is None or self.minimum_interval_seconds <= 0:
            return None
        return (previous + timedelta(seconds=self.minimum_interval_seconds)).isoformat(
            timespec="seconds"
        )

    def mark_request(self, url: str) -> None:
        hostname = urlsplit(url).hostname or ""
        self.requested_urls.append(url)
        self._last_request_at[hostname.lower().rstrip(".")] = self.clock.now()

    def before_request(self, url: str) -> None:
        """Compatibility seam for callers that do not use persistent quotas."""
        self.prepare_request(url)
        self.mark_request(url)


class _BoundedDnsResolver:
    """Expose resolver work as a bounded, observable per-probe budget."""

    def __init__(self, resolver: DnsResolver, tracker: _RequestTracker) -> None:
        self._resolver = resolver
        self._tracker = tracker

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        if self._tracker.dns_call_count >= self._tracker.policy.max_dns_resolutions_per_probe:
            raise RetrievalError("dns_resolution_budget_exceeded")
        self._tracker.dns_call_count += 1
        return self._resolver.resolve(hostname, port)


def _canonical_now(clock: Clock) -> str:
    return clock.now().astimezone(UTC).isoformat(timespec="seconds")


def _plus_seconds(clock: Clock, seconds: int | float) -> str:
    return (clock.now().astimezone(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def _integer_header(
    headers: Mapping[str, str],
    name: str,
    *,
    max_value_length: int,
    max_value: int | None = None,
) -> int | None:
    value = _header(headers, name)
    if value is None:
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > max_value_length:
        return None
    try:
        parsed = int(stripped)
    except (ValueError, OverflowError):
        return None
    if parsed < 0 or (max_value is not None and parsed > max_value):
        return None
    return parsed


def _retry_after_seconds(
    headers: Mapping[str, str],
    *,
    now: datetime,
    max_value_length: int,
    max_seconds: int,
) -> int | None:
    value = _header(headers, "Retry-After")
    if value is None:
        return None
    if len(value) > max_value_length:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        parsed_seconds = int(stripped)
    except (ValueError, OverflowError):
        pass
    else:
        return parsed_seconds if 0 <= parsed_seconds <= max_seconds else None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    seconds = max(0, math.ceil((parsed.astimezone(UTC) - now.astimezone(UTC)).total_seconds()))
    return seconds if seconds <= max_seconds else None


def _bounded_response_headers(
    headers: Mapping[str, str], *, max_value_length: int
) -> dict[str, str]:
    """Reject every oversized response header before selected values are parsed."""
    bounded: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        key = str(raw_key)
        value = str(raw_value)
        if len(key) > 128 or len(value) > max_value_length:
            raise RetrievalPolicyError("response_header_too_long")
        bounded[key] = value
    return bounded


def _bounded_response_body(
    chunks: list[bytes],
    *,
    content_encoding: str | None,
    max_bytes: int,
) -> tuple[bytes | None, bool, int]:
    """Decode a supported response encoding while enforcing decoded size."""
    encoding = (content_encoding or "").strip().casefold()
    if encoding in {"", "identity"}:
        body = b"".join(chunks)
        return (None, True, len(body)) if len(body) > max_bytes else (body, False, len(body))
    if encoding != "gzip":
        raise RetrievalPolicyError("unsupported_content_encoding")

    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    decoded_parts: list[bytes] = []
    decoded_size = 0
    for chunk in chunks:
        try:
            decoded = decoder.decompress(chunk, max_bytes - decoded_size + 1)
        except zlib.error as exc:
            raise RetrievalPolicyError("invalid_content_encoding") from exc
        decoded_size += len(decoded)
        if decoded_size > max_bytes or decoder.unconsumed_tail:
            return None, True, decoded_size
        decoded_parts.append(decoded)
    try:
        tail = decoder.flush(max_bytes - decoded_size + 1)
    except zlib.error as exc:
        raise RetrievalPolicyError("invalid_content_encoding") from exc
    decoded_size += len(tail)
    if decoded_size > max_bytes or not decoder.eof:
        return None, True, decoded_size
    decoded_parts.append(tail)
    return b"".join(decoded_parts), False, decoded_size


def _stable_unique_links(links: list[ParsedLink]) -> list[ParsedLink]:
    """Deduplicate syntactic URL identities while preserving adapter order."""
    seen: set[str] = set()
    unique: list[ParsedLink] = []
    for link in links:
        identity = canonicalize_url(link.url)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(link)
    return unique


def _candidate_from_link(
    link: ParsedLink,
    *,
    source: SourceDefinition,
    resolver: DnsResolver,
    policy: RetrievalPolicy,
    target_validator: TargetValidator = validate_source_target,
) -> RetrievedCandidate:
    try:
        parsed = urlsplit(link.url)
    except ValueError as exc:
        raise RetrievalPolicyError("url is malformed") from exc
    candidate_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    target = target_validator(
        candidate_url,
        source,
        resolver=resolver,
        policy=policy,
    )
    safe_url = target.url
    return RetrievedCandidate(
        url=safe_url,
        canonical_url=canonicalize_url(safe_url),
        title=link.title,
        locator=link.locator,
    )


class SourceRetriever:
    """Execute one bounded source probe against injected HTTP/DNS/state ports."""

    def __init__(
        self,
        source: SourceDefinition,
        *,
        http_port: HttpPort,
        artifact_store: ArtifactStore | None = None,
        state_service: AutomationStateService | None = None,
        resolver: DnsResolver | None = None,
        policy: RetrievalPolicy | None = None,
        clock: Clock | None = None,
        sleeper: Callable[[float], None] | None = None,
        recovery_policy: RecoveryPolicy | None = None,
        target_validator: TargetValidator | None = None,
        robots_allow_missing_404: bool = False,
        robots_retry_on_5xx: bool = False,
    ) -> None:
        self.source = SourceDefinition.model_validate(source)
        self.http_port = http_port
        self.artifact_store = artifact_store
        self.state_service = state_service
        self.resolver = resolver or SystemDnsResolver()
        self.policy = policy or RetrievalPolicy()
        self.clock = clock or SystemClock()
        self.sleeper = sleeper or time.sleep
        self.recovery_policy = recovery_policy or RecoveryPolicy()
        self.target_validator = target_validator or validate_source_target
        self.robots_allow_missing_404 = robots_allow_missing_404
        self.robots_retry_on_5xx = robots_retry_on_5xx

    def probe(
        self,
        *,
        probe_id: str | None = None,
        run_id: str | None = None,
        task: FetchTask | None = None,
        collect_candidates: bool = True,
    ) -> RetrievalResult:
        """Fetch robots and one seed response, optionally collecting candidates."""
        started_at = _canonical_now(self.clock)
        tracker = _RequestTracker.create(
            self.policy,
            self.clock,
            self.sleeper,
            source_interval_seconds=self.source.minimum_request_interval_seconds,
        )
        bounded_resolver = _BoundedDnsResolver(self.resolver, tracker)
        cursor = self._load_cursor()
        task = task or self._prepare_probe_state(
            probe_id or IdFactory.make_id(seed=None), started_at
        )
        response: _ResponseCapture | None = None
        artifact: ArtifactRecord | None = None
        robots_snapshot: RobotsSnapshot | None = None
        candidates: list[RetrievedCandidate] = []
        robots_allowed = False
        adapter_name = ""
        error_code: str | None = None
        result_class = FetchResultClass.REJECTED
        retry_after_seconds: int | None = None
        final_headers: dict[str, str] = {}
        response_content_hash: str | None = None
        discovered_candidate_count = 0
        accepted_candidate_count = 0
        rejected_candidate_count = 0
        candidate_truncated = False
        candidate_rejection_codes: list[str] = []

        try:
            if not self.source.enabled:
                raise RetrievalError("source_paused")
            if self.state_service is not None:
                persisted_source = self.state_service.repository.get_source(self.source.source_id)
                if persisted_source is None:
                    raise RetrievalError(f"source_not_found:{self.source.source_id}")
                if not persisted_source.enabled:
                    raise RetrievalError("source_paused")
            current_time = self.clock.now().astimezone(UTC)
            if cursor.breaker_state is BreakerState.OPEN:
                if cursor.breaker_open_until is None or (
                    datetime.fromisoformat(cursor.breaker_open_until) > current_time
                ):
                    raise RetrievalError("source_breaker_open")
                if self.state_service is not None:
                    claimed = self.state_service.repository.claim_breaker_probe(
                        self.source.source_id,
                        now=_canonical_now(self.clock),
                        probe_lease_seconds=self.recovery_policy.breaker_probe_timeout_seconds,
                    )
                    if claimed is None:
                        raise RetrievalError("source_breaker_probe_unavailable")
                    cursor = claimed
            elif cursor.breaker_state is BreakerState.HALF_OPEN:
                probe_until = cursor.breaker_probe_until
                if probe_until is None or datetime.fromisoformat(probe_until) > current_time:
                    raise RetrievalError("source_breaker_probe_unavailable")
                if self.state_service is None:
                    raise RetrievalError("source_breaker_probe_unavailable")
                self.state_service.repository.recover_stale_breakers(
                    now=_canonical_now(self.clock),
                    reopen_seconds=self.recovery_policy.breaker_open_seconds,
                )
                claimed = self.state_service.repository.claim_breaker_probe(
                    self.source.source_id,
                    now=_canonical_now(self.clock),
                    probe_lease_seconds=self.recovery_policy.breaker_probe_timeout_seconds,
                )
                if claimed is None:
                    raise RetrievalError("source_breaker_probe_unavailable")
                cursor = claimed
            safe_seed = self.target_validator(
                self.source.seed_url,
                self.source,
                resolver=bounded_resolver,
                policy=self.policy,
            ).url
            robots_allowed, robots_response, robots_snapshot, robots_failure_code = (
                self._check_robots(safe_seed, tracker, resolver=bounded_resolver)
            )
            response = robots_response
            if not robots_allowed:
                if robots_response is not None:
                    final_headers = robots_response.headers
                    retry_after_seconds = _retry_after_seconds(
                        robots_response.headers,
                        now=self.clock.now(),
                        max_value_length=self.policy.max_response_header_value_length,
                        max_seconds=self.policy.max_retry_after_seconds,
                    )
                if robots_failure_code and robots_failure_code.startswith("robots_http_"):
                    result_class = FetchResultClass.RETRYABLE
                    if retry_after_seconds is None:
                        retry_after_seconds = self.policy.retry_after_default_seconds
                    raise RetrievalTransportError(robots_failure_code)
                raise RetrievalError(robots_failure_code or "robots_denied_or_unavailable")

            response = None
            request_headers: dict[str, str] = {"User-Agent": self.policy.user_agent}
            if cursor.etag:
                request_headers["If-None-Match"] = cursor.etag
            if cursor.last_modified:
                request_headers["If-Modified-Since"] = cursor.last_modified
            response = self._request_chain(
                safe_seed,
                tracker,
                headers=request_headers,
                max_bytes=self.source.max_response_bytes,
                resolver=bounded_resolver,
            )
            status_code = response.status_code
            if status_code is None:
                raise RetrievalError("response_status_missing")
            final_headers = response.headers
            retry_after_seconds = _retry_after_seconds(
                response.headers,
                now=self.clock.now(),
                max_value_length=self.policy.max_response_header_value_length,
                max_seconds=self.policy.max_retry_after_seconds,
            )
            if status_code == 304:
                result_class = FetchResultClass.NO_CHANGE
            elif status_code in {408, 425, 429}:
                result_class = FetchResultClass.RETRYABLE
                if retry_after_seconds is None:
                    retry_after_seconds = self.policy.retry_after_default_seconds
                raise RetrievalTransportError(f"http_{status_code}")
            elif 500 <= status_code <= 599:
                result_class = FetchResultClass.RETRYABLE
                if retry_after_seconds is None:
                    retry_after_seconds = self.policy.retry_after_default_seconds
                raise RetrievalTransportError(f"http_{status_code}")
            elif status_code != 200:
                result_class = FetchResultClass.FAILED
                raise RetrievalError(f"http_{status_code}")
            elif response.truncated:
                result_class = FetchResultClass.REJECTED
                raise RetrievalError("response_oversize")
            else:
                content_type = normalize_content_type(_header(response.headers, "Content-Type"))
                if not content_type_allowed(self.source.source_type, content_type):
                    result_class = FetchResultClass.REJECTED
                    raise RetrievalError("invalid_content_type")
                if response.body is None:
                    result_class = FetchResultClass.REJECTED
                    raise RetrievalError("empty_response_body")
                response_content_hash = hashlib.sha256(response.body).hexdigest()
                if self.source.retention_policy != "metadata_hash_only":
                    artifact = self._store_artifact(response.body, content_type)
                if collect_candidates:
                    adapter = adapter_for(self.source.source_type)
                    adapter_name = adapter.name
                    parsed_links = adapter.parse(response.body, safe_seed)
                    discovered_candidate_count = len(parsed_links)
                    unique_links = _stable_unique_links(parsed_links)
                    if len(unique_links) > self.policy.max_candidates_per_probe:
                        candidate_truncated = True
                        raise RetrievalError("candidate_limit_exceeded")
                    for link in unique_links:
                        try:
                            candidates.append(
                                _candidate_from_link(
                                    link,
                                    source=self.source,
                                    resolver=bounded_resolver,
                                    policy=self.policy,
                                    target_validator=self.target_validator,
                                )
                            )
                        except RetrievalPolicyError as exc:
                            rejected_candidate_count += 1
                            code = str(exc).split(":", 1)[0]
                            if (
                                code not in candidate_rejection_codes
                                and len(candidate_rejection_codes) < 64
                            ):
                                candidate_rejection_codes.append(code)
                    accepted_candidate_count = len(candidates)
                result_class = FetchResultClass.SUCCESS
        except RetrievalPolicyError as exc:
            error_code = str(exc).split(":", 1)[0]
            result_class = FetchResultClass.REJECTED
        except AdapterError as exc:
            error_code = str(exc).split(":", 1)[0]
            result_class = FetchResultClass.FAILED
        except RetrievalTransportError as exc:
            error_code = str(exc)
            result_class = FetchResultClass.RETRYABLE
        except ProxyTransportError as exc:
            error_code = exc.code
            result_class = (
                FetchResultClass.REJECTED
                if exc.code
                in {
                    "proxy_config_invalid",
                    "proxy_auth_unavailable",
                    "proxy_remote_dns_forbidden",
                    "proxy_target_binding_unverified",
                }
                else FetchResultClass.RETRYABLE
            )
        except RetrievalError as exc:
            error_code = str(exc)
            if str(exc) == "request_budget_exceeded":
                result_class = FetchResultClass.REJECTED
            elif str(exc) in {
                "source_breaker_open",
                "source_not_eligible",
                "source_breaker_probe_unavailable",
            }:
                result_class = FetchResultClass.RETRYABLE
            elif result_class is FetchResultClass.REJECTED:
                result_class = FetchResultClass.REJECTED
        except (httpx.HTTPError, TimeoutError, OSError):
            error_code = "transport_error"
            result_class = FetchResultClass.RETRYABLE

        finished_at = _canonical_now(self.clock)
        persisted_artifact_hash = artifact.sha256 if artifact is not None else None
        content_hash = persisted_artifact_hash or response_content_hash
        retry_at = (
            _plus_seconds(
                self.clock,
                retry_after_seconds
                if retry_after_seconds is not None
                else self.policy.retry_after_default_seconds,
            )
            if result_class is FetchResultClass.RETRYABLE
            else None
        )
        if error_code == "source_breaker_open":
            retry_at = cursor.breaker_open_until
        elif error_code == "source_not_eligible":
            retry_at = cursor.next_eligible_at or cursor.breaker_open_until
        elif error_code == "source_breaker_probe_unavailable":
            retry_at = (
                cursor.breaker_probe_until or cursor.next_eligible_at or cursor.breaker_open_until
            )
        updated_cursor = self._update_cursor(
            cursor,
            result_class=result_class,
            started_at=started_at,
            finished_at=finished_at,
            artifact_hash=content_hash,
            response_headers=final_headers,
            retry_at=retry_at,
            minimum_interval_seconds=tracker.minimum_interval_seconds,
            response_status_code=response.status_code if response is not None else None,
            preserve_state=error_code
            in {"source_breaker_open", "source_not_eligible", "source_breaker_probe_unavailable"},
        )
        summary = HttpSummary(
            status_code=response.status_code if response is not None else None,
            final_url=response.final_url if response is not None else None,
            content_type=normalize_content_type(_header(response.headers, "Content-Type"))
            if response is not None
            else None,
            content_length=response.content_length if response is not None else None,
            etag=_header(final_headers, "ETag"),
            last_modified=_header(final_headers, "Last-Modified"),
            response_sha256=content_hash,
            retention_policy=self.source.retention_policy,
            redirect_count=response.redirect_count if response is not None else 0,
            retry_after_seconds=retry_after_seconds,
            truncated=response.truncated if response is not None else False,
        )
        attempt_no = max(1, task.attempt_count) if task is not None else 1
        attempt_id = (
            f"attempt-{task.task_id}-{attempt_no}" if task is not None else f"attempt-{started_at}"
        )
        attempt = FetchAttempt(
            attempt_id=attempt_id,
            task_id=task.task_id if task is not None else f"probe-task-{self.source.source_id}",
            attempt_no=attempt_no,
            started_at=started_at,
            finished_at=finished_at,
            result_class=result_class,
            http_summary=summary,
            artifact_hash=persisted_artifact_hash,
            retry_at=retry_at,
            permission_or_cost_status="not_applicable",
            error_code=error_code,
        )
        self._persist_outcome(attempt, updated_cursor, artifact)
        run_record_id = self._record_run_outcome(run_id, attempt)
        return RetrievalResult(
            source_id=self.source.source_id,
            result_class=result_class,
            attempt=attempt,
            cursor=updated_cursor,
            artifact=artifact,
            robots_snapshot=robots_snapshot,
            candidates=candidates,
            request_count=len(tracker.requested_urls),
            requested_urls=tracker.requested_urls,
            dns_call_count=tracker.dns_call_count,
            discovered_candidate_count=discovered_candidate_count,
            accepted_candidate_count=accepted_candidate_count,
            rejected_candidate_count=rejected_candidate_count,
            candidate_rejection_codes=sorted(candidate_rejection_codes),
            candidate_truncated=candidate_truncated,
            adapter=adapter_name,
            robots_allowed=robots_allowed,
            error_code=error_code,
            run_record_id=run_record_id,
        )

    def _record_run_outcome(self, run_id: str | None, attempt: FetchAttempt) -> str | None:
        if run_id is None:
            return None
        if self.artifact_store is None:
            raise RetrievalError("run_linked_retrieval_requires_workspace_artifact_store")

        workspace_path = self.artifact_store.root_path
        config = load_workspace_config(workspace_path)
        engine = create_sqlite_engine(workspace_path / "state.sqlite3")
        try:
            with get_session_factory(engine)() as session:
                if session.get(RunModel, run_id) is None:
                    raise RetrievalError(f"Research Run '{run_id}' was not found.")

                result_class = attempt.result_class.value
                payload: dict[str, object] = {
                    "attempt_id": attempt.attempt_id,
                    "attempt_no": attempt.attempt_no,
                    "error_code": attempt.error_code,
                    "finished_at": attempt.finished_at,
                    "http_status_code": attempt.http_summary.status_code,
                    "outcome": "failed",
                    "result_class": result_class,
                    "source_id": self.source.source_id,
                    "started_at": attempt.started_at,
                }
                if result_class in {"retryable", "failed", "rejected"}:
                    record_id = append_failure_signal(
                        session,
                        run_id=run_id,
                        record_kind="retrieval_failure",
                        stage="RETRIEVE",
                        payload=payload,
                        mode=config.mode,
                        created_at=attempt.finished_at or self.clock.now_iso(),
                    )
                elif result_class in {"success", "no_change"}:
                    failures = (
                        session.execute(
                            select(RunRecordModel).where(
                                RunRecordModel.run_id == run_id,
                                RunRecordModel.record_kind == "retrieval_failure",
                            )
                        )
                        .scalars()
                        .all()
                    )
                    recoveries = (
                        session.execute(
                            select(RunRecordModel).where(
                                RunRecordModel.run_id == run_id,
                                RunRecordModel.record_kind == "retrieval_recovery",
                            )
                        )
                        .scalars()
                        .all()
                    )
                    recovery_attempt: dict[str, object] = {
                        "attempt_no": attempt.attempt_no,
                        "finished_at": attempt.finished_at,
                        "source_id": self.source.source_id,
                        "started_at": attempt.started_at,
                    }
                    eligible_failures: list[tuple[datetime, int, RunRecordModel]] = []
                    for failure in failures:
                        failure_payload = _record_payload(failure)
                        if failure_payload.get("source_id") != self.source.source_id:
                            continue
                        failure_finished_at = _parse_utc_timestamp(
                            failure_payload.get("finished_at")
                        )
                        if failure_finished_at is None:
                            continue
                        candidate_recovery = {
                            **recovery_attempt,
                            "recovered_from_record_id": failure.record_id,
                        }
                        if not _retrieval_recovery_matches_failure(
                            failure, failure_payload, candidate_recovery
                        ):
                            continue
                        has_recovery = any(
                            _retrieval_recovery_matches_failure(
                                failure, failure_payload, _record_payload(recovery)
                            )
                            for recovery in recoveries
                        )
                        if not has_recovery:
                            eligible_failures.append(
                                (failure_finished_at, failure.attempt_no, failure)
                            )
                    previous_failure = (
                        max(eligible_failures, key=lambda item: (item[0], item[1]))[2]
                        if eligible_failures
                        else None
                    )
                    if previous_failure is None:
                        session.rollback()
                        return None
                    recovery_payload = {
                        "attempt_id": attempt.attempt_id,
                        "attempt_no": attempt.attempt_no,
                        "finished_at": attempt.finished_at,
                        "outcome": "recovered",
                        "recovered_from_record_id": previous_failure.record_id,
                        "result_class": result_class,
                        "source_id": self.source.source_id,
                        "started_at": attempt.started_at,
                    }
                    record_id = append_failure_signal(
                        session,
                        run_id=run_id,
                        record_kind="retrieval_recovery",
                        stage="RETRIEVE",
                        payload=recovery_payload,
                        mode=config.mode,
                        created_at=attempt.finished_at or self.clock.now_iso(),
                    )
                else:
                    session.rollback()
                    return None

                session.commit()
                return record_id
        finally:
            engine.dispose()

    def _load_cursor(self) -> SourceCursor:
        if self.state_service is None:
            return SourceCursor(source_id=self.source.source_id)
        cursor = self.state_service.repository.get_cursor(self.source.source_id)
        return cursor or SourceCursor(source_id=self.source.source_id)

    def _prepare_probe_state(self, probe_id: str, scheduled_at: str) -> FetchTask | None:
        if self.state_service is None:
            return None
        repository = self.state_service.repository
        if repository.get_source(self.source.source_id) is None:
            raise RetrievalError(f"source_not_found:{self.source.source_id}")
        schedule_id = f"probe-schedule-{self.source.source_id}-{probe_id}"
        task_id = f"probe-task-{self.source.source_id}-{probe_id}"
        # Reserve the stable identity before creating schedule/window records.
        # A repeated probe is an explicit domain conflict and therefore cannot
        # reach HTTP, DNS, or any further state mutation.
        if repository.get_fetch_task(task_id) is not None:
            raise AutomationConflictError("probe_id_already_used")

        topic_id = "w2-source-probe"
        workspace_path = getattr(repository, "workspace_path", None)
        if workspace_path is not None:
            try:
                topic_id = load_workspace_config(workspace_path).topic_id
            except Exception:
                pass
        expected_schedule = AutomationSchedule(
            schedule_id=schedule_id,
            topic_id=topic_id,
            trigger_rule=self.source.schedule,
            timezone=self.source.timezone,
        )
        existing_schedule = repository.get_schedule(schedule_id)
        if existing_schedule is None:
            try:
                self.state_service.register_schedule(expected_schedule)
            except AutomationConflictError as exc:
                existing_schedule = repository.get_schedule(schedule_id)
                if existing_schedule != expected_schedule:
                    raise AutomationConflictError("probe_id_already_used") from exc
        elif existing_schedule != expected_schedule:
            raise AutomationConflictError("probe_id_already_used")

        window_id = f"probe-window-{self.source.source_id}-{probe_id}"
        window = ScheduledWindow(
            window_id=window_id,
            schedule_id=schedule_id,
            scheduled_for_utc=scheduled_at,
            trigger_source=TriggerSource.MANUAL,
            idempotency_key=f"probe-key-{self.source.source_id}-{probe_id}",
            policy_version=self.source.policy_version,
        )
        try:
            self.state_service.ensure_window(window)
        except AutomationConflictError as exc:
            existing_window = repository.get_window(window_id)
            if existing_window != window:
                raise AutomationConflictError("probe_id_already_used") from exc

        task = FetchTask(
            task_id=task_id,
            source_id=self.source.source_id,
            window_id=window_id,
            url=self.source.seed_url,
            canonical_url=canonicalize_url(self.source.seed_url),
        )
        try:
            return self.state_service.enqueue_fetch_task(task)
        except AutomationConflictError as exc:
            raise AutomationConflictError("probe_id_already_used") from exc

    def _check_robots(
        self,
        safe_seed: str,
        tracker: _RequestTracker,
        *,
        resolver: DnsResolver,
    ) -> tuple[bool, _ResponseCapture | None, RobotsSnapshot | None, str | None]:
        cached = self._load_cached_robots()
        if cached is not None:
            cached_decision = parse_robots(
                cached[0],
                target_url=safe_seed,
                user_agent=self.policy.user_agent,
            )
            if not self._robots_decision_matches_snapshot(cached_decision, cached[1]):
                raise RetrievalError("robots_cache_invalid")
            tracker.set_robots_limits(
                crawl_delay_seconds=cached[1].crawl_delay_seconds,
                request_rate_requests=cached[1].request_rate_requests,
                request_rate_seconds=cached[1].request_rate_seconds,
            )
            if not cached[1].allowed:
                self._persist_request_pacing(safe_seed, tracker)
            return (
                cached[1].allowed,
                None,
                cached[1],
                None if cached[1].allowed else "robots_denied_or_unavailable",
            )

        parsed = urlsplit(safe_seed)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        safe_robots = self.target_validator(
            robots_url,
            self.source,
            resolver=resolver,
            policy=self.policy,
        ).url
        prior = self._stored_robots_snapshot()
        request_headers = {"User-Agent": self.policy.user_agent}
        if prior is not None and prior.etag:
            request_headers["If-None-Match"] = prior.etag
        if prior is not None and prior.last_modified:
            request_headers["If-Modified-Since"] = prior.last_modified
        try:
            response = self._request_chain(
                safe_robots,
                tracker,
                headers=request_headers,
                max_bytes=self.policy.max_robots_bytes,
                resolver=resolver,
                persist_next_eligible=False,
            )
        except RetrievalTransportError as exc:
            self._persist_request_pacing(safe_seed, tracker)
            if self.robots_retry_on_5xx:
                raise RetrievalTransportError(f"robots_{exc}") from exc
            return False, None, None, "robots_denied_or_unavailable"
        except RetrievalError as exc:
            if str(exc) == "request_budget_exceeded" or str(exc).startswith("source_budget_"):
                raise
            self._persist_request_pacing(safe_seed, tracker)
            return False, None, None, "robots_denied_or_unavailable"

        # RFC 9309 §2.3.1.3: HTTP 404 / 410 means no robots.txt restrictions apply
        # unless the source explicitly requires an affirmative Allow/200 robots policy.
        if (
            response.status_code in {404, 410}
            and self.robots_allow_missing_404
            and self.source.robots_policy is not RobotsPolicy.REQUIRE_ALLOW
        ):
            snapshot: RobotsSnapshot | None = None
            if self.artifact_store is not None:
                robots_artifact = self._store_artifact(b"", "text/plain")
                self._register_artifact(robots_artifact)
                snapshot = RobotsSnapshot(
                    source_id=self.source.source_id,
                    artifact_hash=robots_artifact.sha256,
                    fetched_at=_canonical_now(self.clock),
                    etag=None,
                    last_modified=None,
                    allowed=True,
                    crawl_delay_seconds=None,
                    request_rate_requests=None,
                    request_rate_seconds=None,
                    parser_version="rfc9309.missing_404",
                )
                self._persist_robots_snapshot(snapshot)
            return True, response, snapshot, None

        if response.status_code in {401, 403} and (
            self.robots_allow_missing_404 or self.robots_retry_on_5xx
        ):
            self._persist_request_pacing(safe_seed, tracker)
            return False, response, None, "robots_forbidden"

        if response.status_code is not None and (
            response.status_code == 429 or 500 <= response.status_code <= 599
        ):
            self._persist_request_pacing(safe_seed, tracker)
            if self.robots_retry_on_5xx:
                return False, response, None, f"robots_http_{response.status_code}"
            return False, response, None, "robots_denied_or_unavailable"

        body = response.body
        if response.status_code == 304:
            if prior is None or self.artifact_store is None:
                self._persist_request_pacing(safe_seed, tracker)
                return False, response, None, "robots_denied_or_unavailable"
            try:
                body = self.artifact_store.retrieve(prior.artifact_hash)
            except (FileNotFoundError, ValueError):
                self._persist_request_pacing(safe_seed, tracker)
                return False, response, None, "robots_denied_or_unavailable"
        if response.status_code != 200 and response.status_code != 304:
            self._persist_request_pacing(safe_seed, tracker)
            return False, response, None, "robots_denied_or_unavailable"
        if response.truncated or body is None:
            self._persist_request_pacing(safe_seed, tracker)
            return False, response, None, "robots_denied_or_unavailable"
        decision: RobotsDecision = parse_robots(
            body,
            target_url=safe_seed,
            user_agent=self.policy.user_agent,
        )
        if response.status_code == 304:
            assert prior is not None
            snapshot = prior.model_copy(
                update={
                    "fetched_at": _canonical_now(self.clock),
                    "etag": _header(response.headers, "ETag") or prior.etag,
                    "last_modified": _header(response.headers, "Last-Modified")
                    or prior.last_modified,
                    "allowed": decision.allowed,
                    "crawl_delay_seconds": decision.crawl_delay_seconds,
                    "request_rate_requests": decision.request_rate_requests,
                    "request_rate_seconds": decision.request_rate_seconds,
                }
            )
        else:
            robots_artifact = self._store_artifact(
                body,
                normalize_content_type(_header(response.headers, "Content-Type")) or "text/plain",
            )
            self._register_artifact(robots_artifact)
            snapshot = RobotsSnapshot(
                source_id=self.source.source_id,
                artifact_hash=robots_artifact.sha256,
                fetched_at=_canonical_now(self.clock),
                etag=_header(response.headers, "ETag"),
                last_modified=_header(response.headers, "Last-Modified"),
                allowed=decision.allowed,
                crawl_delay_seconds=decision.crawl_delay_seconds,
                request_rate_requests=decision.request_rate_requests,
                request_rate_seconds=decision.request_rate_seconds,
            )
        self._persist_robots_snapshot(snapshot)
        tracker.set_robots_limits(
            crawl_delay_seconds=snapshot.crawl_delay_seconds,
            request_rate_requests=snapshot.request_rate_requests,
            request_rate_seconds=snapshot.request_rate_seconds,
        )
        # An allowed robots response is followed by the feed request in the
        # same probe.  Do not publish the newly learned robots interval here:
        # the feed reservation must be allowed to consume that probe.  The
        # feed's release below persists the strictest interval for the next
        # probe.  A denied response has no following feed request, so persist
        # its interval immediately.
        if not decision.allowed:
            self._persist_request_pacing(safe_seed, tracker)
        return (
            decision.allowed,
            response,
            snapshot,
            None if decision.allowed else "robots_denied_or_unavailable",
        )

    def _persist_request_pacing(self, safe_seed: str, tracker: _RequestTracker) -> None:
        """Persist a learned boundary when no later feed request will do so."""
        if self.state_service is None:
            return
        next_eligible_at = tracker.next_eligible_at(safe_seed)
        if next_eligible_at is not None:
            self.state_service.repository.set_source_request_next_eligible(
                self.source.source_id,
                now=_canonical_now(self.clock),
                next_eligible_at=next_eligible_at,
            )

    def _stored_robots_snapshot(self) -> RobotsSnapshot | None:
        if self.state_service is None:
            return None
        return self.state_service.get_robots_snapshot(self.source.source_id)

    def _load_cached_robots(self) -> tuple[bytes, RobotsSnapshot] | None:
        snapshot = self._stored_robots_snapshot()
        if snapshot is None or self.artifact_store is None:
            return None
        fetched_at = datetime.fromisoformat(snapshot.fetched_at)
        age_seconds = (self.clock.now().astimezone(UTC) - fetched_at).total_seconds()
        if age_seconds < 0 or age_seconds >= self.policy.robots_cache_ttl_seconds:
            return None
        try:
            body = self.artifact_store.retrieve(snapshot.artifact_hash)
        except (FileNotFoundError, ValueError):
            raise RetrievalError("robots_cache_invalid") from None
        return body, snapshot

    @staticmethod
    def _robots_decision_matches_snapshot(
        decision: RobotsDecision, snapshot: RobotsSnapshot
    ) -> bool:
        return (
            decision.allowed == snapshot.allowed
            and decision.crawl_delay_seconds == snapshot.crawl_delay_seconds
            and decision.request_rate_requests == snapshot.request_rate_requests
            and decision.request_rate_seconds == snapshot.request_rate_seconds
        )

    def _register_artifact(self, artifact: ArtifactRecord) -> None:
        if self.state_service is not None:
            self.state_service.register_artifact(artifact)

    def _persist_robots_snapshot(self, snapshot: RobotsSnapshot) -> None:
        if self.state_service is not None:
            self.state_service.update_robots_snapshot(snapshot)

    def _request_chain(
        self,
        initial_url: str,
        tracker: _RequestTracker,
        *,
        headers: Mapping[str, str],
        max_bytes: int,
        resolver: DnsResolver,
        persist_next_eligible: bool = True,
    ) -> _ResponseCapture:
        current_url = initial_url
        redirect_count = 0
        first_request = True
        while True:
            target = self.target_validator(
                current_url,
                self.source,
                resolver=resolver,
                policy=self.policy,
                initial_url=initial_url,
            )
            safe_url = target.url
            tracker.prepare_request(safe_url)
            reservation_id: str | None = None
            if self.state_service is not None:
                decision = self.state_service.repository.reserve_source_request(
                    self.source.source_id,
                    now=_canonical_now(self.clock),
                )
                if not decision.reserved:
                    next_at = decision.next_eligible_at or ""
                    raise RetrievalError(
                        f"source_budget_{decision.reason or 'unavailable'}:{next_at}"
                    )
                reservation_id = decision.reservation_id
            tracker.mark_request(safe_url)
            try:
                with self.http_port.stream(
                    target,
                    headers=headers if first_request else {"User-Agent": self.policy.user_agent},
                    timeout_seconds=self.policy.request_timeout_seconds,
                ) as response:
                    current_response_url = response.url or safe_url
                    validated_response_url = self.target_validator(
                        current_response_url,
                        self.source,
                        resolver=resolver,
                        policy=self.policy,
                        initial_url=initial_url,
                    ).url
                    response_headers = _bounded_response_headers(
                        response.headers,
                        max_value_length=self.policy.max_response_header_value_length,
                    )
                    status_code = response.status_code
                    if status_code in _REDIRECT_STATUSES:
                        location = _header(response_headers, "Location")
                        if not location:
                            raise RetrievalPolicyError("redirect_missing_location")
                        if redirect_count >= self.policy.max_redirects:
                            raise RetrievalPolicyError("redirect_limit_exceeded")
                        current_url = urljoin(validated_response_url, location)
                        redirect_count += 1
                        first_request = False
                        continue

                    raw_content_length = _header(response_headers, "Content-Length")
                    content_length = _integer_header(
                        response_headers,
                        "Content-Length",
                        max_value_length=20,
                    )
                    if raw_content_length is not None and content_length is None:
                        raise RetrievalPolicyError("invalid_content_length")
                    if status_code == 304:
                        return _ResponseCapture(
                            status_code,
                            validated_response_url,
                            response_headers,
                            None,
                            content_length,
                            redirect_count,
                        )
                    if content_length is not None and content_length > max_bytes:
                        return _ResponseCapture(
                            status_code,
                            validated_response_url,
                            response_headers,
                            None,
                            content_length,
                            redirect_count,
                            truncated=True,
                        )
                    body_parts: list[bytes] = []
                    for chunk in response.iter_bytes():
                        body_parts.append(chunk)
                    body, truncated, decoded_size = _bounded_response_body(
                        body_parts,
                        content_encoding=_header(response_headers, "Content-Encoding"),
                        max_bytes=max_bytes,
                    )
                    return _ResponseCapture(
                        status_code,
                        validated_response_url,
                        response_headers,
                        body,
                        content_length if content_length is not None else decoded_size,
                        redirect_count,
                        truncated=truncated,
                    )
            except RetrievalPolicyError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise RetrievalTransportError("transport_error") from exc
            finally:
                if reservation_id is not None and self.state_service is not None:
                    # Persist the strictest pacing learned by this probe.
                    # This is deliberately calculated after the response is
                    # parsed: an allowed robots response must not block the
                    # feed reservation belonging to the same probe.
                    next_eligible = _plus_seconds(self.clock, tracker.minimum_interval_seconds)
                    self.state_service.repository.release_source_request(
                        reservation_id,
                        now=_canonical_now(self.clock),
                        next_eligible_at=(
                            next_eligible if tracker.minimum_interval_seconds > 0 else None
                        )
                        if persist_next_eligible
                        else None,
                    )

    def _store_artifact(self, body: bytes, content_type: str | None) -> ArtifactRecord:
        if self.artifact_store is None:
            raise RetrievalError("artifact_store_required")
        record = self.artifact_store.store(
            body,
            media_type=content_type or "application/octet-stream",
            synthetic=False,
            clock=self.clock,
        )
        return record

    def _update_cursor(
        self,
        cursor: SourceCursor,
        *,
        result_class: FetchResultClass,
        started_at: str,
        finished_at: str,
        artifact_hash: str | None,
        response_headers: Mapping[str, str],
        retry_at: str | None,
        minimum_interval_seconds: float,
        response_status_code: int | None,
        preserve_state: bool = False,
    ) -> SourceCursor:
        values = cursor.model_dump(mode="json")
        values["last_attempt_at"] = started_at
        if result_class in {FetchResultClass.SUCCESS, FetchResultClass.NO_CHANGE}:
            values["last_success_at"] = finished_at
            if artifact_hash is not None:
                values["last_content_hash"] = artifact_hash
            values["consecutive_failures"] = 0
            values["next_eligible_at"] = (
                _plus_seconds(self.clock, minimum_interval_seconds)
                if minimum_interval_seconds > 0
                else None
            )
            values["breaker_state"] = BreakerState.CLOSED.value
            values["breaker_open_until"] = None
            values["breaker_probe_until"] = None
        else:
            if preserve_state:
                return SourceCursor.model_validate(values)
            values["consecutive_failures"] = cursor.consecutive_failures + 1
            values["next_eligible_at"] = retry_at
            values["breaker_probe_until"] = None
            if (
                cursor.breaker_state is BreakerState.HALF_OPEN
                or (response_status_code is not None and 500 <= response_status_code <= 599)
                and values["consecutive_failures"] >= self.recovery_policy.breaker_failure_threshold
            ):
                values["breaker_state"] = BreakerState.OPEN.value
                open_until = _plus_seconds(self.clock, self.recovery_policy.breaker_open_seconds)
                if retry_at is not None and retry_at > open_until:
                    open_until = retry_at
                values["breaker_open_until"] = open_until
                values["next_eligible_at"] = values["breaker_open_until"]
            else:
                values["breaker_state"] = BreakerState.CLOSED.value
                values["breaker_open_until"] = None
        if _header(response_headers, "ETag"):
            values["etag"] = _header(response_headers, "ETag")
        if _header(response_headers, "Last-Modified"):
            values["last_modified"] = _header(response_headers, "Last-Modified")
        return SourceCursor.model_validate(values)

    def _persist_outcome(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
    ) -> None:
        if self.state_service is None:
            return
        RecoveryCoordinator(
            self.state_service.repository,
            clock=self.clock,
            policy=self.recovery_policy,
        ).persist_attempt(attempt, cursor, artifact)


def build_sqlalchemy_retriever(
    workspace_path: Any,
    source: SourceDefinition,
    *,
    http_port: HttpPort,
    policy: RetrievalPolicy | None = None,
    resolver: DnsResolver | None = None,
    clock: Clock | None = None,
) -> tuple[SourceRetriever, SqlAlchemyAutomationRepository]:
    """Build the CLI's single-state retrieval service and closeable repository."""
    repository = SqlAlchemyAutomationRepository(workspace_path)
    service = AutomationStateService(repository)
    retriever = SourceRetriever(
        source,
        http_port=http_port,
        artifact_store=ArtifactStore(workspace_path),
        state_service=service,
        policy=policy,
        resolver=resolver,
        clock=clock,
    )
    return retriever, repository
