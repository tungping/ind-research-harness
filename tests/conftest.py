"""Pytest configuration and shared fixtures."""

import os
import shutil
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


@pytest.fixture(scope="session", autouse=True)
def _ensure_offline_provider_cli_stubs() -> Generator[None, None, None]:
    """Provide fail-closed PATH stubs when external CLI binaries are absent in clean CI."""
    needed = [name for name in ("codex", "opencode", "cline") if shutil.which(name) is None]
    if not needed:
        yield
        return

    old_path = os.environ.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="irh_cli_stubs_") as tmp_dir:
        stub_dir = Path(tmp_dir)
        for name in needed:
            stub = stub_dir / name
            stub.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
            stub.chmod(0o755)
        os.environ["PATH"] = f"{old_path}{os.pathsep}{stub_dir}" if old_path else str(stub_dir)
        try:
            yield
        finally:
            os.environ["PATH"] = old_path
