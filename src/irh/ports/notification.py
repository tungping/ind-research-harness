"""Narrow transport port for bounded outbound webhook notifications."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from irh.ports.retrieval import ValidatedHttpTarget


@dataclass(frozen=True)
class WebhookResponse:
    """The bounded response metadata needed by notification recovery."""

    status_code: int
    headers: Mapping[str, str]
    url: str


class WebhookPort(Protocol):
    """POST one already validated, allowlisted notification target."""

    def post(
        self,
        target: ValidatedHttpTarget,
        *,
        body: bytes,
        headers: Mapping[str, str],
        timeout_seconds: float,
    ) -> WebhookResponse:
        """Send bounded bytes and return bounded response metadata."""


# The longer name reads better at call sites while keeping a concise port name
# for integrations that already use ``*Port`` terminology.
WebhookTransport = WebhookPort
