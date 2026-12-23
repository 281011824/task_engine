"""统一配置目录：默认值、校验、任务参数注入与动态注册同步。"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine import ThreadService  # noqa: E402
from task_engine.config import ConfigError, ConfigStore  # noqa: E402
from task_engine.config import store as config_store_module  # noqa: E402
from task_engine.core.params import ParamContractError, TaskParams  # noqa: E402
from task_engine.core.registry import (  # noqa: E402
    ServiceDescriptor,
    build_service_kwargs,
    construct_service,
)


@dataclass(frozen=True)
class DemoParams(TaskParams):
    interval: float = 1.0
    label: str = "demo"


class DemoTask(ThreadService):
    name = "demo_task"
    params_schema = DemoParams

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.interval_seen = self.params.interval

    def run_once(self) -> None:
        self.last_result = {"interval": self.interval_seen}


class StrictTaskLike:
    """只接受 interval：用于验证未知配置参数会被拒绝。"""

    def __init__(self, interval: float = 1.0):
        self.interval = interval


def _write_engine(root: Path, payload: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "engine.json").write_text(json.dumps(payload), encoding="utf-8")


# ------------------------------------------------------------------ 引擎参数
def test_shipped_engine_json_matches_code_defaults() -> None:
    shipped = json.loads(
        (config_store_module.CONFIG_DIR / "engine.json").read_text(encoding="utf-8")
    )

    assert shipped == config_store_module._ENGINE_DEFAULTS


def test_defaults_are_used_when_engine_json_missing(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)

    engine = store.load_engine()

    assert engine["server"]["http_port"] == 8765
    assert engine["runtime"]["tasks_package"] == ["task_engine.tasks"]
    assert engine["panel"]["enabled"] is True


def test_unknown_section_or_key_is_rejected(tmp_path: Path) -> None:
    _write_engine(tmp_path, {"server": {"http_port": 9000}, "oops": {}})
    with pytest.raises(ConfigError, match="未知分组"):
        ConfigStore(tmp_path).load_engine()

    _write_engine(tmp_path, {"server": {"http_prt": 9000}})
    with pytest.raises(ConfigError, match="未知配置项"):
        ConfigStore(tmp_path).load_engine()


def test_type_error_is_rejected(tmp_path: Path) -> None:
    _write_engine(tmp_path, {"server": {"http_port": "9000"}})
    with pytest.raises(ConfigError, match="必须是 int"):
        ConfigStore(tmp_path).load_engine()


def test_parser_defaults_map_flags(tmp_path: Path) -> None:
    _write_engine(
        tmp_path,
        {
            "runtime": {"hot_registry": False, "only": "", "tasks_package": ["a", "b"]},
            "server": {"http_port": 8899},
        },
    )
    defaults = ConfigStore(tmp_path).parser_defaults()

    assert defaults["http_port"] == 8899
    assert defaults["no_hot_registry"] is True  # 反向映射
    assert defaults["only"] is None
    assert defaults["tasks_package"] == ["a", "b"]


# ------------------------------------------------------------------ 任务配置
def test_sync_creates_task_files_with_schema_defaults(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    descriptor = ServiceDescriptor("demo_task", DemoTask, "tests.demo")

    store.sync([], descriptors=[descriptor])

    raw = store.load_task_raw("demo_task")
    assert raw is not None
    assert raw["enabled"] is True
    assert raw["params"] == {"interval": 1.0, "label": "demo"}
    assert raw["execution"] == "thread"
    assert raw["source"] == "discovered"
    registry = store.read_registry()
    assert registry["count"] == 1
    assert registry["tasks"][0]["name"] == "demo_task"


def test_sync_preserves_user_edits_and_updates_metadata(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])
    store.save_task(
        "demo_task", {"enabled": False, "params": {"interval": 2.5}, "note": "本机调试"}
    )

    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])

    raw = store.load_task_raw("demo_task")
    assert raw is not None
    assert raw["enabled"] is False
    assert raw["params"] == {"interval": 2.5}
    assert raw["note"] == "本机调试"
    assert raw["module"] == DemoTask.__module__


def test_save_task_rejects_unknown_key(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])

    with pytest.raises(ConfigError, match="未知配置项"):
        store.save_task("demo_task", {"enable": False})


def test_snapshot_contains_engine_tasks_registry(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])

    snapshot = store.snapshot()

    assert snapshot["engine"]["server"]["http_port"] == 8765
    assert [item["name"] for item in snapshot["tasks"]] == ["demo_task"]
    assert snapshot["registry"]["count"] == 1


# ------------------------------------------------------------------ 参数注入
def test_params_are_injected_through_schema() -> None:
    descriptor = ServiceDescriptor("demo_task", DemoTask, "tests.demo")

    service = construct_service(descriptor, params={"interval": 3.5})

    assert service.interval_seen == 3.5
    assert service.params.label == "demo"


def test_unknown_param_for_strict_task_is_rejected() -> None:
    with pytest.raises(ParamContractError, match="不接受配置参数"):
        build_service_kwargs(StrictTaskLike, params={"nope": 1})  # type: ignore[arg-type]

    kwargs = build_service_kwargs(
        StrictTaskLike,  # type: ignore[arg-type]
        params={"interval": 7},
    )
    assert kwargs["interval"] == 7
