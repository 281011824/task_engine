"""BATCH-41 R12-P2-3：truthiness/随机确定性与残余健壮性回归。"""

from __future__ import annotations

import random
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.coordination.models import DesiredState  # noqa: E402
from task_engine.tasks.network_task import NetworkTask  # noqa: E402
from task_engine.tasks.weather_task import WeatherTask  # noqa: E402


def test_desired_state_replicas_zero_is_normalized_not_truthiness_swallowed() -> None:
    for raw in (0, "0", -3, None, "not-a-number"):
        state = DesiredState.from_dict({"service": "svc", "replicas": raw})
        assert state.replicas == 1, (raw, state.replicas)
    state = DesiredState.from_dict({"service": "svc", "replicas": 3})
    assert state.replicas == 3


def _network_outcomes(seed: int) -> list[str]:
    task = NetworkTask(
        urls=[],
        simulate_flake=True,
        flake_probability=0.5,
        rng=random.Random(seed),
    )
    outcomes: list[str] = []
    for _ in range(20):
        try:
            task.run_once()
            outcomes.append("ok")
        except RuntimeError:
            outcomes.append("flake")
    return outcomes


def _weather_outcomes(seed: int) -> list[str]:
    task = WeatherTask(
        city="beijing",
        simulate_flake=True,
        flake_probability=0.5,
        rng=random.Random(seed),
    )
    outcomes: list[str] = []
    for _ in range(20):
        try:
            task.run_once()
            outcomes.append(f"ok:{task.last_result['temp']:.6f}")
        except RuntimeError:
            outcomes.append("flake")
    return outcomes


def test_network_task_rng_seed_deterministic() -> None:
    assert _network_outcomes(7) == _network_outcomes(7)


def test_weather_task_rng_seed_deterministic_and_isolated() -> None:
    assert _weather_outcomes(11) == _weather_outcomes(11)


def test_network_task_no_global_random_import_usage() -> None:
    source = (TESTS_DIR.parent / "tasks/network_task.py").read_text("utf-8")
    assert "random.random()" not in source
