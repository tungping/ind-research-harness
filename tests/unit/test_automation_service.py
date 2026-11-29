"""Unit tests for the W1 application service boundary."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from irh.application.automation_service import AutomationStateService
from irh.contracts.automation import AutomationSchedule
from irh.ports.automation import AutomationConflictError, AutomationRepository


def _schedule(version: int = 1) -> AutomationSchedule:
    return AutomationSchedule(
        schedule_id="schedule-1",
        topic_id="topic-1",
        trigger_rule="0 * * * *",
        version=version,
    )


def test_service_validates_and_delegates_schedule_cas() -> None:
    repository = Mock(spec=AutomationRepository)
    repository.update_schedule.return_value = _schedule(version=2)
    service = AutomationStateService(repository)

    updated = service.update_schedule(_schedule(version=2), expected_version=1)

    assert updated == _schedule(version=2)
    repository.update_schedule.assert_called_once_with(_schedule(version=2), expected_version=1)

    with pytest.raises(AutomationConflictError, match="exactly expected_version"):
        service.update_schedule(_schedule(version=3), expected_version=1)

    assert repository.update_schedule.call_count == 1
