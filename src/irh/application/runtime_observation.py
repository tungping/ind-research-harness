"""Small append-only runtime observations for operational evidence."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class RuntimeObservationLog:
    """Write one fsynced JSON object per runtime boundary event."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if not self.path.parent.is_dir():
            raise ValueError(f"runtime observation parent does not exist: {self.path.parent}")

    def record(self, event: str, **fields: Any) -> None:
        event_name = event.strip()
        if not event_name:
            raise ValueError("runtime observation event must not be empty")
        payload: dict[str, Any] = {
            "schema_version": "mvp-0.2-w8-runtime-observation.v1",
            "observed_at_utc": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "event": event_name,
            **fields,
        }
        encoded = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        try:
            with self.path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise RuntimeError(f"runtime observation log is unavailable: {self.path}") from exc
