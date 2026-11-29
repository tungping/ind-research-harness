"""Controlled failpoints for subprocess crash atomicity and fault-injection testing."""

from __future__ import annotations

import os
import sys


class FailpointTriggered(SystemExit):
    """Raised when a failpoint triggers process termination."""

    pass


def trigger_failpoint(point_name: str) -> None:
    """If IRH_FAILPOINT matches point_name, terminate the process immediately."""
    active_point = os.environ.get("IRH_FAILPOINT")
    if active_point and active_point == point_name:
        sys.stderr.write(f"\n[IRH_FAILPOINT] Triggered crash point: {point_name}\n")
        sys.stderr.flush()
        # Immediate exit simulating an unhandled crash or kill
        os._exit(99)
