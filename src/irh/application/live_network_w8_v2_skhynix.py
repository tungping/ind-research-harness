"""Versioned W8 live-input binding for the SK hynix source replacement.

This module is deliberately separate from ``live_network.py``.  The original
loader remains bound to the v1 source bytes and continues to reject any other
source configuration.  This binding accepts one exact v2 input digest and the
unchanged v1 SOCKS5 profile; it does not perform network I/O while loading.
"""

from __future__ import annotations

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
from irh.infrastructure.retrieval.http import SystemDnsResolver
from irh.ports.automation import AutomationRepository
from irh.ports.clock import Clock, SystemClock

V2_INPUT_BINDING = "w8-short-54h-v2-skhynix"
V2_SOURCE_CONFIG_SHA256 = "69bc6b7a7f31dd10e2960134d88cf6d1d5c65a321f2d62b4dc6fa37f79667b09"
V2_NETWORK_PROFILE_SHA256 = "0b8d05e6805aa3d5815fd9e96a3f325b51924ba47ca4f76fdf4bc8c23490b086"


def load_w8_v2_skhynix_inputs(
    source_config_path: Path,
    network_profile_path: Path,
) -> tuple[dict[str, Any], str, list[SourceDefinition], NetworkProfileBinding]:
    """Load exactly the v2 SK hynix input pair without opening a transport."""
    config_path = source_config_path.resolve()
    profile_path = network_profile_path.resolve()
    config, config_sha256 = read_config(config_path)
    if config_sha256 != V2_SOURCE_CONFIG_SHA256:
        raise ValueError(
            "W8 v2 SK hynix source config digest does not match the exact bound input: "
            f"{config_sha256}"
        )
    binding = NetworkProfileBinding.from_path(profile_path)
    if binding.sha256 != V2_NETWORK_PROFILE_SHA256:
        raise ValueError(
            "W8 v2 network profile digest does not match the unchanged v1 profile: "
            f"{binding.sha256}"
        )
    if binding.profile.profile_kind != "real":
        raise ValueError("W8 v2 serve requires a real network profile")
    if binding.profile.mode is not NetworkMode.SOCKS5:
        raise ValueError("W8 v2 serve requires the accepted SOCKS5 network route")
    sources = build_sources(config)
    source_ids = [source.source_id for source in sources]
    if source_ids != ["micron-ir-news", "nvidia-news-releases", "sk-hynix-newsroom"]:
        raise ValueError(f"W8 v2 source order/identity mismatch: {source_ids}")
    return config, config_sha256, sources, binding


class LiveNetworkRetrieverFactoryV2Skhynix:
    """Construct the live retrievers only for the exact v2 input binding."""

    input_binding = V2_INPUT_BINDING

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
        config, config_sha256, sources, binding = load_w8_v2_skhynix_inputs(
            source_config_path, network_profile_path
        )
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
            raise ValueError(f"source is not present in the exact v2 config: {source.source_id}")
        if configured.model_dump(mode="json") != source.model_dump(mode="json"):
            raise ValueError(f"persisted source differs from exact v2 config: {source.source_id}")
        return self._retrievers[source.source_id]

    def evidence(self) -> dict[str, Any]:
        """Return binding and route metadata without response contents."""
        return {
            "input_binding": self.input_binding,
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
