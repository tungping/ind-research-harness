from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.network_route import NetworkProfileBinding, build_profiled_http_port
from irh.application.route_budget import (
    PersistentRouteBudgetLedger,
    RouteBudgetEnded,
    RouteBudgetError,
    RouteBudgetExceeded,
)
from irh.contracts.automation import SourceDefinition
from irh.infrastructure.retrieval.http import FixtureHttpPort, FixtureResponse
from irh.ports.retrieval import ValidatedHttpTarget


def _source() -> SourceDefinition:
    return SourceDefinition.model_validate(
        {
            "source_id": "budget-source",
            "source_type": "rss",
            "seed_url": "https://example.com/feed",
            "allowed_hosts": ["example.com"],
            "schedule": "manual",
        }
    )


def _profile(path: Path) -> NetworkProfileBinding:
    path.write_text(
        "\n".join(
            [
                'schema = "irh.network-profile.v1"',
                'profile_id = "budget-route-v1"',
                'mode = "direct"',
                'dns_mode = "local_pinned"',
                "connect_timeout_seconds = 5.0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return NetworkProfileBinding.from_path(path)


def _target() -> ValidatedHttpTarget:
    return ValidatedHttpTarget(
        url="https://example.com/feed",
        scheme="https",
        hostname="example.com",
        port=443,
        addresses=("93.184.216.34",),
    )


def test_persistent_route_budget_counts_across_ledger_instances(tmp_path: Path) -> None:
    path = tmp_path / "route-budget.sqlite3"
    first = PersistentRouteBudgetLedger(path, run_id="prep-1", phase="preparation", max_legs=2)
    second = PersistentRouteBudgetLedger(path, run_id="prep-1", phase="preparation", max_legs=2)
    first_reservation = first.reserve(
        source_id="source-1",
        target_host="example.com",
        target_url_sha256="a" * 64,
    )
    second_reservation = second.reserve(
        source_id="source-2",
        target_host="example.com",
        target_url_sha256="b" * 64,
    )
    first.finish(first_reservation, succeeded=True, http_status=200)
    second.finish(second_reservation, succeeded=False, error_code="timeout")

    with pytest.raises(RouteBudgetExceeded):
        first.reserve(
            source_id="source-3",
            target_host="example.com",
            target_url_sha256="c" * 64,
        )

    summary = second.summary()
    assert summary["used_legs"] == 2
    assert summary["remaining_legs"] == 0
    assert summary["status_counts"] == {"failed": 1, "succeeded": 1}
    assert summary["within_limit"] is True


def test_route_budget_survives_controlled_restart_and_closes_at_end(tmp_path: Path) -> None:
    path = tmp_path / "route-budget.sqlite3"
    now = ["2026-09-13T10:00:00+00:00"]
    end = "2026-09-13T10:00:10+00:00"

    first = PersistentRouteBudgetLedger(
        path,
        run_id="measurement-1",
        phase="measurement",
        max_legs=3,
        end_utc=end,
        now_fn=lambda: now[0],
    )
    reservation = first.reserve(
        source_id="source-1",
        target_host="example.com",
        target_url_sha256="a" * 64,
    )
    first.finish(reservation, succeeded=True, http_status=200)

    restarted = PersistentRouteBudgetLedger(
        path,
        run_id="measurement-1",
        phase="measurement",
        max_legs=3,
        end_utc=end,
        now_fn=lambda: now[0],
    )
    resumed = restarted.reserve(
        source_id="source-2",
        target_host="example.com",
        target_url_sha256="b" * 64,
    )
    restarted.finish(resumed, succeeded=True, http_status=304)
    assert restarted.summary()["used_legs"] == 2

    now[0] = "2026-09-13T10:00:10+00:00"
    with pytest.raises(RouteBudgetEnded):
        restarted.reserve(
            source_id="source-3",
            target_host="example.com",
            target_url_sha256="c" * 64,
        )

    restarted.close()
    assert restarted.summary()["is_closed"] is True
    with pytest.raises(RouteBudgetError, match="closed"):
        first.reserve(
            source_id="source-4",
            target_host="example.com",
            target_url_sha256="d" * 64,
        )


def test_profiled_port_reserves_before_delegate_and_stops_at_cap(tmp_path: Path) -> None:
    ledger = PersistentRouteBudgetLedger(
        tmp_path / "route-budget.sqlite3",
        run_id="prep-2",
        phase="preparation",
        max_legs=1,
    )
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
    port = build_profiled_http_port(
        _source(),
        _profile(tmp_path / "profile.toml"),
        fixture_port=fixture,
        budget_ledger=ledger,
    )
    with port.stream(_target(), timeout_seconds=1.0) as response:
        assert response.status_code == 200
        assert b"".join(response.iter_bytes()) == b"feed"

    with pytest.raises(RouteBudgetExceeded):
        with port.stream(_target(), timeout_seconds=1.0):
            raise AssertionError("delegate must not open after budget exhaustion")

    assert fixture.requested_urls == ["https://example.com/feed"]
    assert ledger.summary()["used_legs"] == 1


def test_closed_route_budget_rejects_new_reservations(tmp_path: Path) -> None:
    ledger = PersistentRouteBudgetLedger(
        tmp_path / "route-budget.sqlite3",
        run_id="prep-3",
        phase="preparation",
        max_legs=1,
    )
    ledger.close()
    with pytest.raises(RouteBudgetError, match="closed"):
        ledger.reserve(
            source_id="source-1",
            target_host="example.com",
            target_url_sha256="d" * 64,
        )


def test_profiled_port_rejects_new_leg_after_immutable_end_before_delegate(
    tmp_path: Path,
) -> None:
    now = ["2026-09-13T10:00:00+00:00"]
    ledger = PersistentRouteBudgetLedger(
        tmp_path / "route-budget.sqlite3",
        run_id="measurement-end-1",
        phase="measurement",
        max_legs=3,
        end_utc="2026-09-13T10:00:10+00:00",
        now_fn=lambda: now[0],
    )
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
    port = build_profiled_http_port(
        _source(),
        _profile(tmp_path / "profile.toml"),
        fixture_port=fixture,
        budget_ledger=ledger,
    )
    with port.stream(_target(), timeout_seconds=1.0) as response:
        assert response.status_code == 200
    now[0] = "2026-09-13T10:00:10+00:00"
    with pytest.raises(RouteBudgetEnded):
        with port.stream(_target(), timeout_seconds=1.0):
            pass
    assert port.events[-1]["error_code"] == "route_budget_ended"
    assert port.events[-1]["completed"] is True
    assert fixture.requested_urls == ["https://example.com/feed"]
