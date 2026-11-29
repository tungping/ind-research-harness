"""Offline HTTPX/respx integration coverage for the W2 retrieval service."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from irh.application.automation_service import AutomationStateService
from irh.application.retrieval import SourceRetriever
from irh.application.workspace import init_workspace
from irh.contracts.automation import FetchResultClass, SourceDefinition
from irh.contracts.retrieval import RetrievalPolicy
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.retrieval.http import HttpxHttpPort
from irh.ports.clock import SimulatedClock


class StaticResolver:
    def __init__(self, addresses: tuple[str, ...] = ("93.184.216.34",)) -> None:
        self.addresses = addresses
        self.calls: list[tuple[str, int]] = []

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        self.calls.append((hostname, port))
        return self.addresses


def _source(source_type: str = "rss", **overrides: object) -> SourceDefinition:
    values: dict[str, object] = {
        "source_id": "source-1",
        "source_type": source_type,
        "seed_url": "https://example.com/feed",
        "allowed_hosts": ["example.com"],
        "schedule": "manual",
    }
    values.update(overrides)
    return SourceDefinition.model_validate(values)


def _feed_body(link: str = "https://example.com/article") -> str:
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<item><title>Update</title><link>{link}</link></item>"
        "</channel></rss>"
    )


def _robots_response(body: str = "User-agent: *\nAllow: /\n") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/plain"}, text=body)


def _make_retriever(
    tmp_path: Path,
    source: SourceDefinition,
    *,
    resolver: StaticResolver | None = None,
    policy: RetrievalPolicy | None = None,
    clock: SimulatedClock | None = None,
) -> tuple[SourceRetriever, SqlAlchemyAutomationRepository, Path, HttpxHttpPort]:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_source(source)
    port = HttpxHttpPort()
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repository),
        resolver=resolver or StaticResolver(),
        policy=policy,
        clock=clock or SimulatedClock("2026-09-13T00:00:00+00:00"),
        sleeper=lambda _: None,
    )
    return retriever, repository, workspace, port


def test_200_feed_stores_only_artifact_and_safe_state(tmp_path: Path) -> None:
    source = _source()
    retriever, repository, workspace, port = _make_retriever(tmp_path, source)
    try:
        with respx.mock(assert_all_called=True) as mock:
            robots = mock.get("https://example.com/robots.txt").mock(
                return_value=_robots_response()
            )
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml; charset=utf-8"},
                    text=_feed_body(),
                )
            )
            result = retriever.probe(probe_id="success")

        assert result.result_class is FetchResultClass.SUCCESS
        assert result.request_count == 2
        assert result.candidates[0].url == "https://example.com/article"
        assert result.discovered_candidate_count == 1
        assert result.accepted_candidate_count == 1
        assert result.candidate_truncated is False
        assert result.artifact is not None
        assert result.artifact.sha256 == hashlib.sha256(_feed_body().encode()).hexdigest()
        assert robots.call_count == 1
        assert feed.call_count == 1
        assert result.cursor.last_content_hash == result.artifact.sha256
        assert result.cursor.consecutive_failures == 0
        assert result.attempt.http_summary.response_sha256 == result.artifact.sha256

        artifact_path = workspace / result.artifact.relative_path
        assert artifact_path.read_text(encoding="utf-8") == _feed_body()
        conn = sqlite3.connect(workspace / "state.sqlite3")
        try:
            row = conn.execute(
                "SELECT http_summary, artifact_hash FROM fetch_attempts WHERE attempt_id = ?",
                (result.attempt.attempt_id,),
            ).fetchone()
            assert row is not None
            assert "Update" not in row[0]
            assert "content-type" not in row[0].lower()
            assert row[1] == result.artifact.sha256
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE sha256 = ?", (row[1],)
                ).fetchone()[0]
                == 1
            )
        finally:
            conn.close()
    finally:
        port.close()


def test_unallowlisted_feed_candidate_is_rejected_without_rejecting_source(
    tmp_path: Path,
) -> None:
    source = _source()
    retriever, repository, workspace, port = _make_retriever(tmp_path, source)
    feed_body = _feed_body("https://example.com/allowed#section").replace(
        "</channel>",
        "<item><title>External</title><link>https://third-party.example/article</link></item></channel>",
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=feed_body,
                )
            )
            result = retriever.probe(probe_id="candidate-policy", collect_candidates=True)

        assert result.result_class is FetchResultClass.SUCCESS
        assert result.discovered_candidate_count == 2
        assert result.accepted_candidate_count == 1
        assert result.rejected_candidate_count == 1
        assert result.candidate_rejection_codes == ["host_not_allowlisted"]
        assert [candidate.url for candidate in result.candidates] == ["https://example.com/allowed"]
        assert result.attempt.error_code is None
        assert result.attempt.http_summary.status_code == 200
        assert workspace.joinpath("state.sqlite3").is_file()
    finally:
        repository.close()
        port.close()


def test_feed_article_candidate_is_accepted_and_enclosure_is_ignored(tmp_path: Path) -> None:
    source = _source(
        source_id="nvidia-news-releases",
        seed_url="https://nvidianews.nvidia.com/releases.xml",
        allowed_hosts=["nvidianews.nvidia.com", "blogs.nvidia.com"],
    )
    retriever, repository, _, port = _make_retriever(tmp_path, source)
    feed_body = """<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>NVIDIA update</title>
        <link>https://blogs.nvidia.com/article#section</link>
        <enclosure url="https://iprsoftwaremedia.com/media.mp4" type="video/mp4" />
      </item>
    </channel></rss>"""
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://nvidianews.nvidia.com/robots.txt").mock(
                return_value=_robots_response()
            )
            mock.get("https://nvidianews.nvidia.com/releases.xml").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=feed_body,
                )
            )
            result = retriever.probe(probe_id="nvidia-candidate-policy", collect_candidates=True)

        assert result.result_class is FetchResultClass.SUCCESS
        assert result.discovered_candidate_count == 1
        assert result.accepted_candidate_count == 1
        assert result.rejected_candidate_count == 0
        assert result.candidates[0].url == "https://blogs.nvidia.com/article"
    finally:
        repository.close()
        port.close()


def test_seed_only_probe_skips_candidate_parse_and_candidate_dns(tmp_path: Path) -> None:
    source = _source()
    resolver = StaticResolver()
    retriever, repository, _, port = _make_retriever(tmp_path, source, resolver=resolver)
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body("https://candidate.example/article"),
                )
            )
            result = retriever.probe(probe_id="seed-only", collect_candidates=False)

        assert result.result_class is FetchResultClass.SUCCESS
        assert result.request_count == 2
        assert result.requested_urls == [
            "https://example.com/robots.txt",
            "https://example.com/feed",
        ]
        assert result.candidates == []
        assert result.discovered_candidate_count == 0
        assert result.accepted_candidate_count == 0
        assert result.candidate_truncated is False
        assert {hostname for hostname, _port in resolver.calls} == {"example.com"}
    finally:
        port.close()
        repository.close()


def test_metadata_hash_only_retention_parses_but_does_not_persist_source_body(
    tmp_path: Path,
) -> None:
    source = _source(retention_policy="metadata_hash_only")
    retriever, repository, workspace, port = _make_retriever(tmp_path, source)
    body = _feed_body().encode()
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    content=body,
                )
            )
            result = retriever.probe(probe_id="metadata-only")

        expected_hash = hashlib.sha256(body).hexdigest()
        assert result.result_class is FetchResultClass.SUCCESS
        assert result.artifact is None
        assert result.candidates[0].url == "https://example.com/article"
        assert result.attempt.artifact_hash is None
        assert result.attempt.http_summary.response_sha256 == expected_hash
        assert result.attempt.http_summary.retention_policy == "metadata_hash_only"
        assert result.cursor.last_content_hash == expected_hash
        assert not list((workspace / "artifacts" / "sha256").rglob(expected_hash))
        conn = sqlite3.connect(workspace / "state.sqlite3")
        try:
            assert conn.execute(
                "SELECT artifact_hash FROM fetch_attempts WHERE attempt_id = ?",
                (result.attempt.attempt_id,),
            ).fetchone() == (None,)
            assert conn.execute(
                "SELECT COUNT(*) FROM artifacts WHERE sha256 = ?", (expected_hash,)
            ).fetchone() == (0,)
        finally:
            conn.close()
    finally:
        port.close()
        repository.close()


def test_304_is_successful_no_change_and_sends_cache_headers(tmp_path: Path) -> None:
    source = _source()
    retriever, repository, _, port = _make_retriever(tmp_path, source)
    try:
        prior_hash = "a" * 64
        repository.upsert_cursor(
            __import__("irh.contracts.automation", fromlist=["SourceCursor"]).SourceCursor(
                source_id=source.source_id,
                etag='"v1"',
                last_modified="Sat, 13 Sep 2026 00:00:00 GMT",
                last_success_at="2026-09-12T00:00:00+00:00",
                last_content_hash=prior_hash,
            )
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    304,
                    headers={"etag": '"v1"', "last-modified": "Sun, 14 Sep 2026 00:00:00 GMT"},
                )
            )
            result = retriever.probe(probe_id="no-change")
        assert result.result_class is FetchResultClass.NO_CHANGE
        assert result.artifact is None
        assert result.cursor.last_content_hash == prior_hash
        assert result.cursor.last_success_at == "2026-09-13T00:00:00+00:00"
        assert feed.calls[0].request.headers["if-none-match"] == '"v1"'
        assert feed.calls[0].request.headers["if-modified-since"] == "Sat, 13 Sep 2026 00:00:00 GMT"
    finally:
        port.close()
        repository.close()


def test_robots_snapshot_is_cached_and_rate_limits_source_request(tmp_path: Path) -> None:
    source = _source()
    clock = SimulatedClock("2026-09-13T00:00:00+00:00")
    retriever, repository, _, port = _make_retriever(tmp_path, source, clock=clock)
    sleeps: list[float] = []
    retriever.sleeper = sleeps.append
    robots_body = "User-agent: *\nAllow: /\nCrawl-delay: 3\nRequest-rate: 2/10\n"
    try:
        with respx.mock(assert_all_called=True) as mock:
            robots = mock.get("https://example.com/robots.txt").mock(
                return_value=_robots_response(robots_body)
            )
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            first = retriever.probe(probe_id="robots-cache-first")
        assert first.result_class is FetchResultClass.SUCCESS
        assert first.robots_snapshot is not None
        assert first.robots_snapshot.crawl_delay_seconds == 3.0
        assert first.robots_snapshot.request_rate_requests == 2
        assert first.robots_snapshot.request_rate_seconds == 10
        assert robots.call_count == 1
        assert sleeps == [5.0]
        budget = repository.get_source_request_budget(source.source_id, now=clock.now().isoformat())
        assert budget.next_eligible_at == "2026-09-13T00:00:05+00:00"

        # The robots interval is durable, not only an in-process sleep.  A
        # cached robots body avoids the robots request, but the feed still
        # cannot bypass the persisted next-eligible boundary.
        clock.advance_by(timedelta(seconds=5))
        with respx.mock(assert_all_called=True) as mock:
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body("https://example.com/article-2"),
                )
            )
            second = retriever.probe(probe_id="robots-cache-second")
        assert second.result_class is FetchResultClass.SUCCESS
        assert second.requested_urls == ["https://example.com/feed"]
        assert second.request_count == 1
        assert feed.call_count == 1
        assert second.robots_snapshot == first.robots_snapshot
        assert repository.get_robots_snapshot(source.source_id) == first.robots_snapshot
    finally:
        port.close()
        repository.close()


def test_robots_snapshot_304_reuses_cached_artifact_and_conditional_headers(
    tmp_path: Path,
) -> None:
    source = _source()
    clock = SimulatedClock("2026-09-13T00:00:00+00:00")
    retriever, repository, _, port = _make_retriever(tmp_path, source, clock=clock)
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "text/plain", "etag": '"robots-v1"'},
                    text="User-agent: *\nAllow: /\n",
                )
            )
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            first = retriever.probe(probe_id="robots-304-first")
        assert first.robots_snapshot is not None
        clock.advance_by(timedelta(days=2))
        with respx.mock(assert_all_called=True) as mock:
            robots = mock.get("https://example.com/robots.txt").mock(
                return_value=httpx.Response(304, headers={"etag": '"robots-v1"'})
            )
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    304,
                    headers={"etag": '"feed-v1"'},
                )
            )
            second = retriever.probe(probe_id="robots-304-second")
        assert second.result_class is FetchResultClass.NO_CHANGE
        assert second.robots_snapshot is not None
        assert second.robots_snapshot.artifact_hash == first.robots_snapshot.artifact_hash
        assert robots.calls[0].request.headers["if-none-match"] == '"robots-v1"'
    finally:
        port.close()
        repository.close()


def test_redirect_is_validated_at_each_hop(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(tmp_path, _source())
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(302, headers={"location": "/redirected"})
            )
            final = mock.get("https://example.com/redirected").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            result = retriever.probe(probe_id="redirect")
        assert result.result_class is FetchResultClass.SUCCESS
        assert result.request_count == 3
        assert result.attempt.http_summary.redirect_count == 1
        assert final.call_count == 1
    finally:
        port.close()
        repository.close()


def test_redirect_host_escape_is_rejected_without_following_evil_url(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(tmp_path, _source())
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            seed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(302, headers={"location": "https://evil.example/x"})
            )
            result = retriever.probe(probe_id="host-escape")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "redirect_host_escape"
        assert result.request_count == 2
        assert seed.call_count == 1
    finally:
        port.close()
        repository.close()


@pytest.mark.parametrize(
    ("status", "expected", "error", "retry_after"),
    (
        (408, FetchResultClass.RETRYABLE, "http_408", 60),
        (425, FetchResultClass.RETRYABLE, "http_425", 60),
        (429, FetchResultClass.RETRYABLE, "http_429", 17),
        (503, FetchResultClass.RETRYABLE, "http_503", 60),
        (404, FetchResultClass.FAILED, "http_404", None),
    ),
)
def test_http_statuses_update_cursor_without_fake_no_change(
    tmp_path: Path,
    status: int,
    expected: FetchResultClass,
    error: str,
    retry_after: int | None,
) -> None:
    retriever, repository, _, port = _make_retriever(tmp_path, _source())
    try:
        headers = {"content-type": "text/plain"}
        if status == 429:
            headers["retry-after"] = "17"
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(status, headers=headers, text="not stored")
            )
            result = retriever.probe(probe_id=f"status-{status}")
        assert result.result_class is expected
        assert result.error_code == error
        assert result.cursor.last_success_at is None
        assert result.cursor.consecutive_failures == 1
        assert result.artifact is None
        if retry_after is not None:
            if retry_after == 17:
                assert result.attempt.retry_at == "2026-09-13T00:00:17+00:00"
            else:
                assert result.attempt.retry_at == "2026-09-13T00:01:00+00:00"
        else:
            assert result.attempt.retry_at is None
    finally:
        port.close()
        repository.close()


def test_timeout_is_retryable_and_oversize_is_rejected_before_parser(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(
        tmp_path,
        _source(max_response_bytes=10),
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                side_effect=httpx.ReadTimeout("fixture timeout")
            )
            timeout_result = retriever.probe(probe_id="timeout")
        assert timeout_result.result_class is FetchResultClass.RETRYABLE
        assert timeout_result.error_code == "transport_error"
        assert timeout_result.cursor.next_eligible_at == "2026-09-13T00:01:00+00:00"

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={
                        "content-type": "application/rss+xml",
                        "content-length": "999",
                    },
                    content=_feed_body().encode(),
                )
            )
            oversize_result = retriever.probe(probe_id="oversize")
        assert oversize_result.result_class is FetchResultClass.REJECTED
        assert oversize_result.error_code == "response_oversize"
        assert oversize_result.artifact is None
    finally:
        port.close()
        repository.close()


def test_zero_retry_after_is_honored(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(
        tmp_path, _source(), policy=RetrievalPolicy(robots_cache_ttl_seconds=0)
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    429,
                    headers={"retry-after": "0", "content-type": "text/plain"},
                    text="try later",
                )
            )
            result = retriever.probe(probe_id="zero-retry-after")
        assert result.result_class is FetchResultClass.RETRYABLE
        assert result.attempt.retry_at == "2026-09-13T00:00:00+00:00"
        assert result.attempt.http_summary.retry_after_seconds == 0
    finally:
        port.close()
        repository.close()


def test_invalid_content_type_and_robots_deny_do_not_store_or_fetch_source(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(
        tmp_path, _source(), policy=RetrievalPolicy(robots_cache_ttl_seconds=0)
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(200, headers={"content-type": "text/plain"}, text="x")
            )
            result = retriever.probe(probe_id="bad-content-type")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "invalid_content_type"
        assert result.artifact is None
        assert feed.call_count == 1

        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://example.com/robots.txt").mock(
                return_value=_robots_response("User-agent: *\nDisallow: /\n")
            )
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            denied = retriever.probe(probe_id="robots-deny")
        assert denied.result_class is FetchResultClass.REJECTED
        assert denied.robots_allowed is False
        assert denied.request_count == 1
        assert feed.call_count == 0
    finally:
        port.close()
        repository.close()


@pytest.mark.parametrize(
    "robots_response", (httpx.Response(404), httpx.Response(200, text="bad robots"))
)
def test_robots_failure_fails_closed_before_source_request(
    tmp_path: Path, robots_response: httpx.Response
) -> None:
    retriever, repository, _, port = _make_retriever(tmp_path, _source())
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=robots_response)
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            result = retriever.probe(probe_id=f"robots-failure-{robots_response.status_code}")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "robots_denied_or_unavailable"
        assert result.robots_allowed is False
        assert result.request_count == 1
        assert feed.call_count == 0
    finally:
        port.close()
        repository.close()


def test_robots_transport_failure_fails_closed_before_source_request(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(tmp_path, _source())
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://example.com/robots.txt").mock(
                side_effect=httpx.ReadTimeout("robots timeout")
            )
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            result = retriever.probe(probe_id="robots-timeout")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "robots_denied_or_unavailable"
        assert result.request_count == 1
        assert feed.call_count == 0
    finally:
        port.close()
        repository.close()


def test_budget_rate_and_retry_after_are_deterministic(tmp_path: Path) -> None:
    sleeps: list[float] = []
    clock = __import__("irh.ports.clock", fromlist=["SimulatedClock"]).SimulatedClock(
        "2026-09-13T00:00:00+00:00"
    )
    source = _source()
    retriever, repository, _, port = _make_retriever(
        tmp_path,
        source,
        policy=RetrievalPolicy(
            max_requests_per_probe=1,
            per_host_interval_seconds=5,
            robots_cache_ttl_seconds=0,
        ),
        clock=clock,
    )
    retriever.sleeper = sleeps.append
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            result = retriever.probe(probe_id="budget")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "request_budget_exceeded"
        assert result.request_count == 1
        assert feed.call_count == 0
        assert sleeps == []

        retriever.policy = RetrievalPolicy(per_host_interval_seconds=5, robots_cache_ttl_seconds=0)
        clock.advance_by(timedelta(seconds=5))
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            rate_result = retriever.probe(probe_id="rate")
        assert rate_result.result_class is FetchResultClass.SUCCESS
        assert sleeps == [5.0]
        assert rate_result.cursor.next_eligible_at == "2026-09-13T00:00:10+00:00"
    finally:
        port.close()
        repository.close()


def test_dns_private_ipv6_and_loopback_http_fixture_boundaries(tmp_path: Path) -> None:
    retriever, repository, _, port = _make_retriever(
        tmp_path, _source(), resolver=StaticResolver(("192.168.1.10",))
    )
    try:
        result = retriever.probe(probe_id="private-dns")
        assert result.result_class is FetchResultClass.REJECTED
        assert result.error_code == "dns_private_address"
        assert result.request_count == 0
    finally:
        port.close()
        repository.close()

    source = _source(
        seed_url="http://127.0.0.1/feed",
        allowed_hosts=["127.0.0.1"],
        allow_loopback_http_for_tests=True,
    )
    retriever, repository, _, port = _make_retriever(
        tmp_path / "loopback",
        source,
        resolver=StaticResolver(("127.0.0.1",)),
        policy=RetrievalPolicy(allow_insecure_loopback_http_for_tests=True),
    )
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("http://127.0.0.1/robots.txt").mock(return_value=_robots_response())
            mock.get("http://127.0.0.1/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body("http://127.0.0.1/article"),
                )
            )
            result = retriever.probe(probe_id="loopback")
        assert result.result_class is FetchResultClass.SUCCESS
        assert result.attempt.http_summary.final_url == "http://127.0.0.1/feed"
    finally:
        port.close()
        repository.close()


@pytest.mark.parametrize(
    ("source_type", "content_type", "body", "expected_candidates"),
    (
        (
            "html",
            "text/html",
            "<html><head><title>Index</title></head><body><p>Text</p><a href='/a'>A</a></body></html>",
            1,
        ),
        (
            "sitemap",
            "application/xml",
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/a</loc></url></urlset>',
            1,
        ),
    ),
)
def test_html_and_sitemap_adapters_are_wired_to_retrieval(
    tmp_path: Path,
    source_type: str,
    content_type: str,
    body: str,
    expected_candidates: int,
) -> None:
    source = _source(source_type, seed_url=f"https://example.com/{source_type}")
    retriever, repository, _, port = _make_retriever(tmp_path, source)
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get(f"https://example.com/{source_type}").mock(
                return_value=httpx.Response(200, headers={"content-type": content_type}, text=body)
            )
            result = retriever.probe(probe_id=source_type)
        assert result.result_class is FetchResultClass.SUCCESS
        assert len(result.candidates) == expected_candidates
    finally:
        port.close()
        repository.close()


def test_all_unallowlisted_parsed_followups_are_rejected_without_rejecting_source(
    tmp_path: Path,
) -> None:
    retriever, repository, workspace, port = _make_retriever(tmp_path, _source())
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body("https://evil.example/article"),
                )
            )
            result = retriever.probe(probe_id="parsed-host-escape")
        assert result.result_class is FetchResultClass.SUCCESS
        assert result.error_code is None
        assert result.accepted_candidate_count == 0
        assert result.rejected_candidate_count == 1
        assert result.candidate_rejection_codes == ["host_not_allowlisted"]
        assert result.artifact is not None
        assert (workspace / result.artifact.relative_path).is_file()
    finally:
        port.close()
        repository.close()
