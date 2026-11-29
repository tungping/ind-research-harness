"""Pytest configuration and shared fixtures."""

import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest

from irh.ports.clock import SimulatedClock


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Provide an isolated temporary directory cleaned up after test."""
    with tempfile.TemporaryDirectory() as td:
        yield Path(td)


@pytest.fixture
def sim_clock() -> SimulatedClock:
    """Provide a deterministic simulated clock."""
    return SimulatedClock("2026-09-01T00:00:00+00:00")
