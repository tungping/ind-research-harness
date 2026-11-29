"""Explicit network-profile bindings shared by retrieval runners.

The binding is deliberately separate from the W7 source configuration.  A
runner must load and hash the profile independently, then pass the resulting
route to the retriever.  Fixture mode uses the same binding wrapper around a
deterministic HTTP port; it never turns a fixture invocation into live I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from irh.application.network_profile import load_network_profile, redacted_profile_dict
from irh.application.route_budget import (
    PersistentRouteBudgetLedger,
    RouteBudgetEnded,
    RouteBudgetError,
    RouteBudgetExceeded,
    RouteBudgetReservation,
)
from irh.contracts.automation import SourceDefinition
from irh.contracts.network_profile import NetworkMode, NetworkProfile
from irh.infrastructure.retrieval.http import FixtureHttpPort, HttpxHttpPort
from irh.infrastructure.retrieval.socks5_http import Socks5HttpPort
from irh.ports.proxy import PROXY_INCIDENT_CODES, ProxyTransportError
from irh.ports.retrieval import HttpPort, HttpResponse, ValidatedHttpTarget


@dataclass(frozen=True)
class NetworkProfileBinding:
    """A parsed profile plus the digest of the exact source file."""

    path: Path
    profile: NetworkProfile
    sha256: str

    @classmethod
    def from_path(cls, path: Path | str) -> NetworkProfileBinding:
        profile_path = Path(path)
        raw = profile_path.read_bytes()
        profile = load_network_profile(profile_path)
        return cls(
            path=profile_path,
            profile=profile,
            sha256=hashlib.sha256(raw).hexdigest(),
        )

    def evidence(self) -> dict[str, Any]:
        """Return a secret-free, independently hashable profile description."""
        value = redacted_profile_dict(self.profile)
        value.update(
            {
                "path": str(self.path.resolve()),
                "profile_sha256": self.sha256,
            }
        )
        return value


def classify_proxy_incident(error: BaseException) -> str | None:
    """Extract only the stable proxy taxonomy from a transport error."""
    if isinstance(error, ProxyTransportError):
        return error.code
    message = str(error).split(":", 1)[0]
    return message if message in PROXY_INCIDENT_CODES else None


def _phase_for(source: SourceDefinition, target: ValidatedHttpTarget) -> str:
    path = urlsplit(target.url).path.rstrip("/") or "/"
    if path == "/robots.txt":
        return "robots"
    if target.url == source.seed_url:
        return "seed"
    return "redirect"


class _LedgerResponse:
    """Forward one response while recording the bounded body digest."""

    def __init__(self, response: HttpResponse, event: dict[str, Any]) -> None:
        self._response = response
        self._event = event
        self.status_code = response.status_code
        self.headers = response.headers
        self.url = response.url
        self._digest = hashlib.sha256()
        self._body_seen = False

    def iter_bytes(self, chunk_size: int = 65_536) -> Iterator[bytes]:
        for chunk in self._response.iter_bytes(chunk_size=chunk_size):
            self._body_seen = True
            self._digest.update(chunk)
            yield chunk
        self._event["response_sha256"] = self._digest.hexdigest()

    def close(self) -> None:
        self._response.close()

    def finalize(self) -> None:
        # Retrieval consumes bounded responses through iter_bytes.  Empty
        # bodies are still represented by the canonical empty-body digest;
        # a transport exception leaves the field null instead.
        if self._body_seen or self.status_code is not None:
            self._event["response_sha256"] = self._digest.hexdigest()


class ProfiledHttpPort:
    """Attach an explicit profile and bounded route ledger to one HTTP port."""

    def __init__(
        self,
        delegate: HttpPort,
        *,
        source: SourceDefinition,
        binding: NetworkProfileBinding,
        route_kind: str,
        budget_ledger: PersistentRouteBudgetLedger | None = None,
    ) -> None:
        self._delegate = delegate
        self._source = source
        self._binding = binding
        self._route_kind = route_kind
        self._budget_ledger = budget_ledger
        self._counter = 0
        self.events: list[dict[str, Any]] = []

    @property
    def profile(self) -> NetworkProfile:
        return self._binding.profile

    @property
    def binding(self) -> NetworkProfileBinding:
        return self._binding

    @contextmanager
    def stream(
        self,
        target: ValidatedHttpTarget,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float,
    ) -> Iterator[HttpResponse]:
        if target.resolution_mode != self._binding.profile.dns_mode:
            raise ProxyTransportError(
                "proxy_config_invalid",
                "target resolution mode does not match network profile",
            )
        if target.resolution_mode == "proxy_hostname" and target.addresses:
            raise ProxyTransportError(
                "proxy_target_binding_unverified",
                "proxy-hostname target must not carry local DNS answers",
            )
        self._counter += 1
        proxy_hostname = target.resolution_mode == "proxy_hostname"
        addresses = None if proxy_hostname else list(target.addresses)
        address_hash = (
            None
            if proxy_hostname
            else hashlib.sha256("\n".join(target.addresses).encode("ascii")).hexdigest()
        )
        answer_hashes = (
            None
            if proxy_hostname
            else [
                hashlib.sha256("\n".join(target.addresses).encode("ascii")).hexdigest(),
                hashlib.sha256("\n".join(target.addresses).encode("ascii")).hexdigest(),
            ]
        )
        event: dict[str, Any] = {
            "event_id": f"route-{self._source.source_id}-{self._counter:04d}",
            "timestamp_utc": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "phase": _phase_for(self._source, target),
            "source_id": self._source.source_id,
            "target_host": target.hostname,
            "target_url": target.url,
            "target_url_sha256": hashlib.sha256(target.url.encode("utf-8")).hexdigest(),
            "profile_id": self._binding.profile.profile_id,
            "profile_sha256": self._binding.sha256,
            "mode": self._binding.profile.mode.value,
            "dns_mode": self._binding.profile.dns_mode,
            "route_kind": self._route_kind,
            "validated_address_set_sha256": address_hash,
            "dns_answers_per_check": (None if addresses is None else [addresses, list(addresses)]),
            "dns_answer_hashes": answer_hashes,
            "selected_target_ip": (
                None if proxy_hostname or not target.addresses else target.addresses[0]
            ),
            "proxy_peer": None,
            "socks_atyp": None,
            "socks_destination_ip": None,
            "socks_destination_host": None,
            "tls_sni": None,
            "tls_host": None,
            "certificate_hostname": None,
            "http_status": None,
            "response_url": None,
            "response_sha256": None,
            "result_class": None,
            "error_code": None,
            "request_index": self._counter,
            "request_count": 1,
            "dns_count": 0 if proxy_hostname else 2,
            "retry_index": 0,
            "budget_before": {
                "requests": self._counter - 1,
                "request_limit_per_probe": 8,
                "source_daily_request_limit": 10,
            },
            "budget_after": {
                "requests": self._counter,
                "request_limit_per_probe": 8,
                "source_daily_request_limit": 10,
            },
        }
        response: HttpResponse | None = None
        ledger_response: _LedgerResponse | None = None
        reservation: RouteBudgetReservation | None = None
        try:
            if self._budget_ledger is not None:
                reservation = self._budget_ledger.reserve(
                    source_id=self._source.source_id,
                    target_host=target.hostname,
                    target_url_sha256=event["target_url_sha256"],
                )
                event["budget_phase"] = reservation.phase
                event["budget_run_id"] = reservation.run_id
                event["budget_reservation_id"] = reservation.leg_id
                event["budget_before"] = {
                    "route_legs": reservation.used_before,
                    "route_leg_limit": reservation.max_legs,
                }
                event["budget_after"] = {
                    "route_legs": reservation.used_after,
                    "route_leg_limit": reservation.max_legs,
                }
            with self._delegate.stream(
                target,
                headers=headers,
                timeout_seconds=timeout_seconds,
            ) as response:
                event["http_status"] = response.status_code
                event["response_url"] = response.url
                self._copy_transport_metadata(event)
                ledger_response = _LedgerResponse(response, event)
                yield ledger_response
        except RouteBudgetExceeded:
            event["error_code"] = "route_budget_exhausted"
            raise
        except RouteBudgetEnded:
            event["error_code"] = "route_budget_ended"
            raise
        except RouteBudgetError:
            event["error_code"] = "route_budget_error"
            raise
        except ProxyTransportError as exc:
            event["error_code"] = exc.code
            self._copy_transport_metadata(event)
            raise
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            event["error_code"] = classify_proxy_incident(exc) or "transport_error"
            self._copy_transport_metadata(event)
            raise
        finally:
            if ledger_response is not None:
                ledger_response.finalize()
            event["completed"] = response is not None or event["error_code"] is not None
            if reservation is not None and self._budget_ledger is not None:
                self._budget_ledger.finish(
                    reservation,
                    succeeded=response is not None and event["error_code"] is None,
                    http_status=event.get("http_status"),
                    error_code=event.get("error_code"),
                )
            self.events.append(event)

    def _copy_transport_metadata(self, event: dict[str, Any]) -> None:
        """Copy proof fields when the concrete SOCKS port has observed them."""
        for name in (
            "proxy_peer",
            "socks_atyp",
            "socks_destination_ip",
            "socks_destination_host",
            "tls_sni",
            "tls_host",
            "certificate_hostname",
        ):
            value = getattr(self._delegate, name, None)
            if value is not None:
                event[name] = value

    def close(self) -> None:
        self._delegate.close()


def build_profiled_http_port(
    source: SourceDefinition,
    binding: NetworkProfileBinding,
    *,
    fixture_port: FixtureHttpPort | None = None,
    budget_ledger: PersistentRouteBudgetLedger | None = None,
) -> ProfiledHttpPort:
    """Build exactly one explicit route; never fall back between modes."""
    if fixture_port is not None:
        route_kind = f"hermetic_fixture_{binding.profile.mode.value}"
        return ProfiledHttpPort(
            fixture_port,
            source=source,
            binding=binding,
            route_kind=route_kind,
            budget_ledger=budget_ledger,
        )
    if binding.profile.mode is NetworkMode.DIRECT:
        if binding.profile.dns_mode != "local_pinned":
            raise ValueError("direct route requires dns_mode=local_pinned")
        delegate: HttpPort = HttpxHttpPort()
        route_kind = "direct_httpx"
    elif binding.profile.mode is NetworkMode.SOCKS5:
        delegate = Socks5HttpPort(binding.profile)
        route_kind = (
            "socks5_http1_proxy_hostname"
            if binding.profile.dns_mode == "proxy_hostname"
            else "socks5_http1"
        )
    else:  # pragma: no cover - NetworkProfile is closed by contract
        raise ValueError("unsupported network profile mode")
    return ProfiledHttpPort(
        delegate,
        source=source,
        binding=binding,
        route_kind=route_kind,
        budget_ledger=budget_ledger,
    )


def budget_ledger(
    observations: Sequence[Mapping[str, Any]],
    *,
    request_limit_per_probe: int,
    dns_limit_per_probe: int,
    daily_request_limit: int,
) -> dict[str, Any]:
    """Summarize observed request/DNS/source-day budgets without hiding failures."""
    by_source: dict[str, dict[str, int]] = {}
    for observation in observations:
        source_id = observation.get("source_id")
        if not isinstance(source_id, str):
            continue
        row = by_source.setdefault(source_id, {"requests": 0, "dns_resolutions": 0, "probes": 0})
        row["requests"] += int(observation.get("request_count", 0))
        row["dns_resolutions"] += int(observation.get("dns_call_count", 0))
        row["probes"] += 1
    return {
        "request_limit_per_probe": request_limit_per_probe,
        "dns_limit_per_probe": dns_limit_per_probe,
        "source_daily_request_limit": daily_request_limit,
        "sources": by_source,
        "within_bounds": all(
            int(observation.get("request_count", 0)) <= request_limit_per_probe
            and int(observation.get("dns_call_count", 0)) <= dns_limit_per_probe
            for observation in observations
        )
        and all(row["requests"] <= daily_request_limit for row in by_source.values()),
    }
