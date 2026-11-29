"""Contracts for the MVP v0.2 automation persistence boundary.

The models in this module describe durable automation state only.  They do not
perform HTTP retrieval, schedule jobs, or call an executor.  Keeping the
contracts independent from those concerns lets W1 validate migrations and
repository behaviour before the later work packages add runtime effects.
"""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime
from enum import StrEnum
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class AutomationContract(BaseModel):
    """Common strict configuration for all automation contracts."""

    model_config = ConfigDict(extra="forbid")


class SourceType(StrEnum):
    RSS = "rss"
    ATOM = "atom"
    HTML = "html"
    SITEMAP = "sitemap"


class RobotsPolicy(StrEnum):
    FAIL_CLOSED = "fail_closed"
    REQUIRE_ALLOW = "require_allow"


class RedirectPolicy(StrEnum):
    SAME_HOST = "same_host"
    SAME_ORIGIN = "same_origin"


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CoalescePolicy(StrEnum):
    LATEST = "latest"
    NONE = "none"


class AutomationMode(StrEnum):
    SHADOW = "shadow"
    AUTOMATIC = "automatic"


class ScheduleStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"


class TriggerSource(StrEnum):
    SCHEDULE = "schedule"
    MANUAL = "manual"
    RECOVERY = "recovery"
    CATCH_UP = "catch_up"


class WindowStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    PAUSED = "paused"


class FetchTaskState(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    COMPLETED = "completed"
    DEFERRED = "deferred"
    FAILED = "failed"
    PAUSED = "paused"


class FetchResultClass(StrEnum):
    SUCCESS = "success"
    NO_CHANGE = "no_change"
    RETRYABLE = "retryable"
    FAILED = "failed"
    REJECTED = "rejected"
    UNKNOWN_ACCEPTANCE = "unknown_acceptance"


class IncidentDisposition(StrEnum):
    RETRY = "RETRY"
    DEGRADE = "DEGRADE"
    PAUSE = "PAUSE"
    ESCALATE = "ESCALATE"


class RecoveryStatus(StrEnum):
    OPEN = "open"
    RECOVERED = "recovered"
    PAUSED = "paused"
    UNRESOLVED = "unresolved"


class NotificationSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class DeliveryState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    ACKNOWLEDGED = "acknowledged"


class DaemonState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ABNORMAL = "abnormal"


def _utc_timestamp(value: str | None) -> str | None:
    """Require an ISO-8601 timestamp with an explicit UTC offset."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp must be a valid ISO-8601 value") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include an explicit timezone offset")
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def _timestamp(value: str) -> datetime:
    """Parse a timestamp after the field validator has canonicalized it."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include an explicit timezone offset")
    return parsed.astimezone(UTC)


def _require_ordered_timestamps(
    earlier: str | None,
    later: str | None,
    *,
    earlier_name: str,
    later_name: str,
) -> None:
    """Reject a durable lifecycle record whose end precedes its start."""
    if earlier is None and later is not None:
        raise ValueError(f"{later_name} requires {earlier_name}")
    if earlier is not None and later is not None and _timestamp(later) < _timestamp(earlier):
        raise ValueError(f"{later_name} must not be earlier than {earlier_name}")


def _timezone(value: str) -> str:
    """Require a valid IANA timezone identifier."""
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown IANA timezone '{value}'") from exc
    return value


def _https_url_without_userinfo_or_fragment(value: str, *, field_name: str) -> str:
    """Validate an HTTPS URL before a later source-policy allowlist check."""
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is malformed") from exc
    if parsed.scheme != "https":
        raise ValueError(f"{field_name} must use https")
    if not parsed.hostname:
        raise ValueError(f"{field_name} must contain a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain userinfo")
    if "#" in value or parsed.fragment:
        raise ValueError(f"{field_name} must not contain a fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} has an invalid port") from exc
    if port not in (None, 443):
        raise ValueError(f"{field_name} must use the standard https port")
    return value


def _source_seed_url(value: str) -> str:
    """Validate the structural portion of a source seed URL.

    Normal sources remain HTTPS-only.  The explicit loopback HTTP exception is
    checked by SourceDefinition's model validator because it depends on the
    persisted test-only policy flag.
    """
    if not value or any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("source seed_url must not contain whitespace or control characters")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError("source seed_url is malformed") from exc
    if parsed.scheme not in {"https", "http"}:
        raise ValueError("source seed_url must use https")
    if not parsed.hostname:
        raise ValueError("source seed_url must contain a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("source seed_url must not contain userinfo")
    if "#" in value or parsed.fragment:
        raise ValueError("source seed_url must not contain a fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("source seed_url has an invalid port") from exc
    expected_port = 443 if parsed.scheme == "https" else 80
    if port not in (None, expected_port):
        raise ValueError(f"source seed_url must use the standard {parsed.scheme} port")
    return value


def _is_loopback_host(value: str) -> bool:
    """Return whether a hostname is an explicit loopback literal/name."""
    if value.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _host(value: str) -> str:
    normalized = value.strip().lower().rstrip(".")
    if (
        not normalized
        or "/" in normalized
        or ":" in normalized
        or any(character.isspace() for character in normalized)
    ):
        raise ValueError("allowed_hosts must contain host names without paths or ports")
    return normalized


class SourceDefinition(AutomationContract):
    """Durable policy describing one public retrieval source."""

    source_id: str = Field(min_length=1)
    source_type: SourceType
    seed_url: str = Field(min_length=1)
    allowed_hosts: list[str] = Field(min_length=1)
    timezone: str = "UTC"
    schedule: str = Field(min_length=1)
    robots_policy: RobotsPolicy = RobotsPolicy.FAIL_CLOSED
    max_response_bytes: int = Field(default=10_000_000, gt=0)
    redirect_policy: RedirectPolicy = RedirectPolicy.SAME_HOST
    retention_policy: str = Field(default="default", min_length=1)
    enabled: bool = True
    policy_version: str = Field(default="1.0", min_length=1)

    # These limits are source-owned durable policy, not a per-probe test
    # budget.  The repository reserves a request before the HTTP port is
    # opened, so another process cannot oversubscribe the source.
    max_concurrent_requests: int = Field(default=1, ge=1, le=100)
    minimum_request_interval_seconds: float = Field(default=0.0, ge=0, le=86_400)
    daily_request_limit: int = Field(default=100, ge=1, le=1_000_000)

    allow_loopback_http_for_tests: bool = False

    _validate_seed_url = field_validator("seed_url")(_source_seed_url)
    _validate_timezone = field_validator("timezone")(_timezone)

    @field_validator("allowed_hosts")
    @classmethod
    def normalize_hosts(cls, value: list[str]) -> list[str]:
        normalized = [_host(item) for item in value]
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed_hosts must not contain duplicates")
        return normalized

    @model_validator(mode="after")
    def seed_host_is_allowed(self) -> SourceDefinition:
        parsed_seed = urlsplit(self.seed_url)
        seed_host = parsed_seed.hostname
        if seed_host is None:
            raise ValueError("source seed_url must contain a host")
        seed_host = seed_host.lower().rstrip(".")
        if seed_host not in self.allowed_hosts:
            raise ValueError("seed_url host must be covered by allowed_hosts")
        if parsed_seed.scheme == "http" and not (
            self.allow_loopback_http_for_tests and _is_loopback_host(seed_host)
        ):
            raise ValueError(
                "source seed_url must use https unless explicit loopback HTTP test policy is enabled"
            )
        return self


class SourceRequestBudgetDecision(AutomationContract):
    """Atomic source-request reservation or a durable fail-closed decision."""

    source_id: str = Field(min_length=1)
    reserved: bool
    reason: str | None = Field(default=None, max_length=128)
    budget_day: str
    request_count: int = Field(ge=0)
    active_count: int = Field(ge=0)
    daily_request_limit: int = Field(ge=1)
    max_concurrent_requests: int = Field(ge=1)
    next_eligible_at: str | None = None
    reservation_id: str | None = None
    lease_until: str | None = None

    _validate_timestamps = field_validator("next_eligible_at", "lease_until")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_reservation(self) -> SourceRequestBudgetDecision:
        if self.reserved and (self.reservation_id is None or self.lease_until is None):
            raise ValueError("reserved source request requires reservation_id and lease_until")
        if not self.reserved and self.reservation_id is not None:
            raise ValueError("rejected source request must not contain reservation_id")
        return self


class SourceRequestBudgetStatus(AutomationContract):
    """Observable persisted source budget state used by status/doctor."""

    source_id: str = Field(min_length=1)
    budget_day: str
    request_count: int = Field(ge=0)
    active_count: int = Field(ge=0)
    daily_request_limit: int = Field(ge=1)
    max_concurrent_requests: int = Field(ge=1)
    next_eligible_at: str | None = None
    updated_at: str

    _validate_timestamps = field_validator("next_eligible_at", "updated_at")(_utc_timestamp)


class SourceCursor(AutomationContract):
    """Per-source HTTP cache and circuit-breaker state."""

    source_id: str = Field(min_length=1)
    etag: str | None = Field(default=None, max_length=512)
    last_modified: str | None = Field(default=None, max_length=512)
    last_success_at: str | None = None
    last_attempt_at: str | None = None
    last_content_hash: str | None = None
    next_eligible_at: str | None = None
    consecutive_failures: int = Field(default=0, ge=0)
    breaker_state: BreakerState = BreakerState.CLOSED
    breaker_open_until: str | None = None
    breaker_probe_until: str | None = None

    _validate_timestamps = field_validator(
        "last_success_at",
        "last_attempt_at",
        "next_eligible_at",
        "breaker_open_until",
        "breaker_probe_until",
    )(_utc_timestamp)

    @model_validator(mode="after")
    def validate_breaker_window(self) -> SourceCursor:
        if self.breaker_state is BreakerState.OPEN and self.breaker_open_until is None:
            raise ValueError("open breaker requires breaker_open_until")
        if self.breaker_state is not BreakerState.OPEN and self.breaker_open_until is not None:
            raise ValueError("breaker_open_until is only allowed for an open breaker")
        if self.breaker_state is BreakerState.HALF_OPEN and self.breaker_probe_until is None:
            raise ValueError("half-open breaker requires breaker_probe_until")
        if (
            self.breaker_state is not BreakerState.HALF_OPEN
            and self.breaker_probe_until is not None
        ):
            raise ValueError("breaker_probe_until is only allowed for a half-open breaker")
        return self


class RecoveryPolicy(AutomationContract):
    """Explicit bounded retry and circuit-breaker policy for W5 recovery."""

    retry_base_seconds: int = Field(default=60, ge=1, le=86_400)
    retry_max_seconds: int = Field(default=3_600, ge=1, le=604_800)
    breaker_failure_threshold: int = Field(default=3, ge=1, le=20)
    breaker_open_seconds: int = Field(default=300, ge=1, le=604_800)
    breaker_probe_timeout_seconds: int = Field(default=300, ge=1, le=86_400)
    max_attempts_per_task: int = Field(default=3, ge=1, le=100)
    max_outbox_attempts: int = Field(default=3, ge=1, le=100)
    incident_silence_window_seconds: int = Field(default=300, ge=0, le=604_800)

    @model_validator(mode="after")
    def retry_bounds_are_ordered(self) -> RecoveryPolicy:
        if self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("retry_max_seconds must be at least retry_base_seconds")
        return self


class AutomationSchedule(AutomationContract):
    """Versioned trigger configuration persisted independently of a scheduler."""

    schedule_id: str = Field(min_length=1)
    topic_id: str = Field(min_length=1)
    trigger_rule: str = Field(min_length=1)
    timezone: str = "UTC"
    coalesce_policy: CoalescePolicy = CoalescePolicy.LATEST
    misfire_grace_seconds: int = Field(default=3600, ge=0)
    mode: AutomationMode = AutomationMode.SHADOW
    status: ScheduleStatus = ScheduleStatus.ACTIVE
    version: int = Field(default=1, ge=1)

    _validate_timezone = field_validator("timezone")(_timezone)


class HttpSummary(AutomationContract):
    """Closed, bounded summary of an HTTP response without raw content or headers."""

    status_code: int | None = Field(default=None, ge=100, le=599)
    final_url: str | None = Field(default=None, max_length=2048)
    content_type: str | None = Field(default=None, max_length=256)
    content_length: int | None = Field(default=None, ge=0)
    etag: str | None = Field(default=None, max_length=512)
    last_modified: str | None = Field(default=None, max_length=512)
    response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    retention_policy: str = Field(default="default", min_length=1, max_length=64)
    redirect_count: int = Field(default=0, ge=0, le=20)
    retry_after_seconds: int | None = Field(default=None, ge=0, le=86_400)
    truncated: bool = False

    @field_validator("final_url")
    @classmethod
    def validate_final_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme == "http" and parsed.hostname and _is_loopback_host(parsed.hostname):
            if parsed.port not in (None, 80):
                raise ValueError("final_url loopback fixture must use the standard http port")
            if parsed.username is not None or parsed.password is not None or parsed.fragment:
                raise ValueError("final_url must not contain userinfo or a fragment")
            return value
        return _https_url_without_userinfo_or_fragment(value, field_name="final_url")


class NotificationPayloadSummary(AutomationContract):
    """Closed, bounded notification metadata; never a free-form payload bag."""

    source_id: str | None = Field(default=None, max_length=256)
    window_id: str | None = Field(default=None, max_length=256)
    incident_id: str | None = Field(default=None, max_length=256)
    aggregation_key: str | None = Field(default=None, max_length=256)
    reason_code: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_.:-]{0,63}$",
    )
    count: int | None = Field(default=None, ge=0)
    first_seen_at: str | None = None
    last_seen_at: str | None = None

    _validate_timestamps = field_validator("first_seen_at", "last_seen_at")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_seen_range(self) -> NotificationPayloadSummary:
        _require_ordered_timestamps(
            self.first_seen_at,
            self.last_seen_at,
            earlier_name="first_seen_at",
            later_name="last_seen_at",
        )
        return self


class ScheduledWindow(AutomationContract):
    """One idempotent scheduled processing window."""

    window_id: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    scheduled_for_utc: str
    started_at: str | None = None
    ended_at: str | None = None
    trigger_source: TriggerSource = TriggerSource.SCHEDULE
    status: WindowStatus = WindowStatus.PLANNED
    coverage: dict[str, int] = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)

    _validate_timestamps = field_validator("scheduled_for_utc", "started_at", "ended_at")(
        _utc_timestamp
    )

    @field_validator("coverage")
    @classmethod
    def coverage_counts_are_nonnegative(cls, value: dict[str, int]) -> dict[str, int]:
        if any(count < 0 for count in value.values()):
            raise ValueError("coverage counts must be non-negative")
        return value

    @model_validator(mode="after")
    def validate_lifecycle(self) -> ScheduledWindow:
        _require_ordered_timestamps(
            self.started_at,
            self.ended_at,
            earlier_name="started_at",
            later_name="ended_at",
        )
        if self.status is WindowStatus.PLANNED and (
            self.started_at is not None or self.ended_at is not None
        ):
            raise ValueError("planned window must not have started_at or ended_at")
        if self.status is WindowStatus.RUNNING and (
            self.started_at is None or self.ended_at is not None
        ):
            raise ValueError("running window requires started_at and forbids ended_at")
        if self.status in {
            WindowStatus.COMPLETED,
            WindowStatus.PARTIAL,
            WindowStatus.FAILED,
        } and (self.started_at is None or self.ended_at is None):
            raise ValueError("terminal window requires started_at and ended_at")
        if self.status is WindowStatus.PAUSED and self.ended_at is not None:
            raise ValueError("paused window must not have ended_at")
        return self


class FetchTask(AutomationContract):
    """Durable unit of source retrieval work."""

    task_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    window_id: str = Field(min_length=1)
    url: str = Field(min_length=1)
    canonical_url: str = Field(min_length=1)
    state: FetchTaskState = FetchTaskState.QUEUED
    lease_owner: str | None = None
    lease_until: str | None = None
    # A monotonically increasing lease token.  It is separate from
    # attempt_count so a stale worker cannot renew or finish a later lease.
    lease_version: int = Field(default=0, ge=0)
    attempt_count: int = Field(default=0, ge=0)
    priority: int = 0

    _validate_lease_until = field_validator("lease_until")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_lease(self) -> FetchTask:
        has_owner = self.lease_owner is not None
        has_expiry = self.lease_until is not None
        if self.state is FetchTaskState.LEASED and not (has_owner and has_expiry):
            raise ValueError("leased task requires lease_owner and lease_until")
        if self.state is not FetchTaskState.LEASED and (has_owner or has_expiry):
            raise ValueError("lease fields are only allowed for a leased task")
        return self


class FetchAttempt(AutomationContract):
    """One observable retrieval attempt, including a safe retry decision."""

    attempt_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    attempt_no: int = Field(ge=1)
    started_at: str
    finished_at: str | None = None
    result_class: FetchResultClass
    http_summary: HttpSummary = Field(default_factory=HttpSummary)
    artifact_hash: str | None = None
    retry_at: str | None = None
    permission_or_cost_status: str = Field(default="not_applicable", min_length=1)
    error_code: str | None = None

    _validate_timestamps = field_validator("started_at", "finished_at", "retry_at")(_utc_timestamp)

    @model_validator(mode="after")
    def validate_lifecycle(self) -> FetchAttempt:
        _require_ordered_timestamps(
            self.started_at,
            self.finished_at,
            earlier_name="started_at",
            later_name="finished_at",
        )
        return self


class IngestionBatch(AutomationContract):
    """Window-level counts separating exact duplicates from new material."""

    batch_id: str = Field(min_length=1)
    window_id: str = Field(min_length=1)
    candidate_count: int = Field(default=0, ge=0)
    exact_duplicate_count: int = Field(default=0, ge=0)
    near_duplicate_group_count: int = Field(default=0, ge=0)
    success_count: int = Field(default=0, ge=0)
    partial_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    downstream_state: str = Field(default="not_started", min_length=1)

    @model_validator(mode="after")
    def counts_are_partitioned(self) -> IngestionBatch:
        classified_count = (
            self.success_count + self.partial_count + self.failed_count + self.exact_duplicate_count
        )
        if classified_count != self.candidate_count:
            raise ValueError(
                "candidate_count must equal success_count + partial_count + "
                "failed_count + exact_duplicate_count"
            )
        if self.near_duplicate_group_count > self.candidate_count:
            raise ValueError("near_duplicate_group_count must not exceed candidate_count")
        return self


class AutomationIncident(AutomationContract):
    """Actionable failure or recovery record for an automation scope."""

    incident_id: str = Field(min_length=1)
    taxonomy: str = Field(min_length=1)
    scope: str = Field(min_length=1)
    source_id: str | None = None
    window_id: str | None = None
    disposition: IncidentDisposition
    related_attempt_ids: list[str] = Field(default_factory=list)
    recovery_status: RecoveryStatus = RecoveryStatus.OPEN
    opened_at: str
    resolved_at: str | None = None
    acknowledged_at: str | None = None
    acknowledged_by: str | None = Field(default=None, max_length=128)
    occurrence_count: int = Field(default=1, ge=1)
    last_seen_at: str | None = None
    aggregation_key: str | None = Field(default=None, max_length=256)

    _validate_timestamps = field_validator(
        "opened_at", "resolved_at", "acknowledged_at", "last_seen_at"
    )(_utc_timestamp)

    @model_validator(mode="after")
    def validate_resolution(self) -> AutomationIncident:
        _require_ordered_timestamps(
            self.opened_at,
            self.resolved_at,
            earlier_name="opened_at",
            later_name="resolved_at",
        )
        _require_ordered_timestamps(
            self.opened_at,
            self.last_seen_at,
            earlier_name="opened_at",
            later_name="last_seen_at",
        )
        if self.resolved_at is not None and self.last_seen_at is not None:
            _require_ordered_timestamps(
                self.last_seen_at,
                self.resolved_at,
                earlier_name="last_seen_at",
                later_name="resolved_at",
            )
        resolved = self.resolved_at is not None
        if self.recovery_status in {RecoveryStatus.OPEN, RecoveryStatus.UNRESOLVED} and resolved:
            raise ValueError("open or unresolved incident must not have resolved_at")
        if (
            self.recovery_status in {RecoveryStatus.RECOVERED, RecoveryStatus.PAUSED}
            and not resolved
        ):
            raise ValueError("recovered or paused incident requires resolved_at")
        if self.acknowledged_by is not None and self.acknowledged_at is None:
            raise ValueError("acknowledged_by requires acknowledged_at")
        return self


class NotificationEvent(AutomationContract):
    """Durable local notification/outbox event."""

    event_id: str = Field(min_length=1)
    event_type: str = Field(min_length=1)
    severity: NotificationSeverity
    idempotency_key: str = Field(min_length=1)
    payload_summary: NotificationPayloadSummary = Field(default_factory=NotificationPayloadSummary)
    channel: str = Field(min_length=1)
    delivery_state: DeliveryState = DeliveryState.PENDING
    acknowledged_at: str | None = None
    attempt_count: int = Field(default=0, ge=0)
    last_attempt_at: str | None = None
    next_attempt_at: str | None = None
    last_error_code: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[a-z][a-z0-9_.:-]{0,127}$",
    )

    _validate_timestamps = field_validator("acknowledged_at", "last_attempt_at", "next_attempt_at")(
        _utc_timestamp
    )

    @model_validator(mode="after")
    def validate_acknowledgement(self) -> NotificationEvent:
        acknowledged = self.acknowledged_at is not None
        if self.delivery_state is DeliveryState.ACKNOWLEDGED and not acknowledged:
            raise ValueError("acknowledged notification requires acknowledged_at")
        if self.delivery_state is not DeliveryState.ACKNOWLEDGED and acknowledged:
            raise ValueError("acknowledged_at is only allowed for acknowledged notifications")
        if self.delivery_state in {DeliveryState.SENT, DeliveryState.ACKNOWLEDGED}:
            if self.next_attempt_at is not None:
                raise ValueError("delivered notification must not have next_attempt_at")
            if self.last_error_code is not None:
                raise ValueError("delivered notification must not retain last_error_code")
        return self


class AutomationDaemonRun(AutomationContract):
    """Durable foreground daemon lifecycle record."""

    daemon_id: str = Field(min_length=1)
    owner: str = Field(min_length=1, max_length=256)
    state: DaemonState = DaemonState.STARTING
    started_at: str
    stopped_at: str | None = None
    last_heartbeat_at: str | None = None
    stop_reason: str | None = Field(default=None, max_length=128)

    _validate_timestamps = field_validator("started_at", "stopped_at", "last_heartbeat_at")(
        _utc_timestamp
    )

    @model_validator(mode="after")
    def validate_lifecycle(self) -> AutomationDaemonRun:
        _require_ordered_timestamps(
            self.started_at,
            self.stopped_at,
            earlier_name="started_at",
            later_name="stopped_at",
        )
        _require_ordered_timestamps(
            self.started_at,
            self.last_heartbeat_at,
            earlier_name="started_at",
            later_name="last_heartbeat_at",
        )
        if self.state in {DaemonState.STARTING, DaemonState.RUNNING} and self.stopped_at:
            raise ValueError("active daemon run must not have stopped_at")
        if self.state in {DaemonState.STOPPING, DaemonState.STOPPED, DaemonState.ABNORMAL}:
            if self.stopped_at is None:
                raise ValueError("stopped daemon run requires stopped_at")
        if self.state is DaemonState.ABNORMAL and not self.stop_reason:
            raise ValueError("abnormal daemon run requires stop_reason")
        return self


class MetricRatio(AutomationContract):
    """A bounded count ratio with explicit numerator and denominator."""

    numerator: int = Field(default=0, ge=0)
    denominator: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def numerator_does_not_exceed_denominator(self) -> MetricRatio:
        if self.numerator > self.denominator:
            raise ValueError("metric numerator must not exceed denominator")
        return self


class LatencyMetrics(AutomationContract):
    """Bounded latency summary with a sample count and ordered percentiles."""

    sample_count: int = Field(default=0, ge=0)
    p50_ms: float = Field(default=0, ge=0)
    p95_ms: float = Field(default=0, ge=0)
    max_ms: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def percentiles_are_ordered(self) -> LatencyMetrics:
        if not self.p50_ms <= self.p95_ms <= self.max_ms:
            raise ValueError("latency percentiles must satisfy p50_ms <= p95_ms <= max_ms")
        return self


class RetryMetrics(AutomationContract):
    """Bounded retry counts for a measured window/range."""

    attempt_count: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    failed_after_retry_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def retry_counts_are_bounded(self) -> RetryMetrics:
        if self.retry_count > self.attempt_count:
            raise ValueError("retry_count must not exceed attempt_count")
        if self.failed_after_retry_count > self.retry_count:
            raise ValueError("failed_after_retry_count must not exceed retry_count")
        return self


class AutomationMetrics(AutomationContract):
    """Window/range metrics with explicit denominators and no fake precision."""

    metric_id: str = Field(min_length=1)
    window_or_range: str = Field(min_length=1)
    window_denominator: int = Field(default=0, ge=0)
    automatic_start_count: int = Field(default=0, ge=0)
    manual_start_count: int = Field(default=0, ge=0)
    source_coverage: dict[str, MetricRatio] = Field(default_factory=dict)
    duplicate_suppression: MetricRatio = Field(default_factory=MetricRatio)
    latency: LatencyMetrics = Field(default_factory=LatencyMetrics)
    retry: RetryMetrics = Field(default_factory=RetryMetrics)
    recovery: MetricRatio = Field(default_factory=MetricRatio)
    omissions: MetricRatio = Field(default_factory=MetricRatio)

    @model_validator(mode="after")
    def startup_counts_are_bounded(self) -> AutomationMetrics:
        if self.automatic_start_count + self.manual_start_count > self.window_denominator:
            raise ValueError("automatic and manual starts must not exceed window_denominator")
        return self
