"""Offline tests for explicit profile-to-retrieval route wiring."""

from __future__ import annotations

from pathlib import Path

from irh.application.network_route import (
    NetworkProfileBinding,
    budget_ledger,
    build_profiled_http_port,
    classify_proxy_incident,
)
from irh.contracts.automation import SourceDefinition
from irh.infrastructure.retrieval.http import FixtureHttpPort, FixtureResponse
from irh.ports.proxy import ProxyTransportError
from irh.ports.retrieval import ValidatedHttpTarget


def _source() -> SourceDefinition:
    return SourceDefinition.model_validate(
        {
            "source_id": "source-1",
            "source_type": "rss",
            "seed_url": "https://example.com/feed",
            "allowed_hosts": ["example.com"],
            "schedule": "manual",
        }
    )


def _profile(path: Path, *, mode: str = "socks5") -> Path:
    content = [
        'schema = "irh.network-profile.v1"',
        'profile_id = "route-test-v1"',
        f'mode = "{mode}"',
    ]
    if mode == "socks5":
        content.extend(
            [
                'endpoint_host = "127.0.0.1"',
                "endpoint_port = 1080",
            ]
        )
    content.extend(
        [
            'dns_mode = "local_pinned"',
            "connect_timeout_seconds = 5.0",
        ]
    )
    if mode == "socks5":
        content.extend(["", "[auth]", 'mode = "none"'])
    path.write_text("\n".join(content) + "\n", encoding="utf-8")
    return path


def test_fixture_proxy_route_records_profile_without_opening_socket(tmp_path: Path) -> None:
    binding = NetworkProfileBinding.from_path(_profile(tmp_path / "profile.toml"))
    fixture = FixtureHttpPort(
        {
            "https://example.com/feed": [
                FixtureResponse(
                    200,
                    {"content-type": "application/rss+xml"},
                    b"feed",
                    "https://example.com/feed",
                )
            ]
        }
    )
    port = build_profiled_http_port(_source(), binding, fixture_port=fixture)
    target = ValidatedHttpTarget(
        url="https://example.com/feed",
        scheme="https",
        hostname="example.com",
        port=443,
        addresses=("93.184.216.34",),
    )

    with port.stream(target, timeout_seconds=1.0) as response:
        assert response.status_code == 200
        assert b"".join(response.iter_bytes()) == b"feed"
    port.close()

    assert port.events[0]["route_kind"] == "hermetic_fixture_socks5"
    assert port.events[0]["profile_id"] == "route-test-v1"
    assert port.events[0]["proxy_peer"] is None
    assert port.events[0]["socks_atyp"] is None


def test_profile_hash_is_the_exact_file_hash_and_proxy_errors_are_classified(
    tmp_path: Path,
) -> None:
    path = _profile(tmp_path / "profile.toml", mode="direct")
    binding = NetworkProfileBinding.from_path(path)
    import hashlib

    assert binding.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    error = ProxyTransportError("proxy_auth_failed", "credentials were rejected")
    assert classify_proxy_incident(error) == "proxy_auth_failed"


def test_budget_ledger_keeps_probe_and_source_day_denominators() -> None:
    ledger = budget_ledger(
        [
            {
                "source_id": "source-1",
                "request_count": 2,
                "dns_call_count": 4,
            },
            {
                "source_id": "source-1",
                "request_count": 1,
                "dns_call_count": 2,
            },
        ],
        request_limit_per_probe=8,
        dns_limit_per_probe=1024,
        daily_request_limit=10,
    )

    assert ledger["sources"]["source-1"] == {
        "requests": 3,
        "dns_resolutions": 6,
        "probes": 2,
    }
    assert ledger["within_bounds"] is True
