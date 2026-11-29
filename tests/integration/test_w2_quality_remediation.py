"""Regression tests for the independent W2 quality findings A01-A05."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import httpcore
import pytest

from irh.application.automation_service import AutomationStateService
from irh.application.retrieval import SourceRetriever
from irh.application.workspace import init_workspace
from irh.contracts.automation import FetchResultClass, SourceDefinition
from irh.contracts.retrieval import RetrievalPolicy
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import (
    get_current_revision,
    run_migrations,
)
from irh.infrastructure.retrieval.http import (
    FixtureHttpPort,
    FixtureResponse,
    _PinnedNetworkBackend,
    validate_source_target,
)
from irh.ports.automation import AutomationConflictError
from irh.ports.clock import SimulatedClock
from irh.ports.retrieval import ValidatedHttpTarget


class StaticResolver:
    def __init__(self, addresses: tuple[str, ...] = ("93.184.216.34",)) -> None:
        self.addresses = addresses
        self.calls: list[tuple[str, int]] = []

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        self.calls.append((hostname, port))
        return self.addresses


def _source(source_id: str = "source-1", **overrides: object) -> SourceDefinition:
    values: dict[str, object] = {
        "source_id": source_id,
        "source_type": "rss",
        "seed_url": "https://example.com/feed",
        "allowed_hosts": ["example.com"],
        "schedule": "manual",
    }
    values.update(overrides)
    return SourceDefinition.model_validate(values)


def _robots_body() -> bytes:
    return b"User-agent: *\nAllow: /\n"


def _feed_body(link: str = "https://example.com/article") -> bytes:
    return (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        + f"<item><title>Update</title><link>{link}</link></item>".encode()
        + b"</channel></rss>"
    )


def _fixture_retriever(
    tmp_path: Path,
    source: SourceDefinition,
    *,
    resolver: StaticResolver | None = None,
    policy: RetrievalPolicy | None = None,
    feed_response: FixtureResponse | None = None,
    robots_response: FixtureResponse | None = None,
) -> tuple[SourceRetriever, SqlAlchemyAutomationRepository, FixtureHttpPort]:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_source(source)
    port = FixtureHttpPort(
        {
            "https://example.com/robots.txt": [
                robots_response
                or FixtureResponse(
                    200,
                    {"Content-Type": "text/plain"},
                    _robots_body(),
                    "https://example.com/robots.txt",
                )
            ],
            source.seed_url: [
                feed_response
                or FixtureResponse(
                    200,
                    {"Content-Type": "application/rss+xml"},
                    _feed_body(),
                    source.seed_url,
                )
            ],
        }
    )
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repository),
        resolver=resolver or StaticResolver(),
        policy=policy,
        clock=SimulatedClock("2026-09-13T00:00:00+00:00"),
        sleeper=lambda _: None,
    )
    return retriever, repository, port


def test_a01_transport_consumes_only_validated_addresses() -> None:
    """A connection-time resolver change cannot replace the validated target."""

    class ChangingResolver:
        def __init__(self) -> None:
            self.calls = 0

        def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
            del hostname, port
            self.calls += 1
            if self.calls <= 2:
                return ("93.184.216.34",)
            return ("127.0.0.1",)

    class PeerStream:
        def __init__(self, peer: str) -> None:
            self.peer = peer
            self.closed = False

        def get_extra_info(self, name: str) -> object:
            return (self.peer, 443) if name == "server_addr" else None

        def close(self) -> None:
            self.closed = True

    class Backend:
        def __init__(self) -> None:
            self.hosts: list[str] = []

        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: object = None,
        ) -> PeerStream:
            del port, timeout, local_address, socket_options
            self.hosts.append(host)
            return PeerStream(host)

    from irh.contracts.automation import RedirectPolicy

    resolver = ChangingResolver()
    source = _source(redirect_policy=RedirectPolicy.SAME_HOST)
    target = validate_source_target(
        source.seed_url,
        source,
        resolver=resolver,
        policy=RetrievalPolicy(),
    )
    assert isinstance(target, ValidatedHttpTarget)
    assert target.addresses == ("93.184.216.34",)

    backend = Backend()
    stream = _PinnedNetworkBackend(
        target.addresses, backend=cast(httpcore.NetworkBackend, backend)
    ).connect_tcp("example.com", 443)
    assert backend.hosts == ["93.184.216.34"]
    assert stream.get_extra_info("server_addr") == ("93.184.216.34", 443)
    assert resolver.calls == 2


def test_a02_candidate_and_dns_budgets_reject_5000_links(tmp_path: Path) -> None:
    links = b"".join(
        f"<item><title>{index}</title><link>https://example.com/a-{index}</link></item>".encode()
        for index in range(5000)
    )
    body = b'<?xml version="1.0"?><rss version="2.0"><channel>' + links + b"</channel></rss>"
    source = _source(max_response_bytes=2_000_000)
    resolver = StaticResolver()
    policy = RetrievalPolicy(
        max_candidates_per_probe=64,
        max_dns_resolutions_per_probe=128,
        robots_cache_ttl_seconds=0,
    )
    retriever, repository, port = _fixture_retriever(
        tmp_path,
        source,
        resolver=resolver,
        policy=policy,
        feed_response=FixtureResponse(
            200,
            {"Content-Type": "application/rss+xml"},
            body,
            source.seed_url,
        ),
    )
    try:
        result = retriever.probe(probe_id="candidate-budget")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "candidate_limit_exceeded"
        assert result.discovered_candidate_count == 5000
        assert result.accepted_candidate_count == 0
        assert result.candidate_truncated is True
        assert result.candidates == []
        assert result.dns_call_count == len(resolver.calls)
        assert result.dns_call_count <= policy.max_dns_resolutions_per_probe
        assert len(port.requested_urls) == 2
    finally:
        port.close()
        repository.close()


def test_a03_huge_retry_after_is_bounded_and_persisted(tmp_path: Path) -> None:
    source = _source()
    retry_after = "9" * 200
    resolver = StaticResolver()
    retriever, repository, port = _fixture_retriever(
        tmp_path,
        source,
        resolver=resolver,
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
        feed_response=FixtureResponse(
            429,
            {"Content-Type": "text/plain", "Retry-After": retry_after},
            b"try later",
            source.seed_url,
        ),
    )
    try:
        result = retriever.probe(probe_id="huge-retry-after")
        assert result.result_class is FetchResultClass.RETRYABLE
        assert result.error_code == "http_429"
        assert result.attempt.http_summary.retry_after_seconds == 60
        assert result.attempt.retry_at == "2026-09-13T00:01:00+00:00"
        assert result.cursor.consecutive_failures == 1
        assert repository.get_fetch_attempt(result.attempt.attempt_id) == result.attempt
    finally:
        port.close()
        repository.close()


def test_a03_huge_retry_after_on_success_is_ignored_without_exception(tmp_path: Path) -> None:
    source = _source()
    retriever, repository, port = _fixture_retriever(
        tmp_path,
        source,
        feed_response=FixtureResponse(
            200,
            {"Content-Type": "application/rss+xml", "Retry-After": "9" * 200},
            _feed_body(),
            source.seed_url,
        ),
    )
    try:
        result = retriever.probe(probe_id="huge-success-retry-after")
        assert result.result_class is FetchResultClass.SUCCESS
        assert result.attempt.http_summary.retry_after_seconds is None
        assert repository.get_fetch_attempt(result.attempt.attempt_id) == result.attempt
    finally:
        port.close()
        repository.close()


def test_a03_oversize_robots_etag_is_a_controlled_persisted_rejection(tmp_path: Path) -> None:
    source = _source()
    retriever, repository, port = _fixture_retriever(
        tmp_path,
        source,
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
        robots_response=FixtureResponse(
            200,
            {"Content-Type": "text/plain", "ETag": "x" * 513},
            _robots_body(),
            "https://example.com/robots.txt",
        ),
    )
    try:
        result = retriever.probe(probe_id="oversize-robots-etag")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "response_header_too_long"
        assert result.attempt.error_code == "response_header_too_long"
        assert result.cursor.consecutive_failures == 1
        assert repository.get_fetch_attempt(result.attempt.attempt_id) == result.attempt
        assert port.requested_urls == ["https://example.com/robots.txt"]
    finally:
        port.close()
        repository.close()


def test_a04_malformed_loopback_column_is_rejected_before_stamp(tmp_path: Path) -> None:
    db_file = tmp_path / "malformed-loopback.sqlite3"
    run_migrations(db_path=db_file, target="0002_automation_schema")
    conn = sqlite3.connect(db_file)
    conn.execute(
        "ALTER TABLE source_definitions ADD COLUMN "
        "allow_loopback_http_for_tests TEXT NULL DEFAULT 'yes'"
    )
    conn.commit()
    before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_definitions'"
    ).fetchone()[0]
    before_columns = conn.execute("PRAGMA table_info(source_definitions)").fetchall()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0002_automation_schema"
    conn = sqlite3.connect(db_file)
    try:
        assert (
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_definitions'"
            ).fetchone()[0]
            == before
        )
        assert conn.execute("PRAGMA table_info(source_definitions)").fetchall() == before_columns
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'source_robots'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()


def test_a04_malformed_robots_table_is_rejected_before_stamp(tmp_path: Path) -> None:
    db_file = tmp_path / "malformed-robots.sqlite3"
    run_migrations(db_path=db_file, target="0002_automation_schema")
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE source_robots ("
        "source_id TEXT PRIMARY KEY, artifact_hash INTEGER, fetched_at TEXT, "
        "etag TEXT, last_modified TEXT, allowed INTEGER, crawl_delay_seconds TEXT, "
        "request_rate_requests TEXT, request_rate_seconds TEXT, parser_version TEXT, "
        "extra TEXT)"
    )
    conn.commit()
    before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_robots'"
    ).fetchone()[0]
    before_columns = conn.execute("PRAGMA table_info(source_robots)").fetchall()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0002_automation_schema"
    conn = sqlite3.connect(db_file)
    try:
        assert (
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_robots'"
            ).fetchone()[0]
            == before
        )
        assert conn.execute("PRAGMA table_info(source_robots)").fetchall() == before_columns
        assert (
            conn.execute(
                "SELECT name FROM pragma_table_info('source_definitions') "
                "WHERE name = 'allow_loopback_http_for_tests'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()


def test_a04b_weak_named_check_expressions_are_rejected_before_stamp(tmp_path: Path) -> None:
    db_file = tmp_path / "weakened-robots-checks.sqlite3"
    run_migrations(db_path=db_file, target="0002_automation_schema")
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE source_robots ("
        "source_id VARCHAR NOT NULL PRIMARY KEY, "
        "artifact_hash VARCHAR NOT NULL REFERENCES artifacts(sha256), "
        "fetched_at VARCHAR NOT NULL, etag VARCHAR, last_modified VARCHAR, "
        "allowed BOOLEAN NOT NULL, crawl_delay_seconds FLOAT, "
        "request_rate_requests INTEGER, request_rate_seconds INTEGER, "
        "parser_version VARCHAR NOT NULL, "
        "CONSTRAINT ck_source_robots_crawl_delay_valid "
        "CHECK (crawl_delay_seconds IS NULL OR 1), "
        "CONSTRAINT ck_source_robots_request_rate_consistent "
        "CHECK ((request_rate_requests IS NULL AND request_rate_seconds IS NULL) OR 1), "
        "CONSTRAINT ck_source_robots_fetched_at_utc "
        "CHECK (julianday(fetched_at) IS NOT NULL AND 1), "
        "FOREIGN KEY(source_id) REFERENCES source_definitions(source_id)"
        ")"
    )
    conn.commit()
    before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_robots'"
    ).fetchone()[0]
    before_columns = conn.execute("PRAGMA table_info(source_robots)").fetchall()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0002_automation_schema"
    conn = sqlite3.connect(db_file)
    try:
        assert (
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_robots'"
            ).fetchone()[0]
            == before
        )
        assert conn.execute("PRAGMA table_info(source_robots)").fetchall() == before_columns
        assert (
            conn.execute(
                "SELECT name FROM pragma_table_info('source_definitions') "
                "WHERE name = 'allow_loopback_http_for_tests'"
            ).fetchone()
            is None
        )
    finally:
        conn.close()


def test_a05_repeated_probe_id_is_a_domain_conflict_without_io(tmp_path: Path) -> None:
    source = _source()
    resolver = StaticResolver()
    retriever, repository, port = _fixture_retriever(tmp_path, source, resolver=resolver)
    try:
        first = retriever.probe(probe_id="stable")
        request_count = len(port.requested_urls)
        dns_count = len(resolver.calls)
        attempt_count = (
            repository.engine.connect()
            .execute(__import__("sqlalchemy").text("SELECT COUNT(*) FROM fetch_attempts"))
            .scalar_one()
        )

        with pytest.raises(AutomationConflictError, match="probe_id_already_used"):
            retriever.probe(probe_id="stable")

        assert first.result_class is FetchResultClass.SUCCESS
        assert len(port.requested_urls) == request_count
        assert len(resolver.calls) == dns_count
        with sqlite3.connect(repository.workspace_path / "state.sqlite3") as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM fetch_attempts").fetchone()[0] == attempt_count
            )
    finally:
        port.close()
        repository.close()


def test_a05_same_probe_id_isolated_by_source(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source_one = _source("source-1")
    source_two = _source("source-2")
    repository.create_source(source_one)
    repository.create_source(source_two)
    ports: list[FixtureHttpPort] = []
    retrievers: list[SourceRetriever] = []
    try:
        for source in (source_one, source_two):
            port = FixtureHttpPort(
                {
                    "https://example.com/robots.txt": [
                        FixtureResponse(
                            200,
                            {"Content-Type": "text/plain"},
                            _robots_body(),
                            "https://example.com/robots.txt",
                        )
                    ],
                    source.seed_url: [
                        FixtureResponse(
                            200,
                            {"Content-Type": "application/rss+xml"},
                            _feed_body(),
                            source.seed_url,
                        )
                    ],
                }
            )
            ports.append(port)
            retrievers.append(
                SourceRetriever(
                    source,
                    http_port=port,
                    artifact_store=ArtifactStore(workspace),
                    state_service=AutomationStateService(repository),
                    resolver=StaticResolver(),
                    sleeper=lambda _: None,
                )
            )
        first = retrievers[0].probe(probe_id="shared")
        second = retrievers[1].probe(probe_id="shared")
        assert first.result_class is FetchResultClass.SUCCESS
        assert second.result_class is FetchResultClass.SUCCESS
        assert first.attempt.task_id != second.attempt.task_id
        assert repository.get_fetch_task(first.attempt.task_id) is not None
        assert repository.get_fetch_task(second.attempt.task_id) is not None
    finally:
        for port in ports:
            port.close()
        repository.close()


def test_a05_concurrent_duplicate_probe_has_one_result_and_one_conflict(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    source = _source()
    setup_repository = SqlAlchemyAutomationRepository(workspace)
    setup_repository.create_source(source)
    setup_repository.close()

    repositories: list[SqlAlchemyAutomationRepository] = []
    ports: list[FixtureHttpPort] = []
    retrievers: list[SourceRetriever] = []
    try:
        for _ in range(2):
            repository = SqlAlchemyAutomationRepository(workspace)
            port = FixtureHttpPort(
                {
                    "https://example.com/robots.txt": [
                        FixtureResponse(
                            200,
                            {"Content-Type": "text/plain"},
                            _robots_body(),
                            "https://example.com/robots.txt",
                        )
                    ],
                    source.seed_url: [
                        FixtureResponse(
                            200,
                            {"Content-Type": "application/rss+xml"},
                            _feed_body(),
                            source.seed_url,
                        )
                    ],
                }
            )
            repositories.append(repository)
            ports.append(port)
            retrievers.append(
                SourceRetriever(
                    source,
                    http_port=port,
                    artifact_store=ArtifactStore(workspace),
                    state_service=AutomationStateService(repository),
                    resolver=StaticResolver(),
                    clock=SimulatedClock("2026-09-13T00:00:00+00:00"),
                    sleeper=lambda _: None,
                )
            )

        def submit(retriever: SourceRetriever) -> tuple[str, object]:
            try:
                return "result", retriever.probe(probe_id="concurrent")
            except AutomationConflictError as exc:
                return "conflict", exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(submit, retrievers))
        assert [kind for kind, _ in outcomes].count("result") == 1
        assert [kind for kind, _ in outcomes].count("conflict") == 1
        conflict = next(value for kind, value in outcomes if kind == "conflict")
        assert isinstance(conflict, AutomationConflictError)
        assert str(conflict) == "probe_id_already_used"
        assert sum(len(port.requested_urls) for port in ports) == 2
        with sqlite3.connect(workspace / "state.sqlite3") as conn:
            assert conn.execute("SELECT COUNT(*) FROM fetch_attempts").fetchone()[0] == 1
    finally:
        for port in ports:
            port.close()
        for repository in repositories:
            repository.close()
