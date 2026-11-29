"""Robots.txt parsing kept separate from HTTP transport and source policy."""

from __future__ import annotations

import math
from dataclasses import dataclass
from urllib.robotparser import RobotFileParser


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    reason: str
    crawl_delay_seconds: float | None = None
    request_rate_requests: int | None = None
    request_rate_seconds: int | None = None


def _rate_limits(
    parser: RobotFileParser, user_agent: str
) -> tuple[float | None, int | None, int | None]:
    crawl_delay_value = parser.crawl_delay(user_agent)
    crawl_delay = (
        float(crawl_delay_value)
        if isinstance(crawl_delay_value, (int, float))
        and math.isfinite(float(crawl_delay_value))
        and crawl_delay_value >= 0
        else None
    )
    request_rate = parser.request_rate(user_agent)
    if request_rate is None:
        return crawl_delay, None, None
    requests = getattr(request_rate, "requests", None)
    seconds = getattr(request_rate, "seconds", None)
    if (
        not isinstance(requests, int)
        or isinstance(requests, bool)
        or requests <= 0
        or not isinstance(seconds, int)
        or isinstance(seconds, bool)
        or seconds <= 0
    ):
        return crawl_delay, None, None
    return crawl_delay, requests, seconds


def parse_robots(data: bytes, *, target_url: str, user_agent: str) -> RobotsDecision:
    """Parse bounded robots bytes and return an explicit allow/deny decision."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")
    malformed_lines = [
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and ":" not in line
    ]
    if malformed_lines:
        return RobotsDecision(False, "robots_parse_failed:malformed_line")
    parser = RobotFileParser()
    try:
        parser.parse(text.splitlines())
        allowed = parser.can_fetch(user_agent, target_url)
        crawl_delay, request_rate_requests, request_rate_seconds = _rate_limits(parser, user_agent)
    except Exception as exc:
        return RobotsDecision(False, f"robots_parse_failed:{exc}")
    return RobotsDecision(
        allowed,
        "allowed" if allowed else "robots_disallow",
        crawl_delay_seconds=crawl_delay,
        request_rate_requests=request_rate_requests,
        request_rate_seconds=request_rate_seconds,
    )
