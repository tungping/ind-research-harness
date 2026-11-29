"""Focused offline checks for the trusted SOCKS5 hostname route."""

from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.network_route import NetworkProfileBinding, ProfiledHttpPort
from irh.application.retrieval import SourceRetriever
from irh.application.route_budget import PersistentRouteBudgetLedger, RouteBudgetExceeded
from irh.contracts.automation import SourceDefinition
from irh.contracts.retrieval import RetrievalPolicy
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.retrieval.http import (
    FixtureHttpPort,
    FixtureResponse,
    RetrievalPolicyError,
    validate_source_hostname_target,
)
from irh.ports.retrieval import ValidatedHttpTarget


class _ForbiddenDnsResolver:
    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        del hostname, port
        self.calls += 1
        raise AssertionError("proxy-hostname validation must not call local DNS")


def _source() -> SourceDefinition:
    return SourceDefinition.model_validate(
        {
            "source_id": "official-feed",
            "source_type": "rss",
            "seed_url": "https://example.com/feed",
            "allowed_hosts": ["example.com"],
            "schedule": "manual",
        }
    )


def _proxy_hostname_profile(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                'schema = "irh.network-profile.v1"',
                'profile_id = "proxy-hostname-test-v1"',
                'mode = "socks5"',
                'endpoint_host = "127.0.0.1"',
                "endpoint_port = 7890",
                'dns_mode = "proxy_hostname"',
                "connect_timeout_seconds = 5.0",
                "",
                "[auth]",
                'mode = "none"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_proxy_hostname_validation_skips_local_dns_but_keeps_url_policy() -> None:
    resolver = _ForbiddenDnsResolver()
    source = _source()
    policy = RetrievalPolicy()

    target = validate_source_hostname_target(
        source.seed_url,
        source,
        resolver=resolver,
        policy=policy,
    )

    assert target.addresses == ()
    assert target.resolution_mode == "proxy_hostname"
    assert target.host_header == "example.com"
    assert resolver.calls == 0

    with pytest.raises(RetrievalPolicyError, match="ip_literal_not_allowed"):
        validate_source_hostname_target(
            "https://127.0.0.1/feed",
            source,
            resolver=resolver,
            policy=policy,
        )
    with pytest.raises(RetrievalPolicyError, match="redirect_host_escape"):
        validate_source_hostname_target(
            "https://other.example/feed",
            source,
            resolver=resolver,
            policy=policy,
            initial_url=source.seed_url,
        )
    assert resolver.calls == 0


def test_proxy_hostname_route_event_records_no_fake_dns_evidence(tmp_path: Path) -> None:
    source = _source()
    binding = NetworkProfileBinding.from_path(_proxy_hostname_profile(tmp_path / "profile.toml"))
    fixture = FixtureHttpPort(
        {
            "https://example.com/feed": [
                FixtureResponse(
                    status_code=200,
                    headers={"content-type": "application/rss+xml"},
                    body=b"feed",
                    url="https://example.com/feed",
                )
            ]
        }
    )
    port = ProfiledHttpPort(
        fixture,
        source=source,
        binding=binding,
        route_kind="socks5_http1_proxy_hostname",
    )
    target = ValidatedHttpTarget(
        url=source.seed_url,
        scheme="https",
        hostname="example.com",
        port=443,
        addresses=(),
        resolution_mode="proxy_hostname",
    )

    with port.stream(target, timeout_seconds=1.0) as response:
        assert response.status_code == 200
        assert b"".join(response.iter_bytes()) == b"feed"

    event = port.events[0]
    assert event["dns_mode"] == "proxy_hostname"
    assert event["dns_count"] == 0
    assert event["validated_address_set_sha256"] is None
    assert event["dns_answers_per_check"] is None
    assert event["dns_answer_hashes"] is None
    assert event["selected_target_ip"] is None
    assert event["socks_destination_ip"] is None


def test_retriever_uses_proxy_hostname_validator_for_robots_and_candidates(
    tmp_path: Path,
) -> None:
    source = _source()
    resolver = _ForbiddenDnsResolver()
    fixture = FixtureHttpPort(
        {
            "https://example.com/robots.txt": [
                FixtureResponse(
                    status_code=200,
                    headers={"content-type": "text/plain"},
                    body=b"User-agent: *\nAllow: /\n",
                    url="https://example.com/robots.txt",
                )
            ],
            "https://example.com/feed": [
                FixtureResponse(
                    status_code=200,
                    headers={"content-type": "application/rss+xml"},
                    body=(
                        b'<?xml version="1.0"?><rss version="2.0"><channel>'
                        b"<item><title>Update</title><link>https://example.com/article</link>"
                        b"</item><item><title>Escape</title>"
                        b"<link>https://third-party.example/article</link></item>"
                        b"</channel></rss>"
                    ),
                    url="https://example.com/feed",
                )
            ],
        }
    )
    retriever = SourceRetriever(
        source,
        http_port=fixture,
        artifact_store=ArtifactStore(tmp_path / "workspace"),
        resolver=resolver,
        target_validator=validate_source_hostname_target,
        policy=RetrievalPolicy(),
        sleeper=lambda _seconds: None,
    )

    result = retriever.probe(probe_id="proxy-hostname-no-local-dns")

    assert result.result_class.value == "success", result.error_code
    assert result.requested_urls == [
        "https://example.com/robots.txt",
        "https://example.com/feed",
    ]
    assert result.dns_call_count == 0
    assert result.accepted_candidate_count == 1
    assert result.candidate_rejection_codes == ["host_not_allowlisted"]
    assert resolver.calls == 0


def test_proxy_hostname_route_keeps_route_budget_fail_closed(tmp_path: Path) -> None:
    source = _source()
    binding = NetworkProfileBinding.from_path(_proxy_hostname_profile(tmp_path / "profile.toml"))
    ledger = PersistentRouteBudgetLedger(
        tmp_path / "route-budget.sqlite3",
        run_id="proxy-hostname-prep-01",
        phase="preparation",
        max_legs=1,
    )
    fixture = FixtureHttpPort(
        {
            source.seed_url: [
                FixtureResponse(
                    status_code=200,
                    headers={"content-type": "application/rss+xml"},
                    body=b"feed",
                    url=source.seed_url,
                )
            ]
        }
    )
    port = ProfiledHttpPort(
        fixture,
        source=source,
        binding=binding,
        route_kind="socks5_http1_proxy_hostname",
        budget_ledger=ledger,
    )
    target = ValidatedHttpTarget(
        url=source.seed_url,
        scheme="https",
        hostname="example.com",
        port=443,
        addresses=(),
        resolution_mode="proxy_hostname",
    )

    with port.stream(target, timeout_seconds=1.0) as response:
        assert response.status_code == 200
    with pytest.raises(RouteBudgetExceeded):
        with port.stream(target, timeout_seconds=1.0):
            raise AssertionError("route budget should reject before delegate open")

    assert fixture.requested_urls == [source.seed_url]
    assert ledger.summary()["used_legs"] == 1
