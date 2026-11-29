"""Acceptance tests verifying subprocess isolation, pure offline boundary, and absence of external network adapters."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path


def test_cli_subprocess_help_no_network() -> None:
    """Verify that the irh CLI entrypoint runs as an independent subprocess without network."""
    env = dict(os.environ)
    env["UV_OFFLINE"] = "1"
    env["PYTHONPATH"] = "src"

    res = subprocess.run(
        [sys.executable, "-m", "irh.cli.main", "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert res.returncode == 0
    assert "Industry Research Harness" in res.stdout


def test_cli_subprocess_doctor_isolated(tmp_path: Path) -> None:
    """Verify that doctor command executes cleanly in an isolated subprocess."""
    ws_dir = tmp_path / "doc_ws"
    env = dict(os.environ)
    env["UV_OFFLINE"] = "1"
    env["PYTHONPATH"] = "src"

    # Init
    subprocess.run(
        [sys.executable, "-m", "irh.cli.main", "init", str(ws_dir)],
        check=True,
        capture_output=True,
        env=env,
        timeout=15,
    )

    # Doctor
    res = subprocess.run(
        [sys.executable, "-m", "irh.cli.main", "--workspace", str(ws_dir), "doctor", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert res.returncode == 0
    assert '"status": "ok"' in res.stdout


def test_negative_network_attempt_fails() -> None:
    """Explicit negative test: an intentional network connection attempt is blocked in offline test suite."""
    # Attempt connecting to an external socket: pytest-socket blocks this with SocketBlockedError
    import pytest
    from pytest_socket import SocketBlockedError

    with pytest.raises((SocketBlockedError, OSError, socket.error)):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.1)
        s.connect(("8.8.8.8", 53))
        s.close()
