"""Validated configuration boundary shared by the W7 command-line runners."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path
from typing import Any

from irh.contracts.automation import SourceDefinition
from irh.contracts.retrieval import validate_contact_user_agent


def read_config(path: Path) -> tuple[dict[str, Any], str]:
    """Read a W7 TOML config and return its parsed value and content digest."""
    raw_bytes = path.read_bytes()
    value = tomllib.loads(raw_bytes.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("W7 config must be a TOML table")
    return value, hashlib.sha256(raw_bytes).hexdigest()


def _as_int(config: dict[str, Any], name: str) -> int:
    value = config.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _as_float(config: dict[str, Any], name: str) -> float:
    value = config.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    return float(value)


def build_sources(config: dict[str, Any]) -> list[SourceDefinition]:
    """Validate the frozen W7 policy and build durable source definitions."""
    if config.get("schema") != "irh.mvp-0.2-w7-shadow.v1":
        raise ValueError("unsupported W7 config schema")
    if config.get("mode") != "shadow":
        raise ValueError("W7 preflight requires mode=shadow")
    if config.get("retention_policy") != "metadata_hash_only":
        raise ValueError("W7 preflight requires metadata_hash_only retention")
    if config.get("external_notifications") != "disabled":
        raise ValueError("W7 preflight requires external_notifications=disabled")

    report_timezone = config.get("report_timezone")
    user_agent = config.get("user_agent")
    if not isinstance(report_timezone, str) or not report_timezone:
        raise ValueError("report_timezone must be a non-empty IANA timezone")
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ValueError("user_agent must be non-empty")
    try:
        user_agent = validate_contact_user_agent(user_agent)
    except ValueError as exc:
        raise ValueError(f"user_agent contact is invalid: {exc}") from exc

    daily_request_limit = _as_int(config, "daily_request_limit")
    max_concurrent_requests = _as_int(config, "max_concurrent_requests")
    minimum_request_interval_seconds = _as_float(config, "minimum_request_interval_seconds")
    windows_required = _as_int(config, "windows_required")
    if daily_request_limit != 10:
        raise ValueError("W7 preflight expects daily_request_limit=10")
    if max_concurrent_requests != 1:
        raise ValueError("W7 preflight expects max_concurrent_requests=1")
    if minimum_request_interval_seconds != 60.0:
        raise ValueError("W7 preflight expects a 60-second source interval")
    if windows_required != 3:
        raise ValueError("W7 shadow acceptance requires three windows")

    raw_sources = config.get("sources")
    if not isinstance(raw_sources, list) or len(raw_sources) < 3:
        raise ValueError("W7 config must contain at least three sources")
    if not all(isinstance(item, dict) for item in raw_sources):
        raise ValueError("each W7 source must be a TOML table")

    sources: list[SourceDefinition] = []
    for raw_source in raw_sources:
        source_data = {
            **raw_source,
            "schedule": "manual",
            "timezone": report_timezone,
            "robots_policy": "fail_closed",
            "redirect_policy": "same_host",
            "retention_policy": "metadata_hash_only",
            "max_concurrent_requests": max_concurrent_requests,
            "minimum_request_interval_seconds": minimum_request_interval_seconds,
            "daily_request_limit": daily_request_limit,
        }
        sources.append(SourceDefinition.model_validate(source_data))

    source_ids = [source.source_id for source in sources]
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("W7 source_id values must be unique")
    if len({source.source_type.value for source in sources}) < 2:
        raise ValueError("W7 preflight requires at least two adapter types")
    return sources
