from __future__ import annotations

import json
from pathlib import Path

from irh.application.runtime_observation import RuntimeObservationLog


def test_runtime_observation_log_is_append_only_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "runtime.jsonl"
    path.parent.mkdir()
    log = RuntimeObservationLog(path)

    log.record("scheduler_ready", active_schedule_count=1)
    log.record("window_persistence_result", created_window_count=1, window_ids=["window-1"])

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in rows] == [
        "scheduler_ready",
        "window_persistence_result",
    ]
    assert rows[0]["active_schedule_count"] == 1
    assert rows[1]["window_ids"] == ["window-1"]
