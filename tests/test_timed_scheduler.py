"""定时窗口回归：未到期不执行，同一窗口不重复，错过窗口显式折叠。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import task_engine.tasks.timed_task as timed_module
from task_engine.tasks.timed_task import TimedTask


class FrozenDateTime(datetime):
    current: datetime = datetime(2026, 1, 1, 14, 10)

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return cls.current.replace(tzinfo=tz)
        return cls.current


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[FrozenDateTime]:
    FrozenDateTime.current = datetime(2026, 1, 1, 14, 10)
    monkeypatch.setattr(timed_module, "datetime", FrozenDateTime)
    return FrozenDateTime


def test_hourly_waits_for_current_day_window_and_ignores_early_polls(clock) -> None:
    task = TimedTask(schedule="hourly", minute_offset=30)

    assert task._next_fire_at == datetime(2026, 1, 1, 14, 30)
    assert task.idle_seconds() == pytest.approx(1200)
    for _ in range(19):
        clock.current += timedelta(seconds=60)
        assert task._should_execute() is False
    assert task._trigger_count == 0
    assert task._next_fire_at == datetime(2026, 1, 1, 14, 30)

    clock.current = datetime(2026, 1, 1, 14, 30)
    assert task._should_execute() is True
    result = task.execute_once()
    assert result["fire_id"] == "2026-01-01T14:30:00.000"
    assert result["trigger_count"] == 1
    assert task._should_execute() is False
    assert task._next_fire_at == datetime(2026, 1, 1, 15, 30)


def test_hourly_after_offset_uses_next_hour(clock) -> None:
    clock.current = datetime(2026, 1, 1, 14, 40)
    task = TimedTask(schedule="hourly", minute_offset=30)
    assert task._next_fire_at == datetime(2026, 1, 1, 15, 30)
    assert task.idle_seconds() == pytest.approx(3000)


@pytest.mark.parametrize(
    ("now", "kwargs", "expected"),
    [
        (
            datetime(2026, 1, 1, 8, 30),
            {"schedule": "daily", "custom_hour": 9, "custom_minute": 0},
            datetime(2026, 1, 1, 9, 0),
        ),
        (
            datetime(2026, 1, 1, 9, 30),
            {"schedule": "daily", "custom_hour": 9, "custom_minute": 0},
            datetime(2026, 1, 2, 9, 0),
        ),
        (
            datetime(2026, 1, 1, 14, 12, 20),
            {"schedule": "every_5_minutes"},
            datetime(2026, 1, 1, 14, 15),
        ),
        (
            datetime(2026, 1, 1, 14, 10, 20),
            {"schedule": "every_minute"},
            datetime(2026, 1, 1, 14, 11),
        ),
    ],
)
def test_initial_window_is_nearest_future(clock, now, kwargs, expected) -> None:
    clock.current = now
    task = TimedTask(**kwargs)
    assert task._next_fire_at == expected
    assert task._should_execute() is False


def test_missed_windows_collapse_to_latest_and_are_observable(clock) -> None:
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(schedule="", interval=10.0)

    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()

    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert result["missed_windows"] == 2
    assert result["misfire_policy"] == "collapse_to_latest"
    assert task._next_fire_at == datetime(2026, 1, 1, 0, 0, 40)
    assert task.snapshot()["schedule"]["missed_windows"] == 2
    assert task.snapshot()["schedule"]["last_fire_id"] == result["fire_id"]


def test_invalid_schedule_parameters_fail_at_construction(clock) -> None:
    with pytest.raises(ValueError, match="interval must be > 0"):
        TimedTask(interval=0)
    with pytest.raises(ValueError, match="minute_offset"):
        TimedTask(schedule="hourly", minute_offset=60)
