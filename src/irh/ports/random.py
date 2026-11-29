"""Injectable randomness for deterministic automation tests."""

from __future__ import annotations

import random
from typing import Protocol, runtime_checkable


@runtime_checkable
class RandomSource(Protocol):
    """Small randomness port used for scheduler jitter, never for identities."""

    def uniform(self, lower: float, upper: float) -> float:
        """Return a value in the inclusive floating-point interval."""
        ...


class SystemRandomSource:
    """OS-backed randomness for production scheduling jitter."""

    def __init__(self) -> None:
        self._source = random.SystemRandom()

    def uniform(self, lower: float, upper: float) -> float:
        return self._source.uniform(lower, upper)


class FixedRandomSource:
    """Deterministic source returning a clamped fraction of each interval."""

    def __init__(self, fraction: float = 0.0) -> None:
        if not 0.0 <= fraction <= 1.0:
            raise ValueError("fraction must be between 0 and 1")
        self.fraction = fraction

    def uniform(self, lower: float, upper: float) -> float:
        return lower + (upper - lower) * self.fraction
