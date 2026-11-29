"""Explicit live-network retrieval wiring for the W8 preparation boundary.

This module only assembles the already accepted W7 policy and route
implementations.  It does not create schedules, windows, or research-model
calls.  Callers must pass both frozen inputs; there is no fixture fallback in
this factory.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from irh.application.automation_service import AutomationStateService
from irh.application.network_route import (
    NetworkProfileBinding,
    ProfiledHttpPort,
    build_profiled_http_port,
)
from irh.application.retrieval import SourceRetriever
from irh.application.route_budget import PersistentRouteBudgetLedger
from irh.application.w7_config import build_sources, read_config
from irh.contracts.automation import SourceDefinition
from irh.contracts.network_profile import NetworkMode
from irh.contracts.retrieval import RetrievalPolicy
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.retrieval.http import HttpxHttpPort, SystemDnsResolver
from irh.ports.automation import AutomationRepository
from irh.ports.clock import Clock, SystemClock

W8_SOURCE_CONFIG_SHA256 = "5e5dc6dc268244baee7954555559373c6aafc47efeec3c3b008cacc8e593f48f"
W8_NETWORK_PROFILE_SHA256 = "0b8d05e6805aa3d5815fd9e96a3f325b51924ba47ca4f76fdf4bc8c23490b086"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_w8_frozen_inputs(
    source_config_path: Path,
    network_profile_path: Path,
) -> tuple[dict[str, Any], str, list[SourceDefinition], NetworkProfileBinding]:
    """Load and validate the exact W8-PREP source and route inputs."""
    config_path = source_config_path.resolve()
    profile_path = network_profile_path.resolve()
    config, config_sha256 = read_config(config_path)
    if config_sha256 != W8_SOURCE_CONFIG_SHA256:
        raise ValueError(
            f"W8 source config digest does not match the frozen v4 input: {config_sha256}"
        )
    binding = NetworkProfileBinding.from_path(profile_path)
    if binding.sha256 != W8_NETWORK_PROFILE_SHA256:
        raise ValueError(
            f"W8 network profile digest does not match the frozen real profile: {binding.sha256}"
        )
    if binding.profile.profile_kind != "real":
        raise ValueError("W8 serve requires a real network profile")
    if binding.profile.mode is not NetworkMode.SOCKS5:
        raise ValueError("W8 serve requires the accepted SOCKS5 network route")
    sources = build_sources(config)
    return config, config_sha256, sources, binding


class LiveNetworkRetrieverFactory:
    """Build production retrievers only after explicit paired input checks."""

    def __init__(
        self,
        workspace_path: Path,
        *,
        repository: AutomationRepository,
        source_config_path: Path,
        network_profile_path: Path,
        clock: Clock | None = None,
        route_budget_ledger: PersistentRouteBudgetLedger | None = None,
    ) -> None:
        self.workspace_path = workspace_path
        self.repository = repository
        self.clock = clock or SystemClock()
        (
            config,
            config_sha256,
            sources,
            binding,
        ) = load_w8_frozen_inputs(source_config_path, network_profile_path)
        self.config = config
        self.config_sha256 = config_sha256
        self.source_config_path = Path(source_config_path).resolve()
        self.network_profile_path = Path(network_profile_path).resolve()
        self.binding = binding
        self.route_budget_ledger = route_budget_ledger
        self.sources = {source.source_id: source for source in sources}
        self.policy = RetrievalPolicy(
            user_agent=str(config["user_agent"]).strip(),
            max_response_header_value_length=8_192,
        )
        state_service = AutomationStateService(repository)
        self._ports: dict[str, ProfiledHttpPort] = {}
        self._retrievers: dict[str, SourceRetriever] = {}
        for source in sources:
            port = build_profiled_http_port(
                source,
                binding,
                budget_ledger=route_budget_ledger,
            )
            self._ports[source.source_id] = port
            self._retrievers[source.source_id] = SourceRetriever(
                source,
                http_port=port,
                artifact_store=ArtifactStore(workspace_path),
                state_service=state_service,
                resolver=SystemDnsResolver(),
                policy=self.policy,
                clock=self.clock,
            )

    def __call__(self, source: SourceDefinition) -> SourceRetriever:
        configured = self.sources.get(source.source_id)
        if configured is None:
            raise ValueError(f"source is not present in the frozen W8 config: {source.source_id}")
        if configured.model_dump(mode="json") != source.model_dump(mode="json"):
            raise ValueError(f"persisted source differs from frozen W8 config: {source.source_id}")
        return self._retrievers[source.source_id]

    def evidence(self) -> dict[str, Any]:
        """Return bounded route/config metadata without response contents."""
        return {
            "mode": "live_socks5",
            "source_config_path": str(self.source_config_path),
            "source_config_sha256": self.config_sha256,
            "network_profile_path": str(self.network_profile_path),
            "network_profile_sha256": self.binding.sha256,
            "profile_id": self.binding.profile.profile_id,
            "profile_kind": self.binding.profile.profile_kind,
            "route_kind": "socks5_http1",
            "source_ids": sorted(self.sources),
            "external_notifications": "disabled",
            "research_executor_calls": 0,
            "route_request_count": sum(len(port.events) for port in self._ports.values()),
            "route_event_counts": {
                source_id: len(port.events) for source_id, port in sorted(self._ports.items())
            },
            "route_budget": (
                self.route_budget_ledger.summary()
                if self.route_budget_ledger is not None
                else None
            ),
        }

    def close(self) -> None:
        for port in self._ports.values():
            port.close()


class DirectLiveRetrieverFactory:
    """Build general-purpose direct-HTTPS retrievers for workspace automation sources."""

    def __init__(
        self,
        workspace_path: Path,
        *,
        repository: AutomationRepository,
        user_agent: str = "irh/0.5 (+https://github.com/ind-research-harness)",
        clock: Clock | None = None,
        robots_allow_missing_404: bool = True,
        robots_retry_on_5xx: bool = True,
        policy: RetrievalPolicy | None = None,
    ) -> None:
        self.workspace_path = workspace_path
        self.repository = repository
        self.clock = clock or SystemClock()
        self.robots_allow_missing_404 = robots_allow_missing_404
        self.robots_retry_on_5xx = robots_retry_on_5xx
        self.policy = policy or RetrievalPolicy(
            user_agent=user_agent,
            max_response_header_value_length=8_192,
        )
        self._state_service = AutomationStateService(repository)
        self._artifact_store = ArtifactStore(workspace_path)
        self._ports: dict[str, HttpxHttpPort] = {}

    def __call__(self, source: SourceDefinition) -> SourceRetriever:
        port = self._ports.get(source.source_id)
        if port is None:
            port = HttpxHttpPort()
            self._ports[source.source_id] = port
        return SourceRetriever(
            source,
            http_port=port,
            artifact_store=self._artifact_store,
            state_service=self._state_service,
            resolver=SystemDnsResolver(),
            policy=self.policy,
            clock=self.clock,
            robots_allow_missing_404=self.robots_allow_missing_404,
            robots_retry_on_5xx=self.robots_retry_on_5xx,
        )

    def evidence(self) -> dict[str, Any]:
        """Return bounded route metadata without exposing response contents."""
        return {
            "mode": "direct_live_full_snapshot",
            "robots_allow_missing_404": self.robots_allow_missing_404,
            "robots_retry_on_5xx": self.robots_retry_on_5xx,
            "user_agent": self.policy.user_agent,
            "source_ids": sorted(self._ports),
        }

    def close(self) -> None:
        for port in self._ports.values():
            port.close()
        self._ports.clear()
