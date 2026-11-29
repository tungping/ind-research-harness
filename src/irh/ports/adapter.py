"""External execution adapter port."""

from __future__ import annotations

from typing import Any, Protocol


class ExternalCallAdapter(Protocol):
    """Port for external API or model adapters subject to budget controls."""

    def execute_call(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute a call to the external model or API provider."""
        ...
