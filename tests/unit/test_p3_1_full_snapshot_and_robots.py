"""Offline unit tests for P3-1 robots.txt status handling and full-snapshot extraction."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from irh.application.automation_service import AutomationStateService
from irh.application.automation_worker import (
    AutomationWorker,
    OfflineFixtureRetrieverFactory,
    _extract_snapshot_content,
)
from irh.application.live_network import DirectLiveRetrieverFactory
from irh.application.recovery import RecoveryCoordinator
from irh.application.retrieval import SourceRetriever
from irh.application.scheduler import AutomationSchedulerService
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.automation import (
    AutomationSchedule,
    FetchResultClass,
    IncidentDisposition,
    RobotsPolicy,
    SourceCursor,
    SourceDefinition,
    SourceType,
)
from irh.domain.common import ExitCode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import SqlAlchemyAutomationRepository
from irh.infrastructure.retrieval.http import (
    FixtureDnsResolver,
    FixtureHttpPort,
    FixtureResponse,
)
from irh.ports.clock import SimulatedClock
from irh.ports.retrieval import HttpResponse, ValidatedHttpTarget


def _source(source_type: SourceType = SourceType.HTML, **overrides: object) -> SourceDefinition:
    values: dict[str, object] = {
        "source_id": "src-p3-1",
        "source_type": source_type.value,
        "seed_url": "https://example.com/news",
        "allowed_hosts": ["example.com"],
        "schedule": "0 * * * *",
        "retention_policy": "full_snapshot",
    }
    values.update(overrides)
    return SourceDefinition.model_validate(values)


class _TimeoutHttpPort:
    """Minimal HttpPort that raises httpx.ReadTimeout for transport retry tests."""

    @contextmanager
    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> Iterator[HttpResponse]:
        del target, headers, timeout_seconds
        raise httpx.ReadTimeout("robots timed out")
        yield  # pragma: no cover

    def close(self) -> None:
        return None


def _setup_retriever(
    tmp_path: Path,
    source: SourceDefinition,
    responses: Mapping[str, list[FixtureResponse]],
    *,
    http_port: Any | None = None,
    robots_allow_missing_404: bool = False,
    robots_retry_on_5xx: bool = False,
) -> tuple[SourceRetriever, SqlAlchemyAutomationRepository, Path]:
    workspace = tmp_path / "ws"
    init_workspace(workspace)
    repo = SqlAlchemyAutomationRepository(workspace)
    repo.create_source(source)
    clock = SimulatedClock("2026-10-10T00:00:00+00:00")
    port = http_port if http_port is not None else FixtureHttpPort(responses)
    resolver = FixtureDnsResolver({"example.com": ("93.184.216.34",)})
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repo),
        resolver=resolver,
        clock=clock,
        sleeper=lambda _: None,
        robots_allow_missing_404=robots_allow_missing_404,
        robots_retry_on_5xx=robots_retry_on_5xx,
    )
    return retriever, repo, workspace


@pytest.mark.parametrize("status_code", [404, 410])
def test_robots_missing_404_410_allows_when_opted_in_and_caches(
    tmp_path: Path, status_code: int
) -> None:
    source = _source(robots_policy=RobotsPolicy.FAIL_CLOSED)
    html_body = (
        b"<html><head><title>HBM4 Update</title></head>"
        b"<body><script>ignore()</script><article><p>SK hynix ramps HBM4 samples in 2026.</p>"
        b"</article></body></html>"
    )
    robots_url = "https://example.com/robots.txt"
    news_url = "https://example.com/news"
    retriever, repo, _ = _setup_retriever(
        tmp_path,
        source,
        {
            robots_url: [
                FixtureResponse(
                    status_code, {"content-type": "text/plain"}, b"Not Found", robots_url
                )
            ],
            news_url: [
                FixtureResponse(200, {"content-type": "text/html"}, html_body, news_url),
                FixtureResponse(200, {"content-type": "text/html"}, html_body, news_url),
            ],
        },
        robots_allow_missing_404=True,
        robots_retry_on_5xx=True,
    )
    try:
        res1 = retriever.probe(probe_id="probe-1")
        assert res1.result_class is FetchResultClass.SUCCESS
        assert res1.robots_allowed is True
        assert res1.robots_snapshot is not None
        assert res1.robots_snapshot.allowed is True
        assert res1.robots_snapshot.parser_version == "rfc9309.missing_404"
        assert res1.artifact is not None

        # Second probe within cache TTL reuses cached empty robots artifact (only 1 feed HTTP call)
        res2 = retriever.probe(probe_id="probe-2")
        assert res2.result_class is FetchResultClass.SUCCESS
        assert res2.request_count == 1
        assert res2.requested_urls == [news_url]
    finally:
        repo.close()


def test_robots_404_still_fails_when_require_allow_or_flag_disabled(tmp_path: Path) -> None:
    robots_url = "https://example.com/robots.txt"
    # 1. REQUIRE_ALLOW overrides robots_allow_missing_404=True
    src_strict = _source(source_id="src-strict", robots_policy=RobotsPolicy.REQUIRE_ALLOW)
    retriever1, repo1, _ = _setup_retriever(
        tmp_path / "strict",
        src_strict,
        {robots_url: [FixtureResponse(404, {}, b"Not Found", robots_url)]},
        robots_allow_missing_404=True,
    )
    try:
        res1 = retriever1.probe(probe_id="strict-404")
        assert res1.result_class is FetchResultClass.REJECTED
        assert res1.error_code == "robots_denied_or_unavailable"
        assert res1.robots_allowed is False
    finally:
        repo1.close()

    # 2. Legacy default (robots_allow_missing_404=False) preserves W7/W8 fail-closed behavior
    src_legacy = _source(source_id="src-legacy", robots_policy=RobotsPolicy.FAIL_CLOSED)
    retriever2, repo2, _ = _setup_retriever(
        tmp_path / "legacy",
        src_legacy,
        {robots_url: [FixtureResponse(404, {}, b"Not Found", robots_url)]},
        robots_allow_missing_404=False,
    )
    try:
        res2 = retriever2.probe(probe_id="legacy-404")
        assert res2.result_class is FetchResultClass.REJECTED
        assert res2.error_code == "robots_denied_or_unavailable"
    finally:
        repo2.close()


@pytest.mark.parametrize("status_code", [401, 403])
def test_robots_401_403_rejected_and_disables_source_in_recovery(
    tmp_path: Path, status_code: int
) -> None:
    source = _source()
    robots_url = "https://example.com/robots.txt"
    news_url = "https://example.com/news"
    retriever, repo, _ = _setup_retriever(
        tmp_path,
        source,
        {
            robots_url: [
                FixtureResponse(
                    status_code, {"content-type": "text/plain"}, b"Forbidden", robots_url
                )
            ],
            news_url: [FixtureResponse(200, {"content-type": "text/html"}, b"ok", news_url)],
        },
        robots_allow_missing_404=True,
        robots_retry_on_5xx=True,
    )
    try:
        res = retriever.probe(probe_id=f"robots-{status_code}")
        assert res.result_class is FetchResultClass.REJECTED
        assert res.error_code == "robots_forbidden"
        assert res.robots_allowed is False
        assert res.requested_urls == [robots_url]

        decision = RecoveryCoordinator(repo).classify(
            attempt=res.attempt,
            cursor=SourceCursor(source_id=source.source_id),
            now=SimulatedClock("2026-10-10T00:00:05+00:00").now(),
        )
        assert decision.disposition is IncidentDisposition.PAUSE
        assert decision.disable_source is True
        assert decision.pause_task is True
        assert decision.taxonomy in {"http_permission_denied", "robots_permission_denied"}
    finally:
        repo.close()


def test_robots_503_429_and_timeout_become_retryable_when_opted_in(tmp_path: Path) -> None:
    source = _source()
    robots_url = "https://example.com/robots.txt"
    retriever, repo, _ = _setup_retriever(
        tmp_path,
        source,
        {
            robots_url: [
                FixtureResponse(
                    503, {"content-type": "text/plain"}, b"Service Unavailable", robots_url
                ),
                FixtureResponse(429, {"Retry-After": "120"}, b"Too Many Requests", robots_url),
            ],
        },
        robots_allow_missing_404=True,
        robots_retry_on_5xx=True,
    )
    engine = RecoveryCoordinator(repo)
    now = SimulatedClock("2026-10-10T00:01:00+00:00").now()
    try:
        res_503 = retriever.probe(probe_id="robots-503")
        assert res_503.result_class is FetchResultClass.RETRYABLE
        assert res_503.error_code == "robots_http_503"
        assert res_503.attempt.http_summary.status_code == 503
        d503 = engine.classify(attempt=res_503.attempt, cursor=res_503.cursor, now=now)
        assert d503.disposition is IncidentDisposition.RETRY
        assert d503.disable_source is False

        res_429 = retriever.probe(probe_id="robots-429")
        assert res_429.result_class is FetchResultClass.RETRYABLE
        assert res_429.error_code == "robots_http_429"
        assert res_429.attempt.http_summary.retry_after_seconds == 120
        d429 = engine.classify(attempt=res_429.attempt, cursor=res_429.cursor, now=now)
        assert d429.disposition is IncidentDisposition.RETRY
        assert d429.taxonomy == "http_429_rate_limited"
    finally:
        repo.close()

    # Transport timeout on robots.txt -> FetchResultClass.RETRYABLE ("robots_transport_error")
    retriever_to, repo_to, _ = _setup_retriever(
        tmp_path / "timeout",
        source,
        {},
        http_port=_TimeoutHttpPort(),
        robots_allow_missing_404=True,
        robots_retry_on_5xx=True,
    )
    try:
        res_to = retriever_to.probe(probe_id="robots-timeout")
        assert res_to.result_class is FetchResultClass.RETRYABLE
        assert res_to.error_code == "robots_transport_error"
        dto = RecoveryCoordinator(repo_to).classify(
            attempt=res_to.attempt, cursor=res_to.cursor, now=now
        )
        assert dto.disposition is IncidentDisposition.RETRY
        assert dto.taxonomy == "transport_retry"
    finally:
        repo_to.close()


def test_robots_disallow_still_fails_closed_even_when_flags_enabled(tmp_path: Path) -> None:
    source = _source()
    robots_url = "https://example.com/robots.txt"
    retriever, repo, _ = _setup_retriever(
        tmp_path,
        source,
        {
            robots_url: [
                FixtureResponse(
                    200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /\n", robots_url
                )
            ],
        },
        robots_allow_missing_404=True,
        robots_retry_on_5xx=True,
    )
    try:
        res = retriever.probe(probe_id="disallow-all")
        assert res.result_class is FetchResultClass.REJECTED
        assert res.error_code == "robots_denied_or_unavailable"
        assert res.robots_allowed is False
    finally:
        repo.close()


def test_extract_snapshot_content_strips_html_noise_and_formats_rss() -> None:
    html = (
        b"<html><head><title>Memory Brief &amp; Note</title></head>"
        b"<body><script>var secret=1;</script><p>Micron expands HBM3E yield to 80%.</p>"
        b"</body></html>"
    )
    text, title = _extract_snapshot_content(html, SourceType.HTML, fallback_title="fallback")
    assert "Micron expands HBM3E yield to 80%." in text
    assert "var secret" not in text
    assert title == "Memory Brief & Note"

    rss = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>Semiconductor Wire</title>"
        b"<item><title>CoWoS Expansion</title><link>https://example.com/cowos</link>"
        b"<summary>TSMC adds capacity.</summary></item></channel></rss>"
    )
    rss_text, rss_title = _extract_snapshot_content(rss, SourceType.RSS, fallback_title="fallback")
    assert "CoWoS Expansion" in rss_text
    assert "TSMC adds capacity." in rss_text
    assert rss_title == "Semiconductor Wire"


def test_worker_full_snapshot_archives_clean_normalized_text_to_state(tmp_path: Path) -> None:
    workspace = tmp_path / "worker_ws"
    init_workspace(workspace)
    repo = SqlAlchemyAutomationRepository(workspace)
    clock = SimulatedClock("2026-10-10T01:00:00+00:00")

    source = _source(retention_policy="full_snapshot")
    repo.create_source(source)
    schedule = AutomationSchedule(
        schedule_id="sched-p3",
        topic_id="semiconductors-chips-memory",
        trigger_rule="0 * * * *",
        timezone="UTC",
    )
    repo.create_schedule(schedule)

    html_article = (
        "<html><head><title>Foundry Daily</title></head><body>"
        "<style>.hidden{display:none}</style>"
        "<article><p>CoWoS-L packaging capacity rises 40% YoY in 2026.</p>"
        "<p>ABT substrate lead times stabilize at 14 weeks.</p></article>"
        "</body></html>"
    )
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(
        json.dumps(
            {
                "dns": {"example.com": ["93.184.216.34"]},
                "responses": {
                    "https://example.com/robots.txt": {
                        "status_code": 404,
                        "headers": {"content-type": "text/plain"},
                        "body": "Not Found",
                    },
                    "https://example.com/news": {
                        "status_code": 200,
                        "headers": {"content-type": "text/html"},
                        "body": html_article,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    try:
        AutomationSchedulerService(repository=repo, clock=clock).tick(at=clock.now())
        factory = OfflineFixtureRetrieverFactory(
            workspace,
            repository=repo,
            fixture_path=fixture_path,
            clock=clock,
            robots_allow_missing_404=True,
            robots_retry_on_5xx=True,
        )
        worker = AutomationWorker(repository=repo, retriever_factory=factory, clock=clock)
        summary = worker.run_once()
        assert summary.completed_count == 1
        assert summary.downloaded_artifact_count == 1

        store = ArtifactStore(workspace)
        with sqlite3.connect(workspace / "state.sqlite3") as conn:
            snaps = conn.execute(
                "SELECT source_id, raw_hash, normalized_hash, provenance FROM source_snapshots"
            ).fetchall()
            obs = conn.execute("SELECT text_hash FROM observations").fetchall()
        assert len(snaps) == 1
        assert len(obs) == 1
        assert obs[0][0] == snaps[0][2]
        norm_bytes = store.retrieve(snaps[0][2])
        norm_text = norm_bytes.decode("utf-8")
        assert "CoWoS-L packaging capacity rises 40% YoY in 2026." in norm_text
        assert "<script" not in norm_text and "<style" not in norm_text
    finally:
        repo.close()


def test_direct_live_factory_and_cli_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "cli_ws"
    init_workspace(ws)
    repo = SqlAlchemyAutomationRepository(ws)
    try:
        factory = DirectLiveRetrieverFactory(ws, repository=repo)
        src = _source()
        retriever = factory(src)
        assert retriever.robots_allow_missing_404 is True
        assert retriever.robots_retry_on_5xx is True
        ev = factory.evidence()
        assert ev["mode"] == "direct_live_full_snapshot"
        assert ev["robots_allow_missing_404"] is True
        assert ev["robots_retry_on_5xx"] is True
        factory.close()
    finally:
        repo.close()

    runner = CliRunner()
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    res_no_optin = runner.invoke(
        app,
        ["--workspace", str(ws), "automation", "serve", "--once", "--direct-live", "--json"],
    )
    assert res_no_optin.exit_code == int(ExitCode.REJECTED)
    assert "real_execution_not_opted_in" in res_no_optin.stdout

    monkeypatch.setenv("IRH_REAL_EXECUTION", "1")
    fixture_file = tmp_path / "empty_fixture.json"
    fixture_file.write_text('{"responses": {}}', encoding="utf-8")
    res_conflict = runner.invoke(
        app,
        [
            "--workspace",
            str(ws),
            "automation",
            "serve",
            "--once",
            "--direct-live",
            "--fixture",
            str(fixture_file),
            "--json",
        ],
    )
    assert res_conflict.exit_code == int(ExitCode.REJECTED)
    assert "serve_modes_conflict" in res_conflict.stdout

    # CLI offline fixture serve with --robots-allow-404 succeeds on robots 404 + HTML 200
    ws_serve = tmp_path / "cli_serve_404"
    init_workspace(ws_serve)
    repo_s = SqlAlchemyAutomationRepository(ws_serve)
    try:
        repo_s.create_source(_source(source_id="src-cli-404", retention_policy="full_snapshot"))
        repo_s.create_schedule(
            AutomationSchedule(
                schedule_id="sched-cli-404",
                topic_id="semiconductors-chips-memory",
                trigger_rule="0 * * * *",
                timezone="UTC",
            )
        )
    finally:
        repo_s.close()

    serve_fixture = tmp_path / "serve_404_fixture.json"
    serve_fixture.write_text(
        json.dumps(
            {
                "dns": {"example.com": ["93.184.216.34"]},
                "responses": {
                    "https://example.com/robots.txt": {
                        "status_code": 404,
                        "headers": {"content-type": "text/plain"},
                        "body": "Missing",
                    },
                    "https://example.com/news": {
                        "status_code": 200,
                        "headers": {"content-type": "text/html"},
                        "body": "<html><head><title>CLI</title></head><body><p>TSMC CoWoS ramp.</p></body></html>",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    res_ok = runner.invoke(
        app,
        [
            "--workspace",
            str(ws_serve),
            "automation",
            "serve",
            "--once",
            "--fixture",
            str(serve_fixture),
            "--robots-allow-404",
            "--json",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.stdout
    payload = json.loads(res_ok.stdout)
    assert payload["worker"]["completed_count"] == 1
    assert payload["worker"]["downloaded_artifact_count"] == 1
