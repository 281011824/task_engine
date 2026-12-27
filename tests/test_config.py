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
from task_engine.config.store import validate_registry  # noqa: E402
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


def test_external_command_ttl_is_configurable(tmp_path: Path) -> None:
    _write_engine(tmp_path, {"external": {"command_ttl_seconds": 12.5}})

    settings = ConfigStore(tmp_path).external_settings()

    assert settings["command_ttl_seconds"] == 12.5
    assert settings["heartbeat_interval"] == 5.0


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


# ------------------------------------------------------------------ 敏感信息脱敏（SEC-P1-01）
def test_snapshot_redacts_engine_and_task_secrets(tmp_path: Path) -> None:
    """快照是面板/CLI 的读接口：token、连接串密码、任务参数密钥都不得回显。"""
    store = ConfigStore(tmp_path)
    _write_engine(
        tmp_path,
        {
            "server": {"auth_token": "tok-super-secret"},
            "coordination": {"redis_url": "redis://:p@ssw0rd@127.0.0.1:6379/0"},
        },
    )
    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])
    store.save_task(
        "demo_task", {"params": {"interval": 1.0, "api_token": "task-secret"}}
    )

    text = json.dumps(store.snapshot(), ensure_ascii=False)

    assert "tok-super-secret" not in text
    assert "p@ssw0rd" not in text
    assert "task-secret" not in text
    assert "127.0.0.1:6379" in text  # 主机保留，排障时仍能确认连的是谁
    assert store.snapshot()["engine"]["server"]["auth_token"] == "***"


def test_save_task_restores_redacted_placeholders(tmp_path: Path) -> None:
    """面板「读脱敏视图 → 改别的字段 → 写回」不得把真实密钥写成 ***。"""
    store = ConfigStore(tmp_path)
    store.sync([], descriptors=[ServiceDescriptor("demo_task", DemoTask, "tests.demo")])
    store.save_task(
        "demo_task", {"params": {"interval": 1.0, "api_token": "real-secret"}}
    )

    view = store.load_task_raw("demo_task", redact_sensitive=True)
    assert view is not None
    assert view["params"]["api_token"] == "***"

    view["params"]["interval"] = 2.0
    store.save_task("demo_task", view)

    raw = store.load_task_raw("demo_task")
    assert raw is not None
    assert raw["params"] == {"interval": 2.0, "api_token": "real-secret"}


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


def test_exclude_task_removes_record_and_persists_list(tmp_path) -> None:
    """delete = 删配置记录 + 写 runtime.excluded_tasks（重启/同步都不会复活）。"""
    store = ConfigStore(tmp_path)
    store.ensure_dirs()
    store.save_task("ghost", {"enabled": True})
    assert "ghost" in store.task_names()

    result = store.exclude_task("ghost")

    assert result["excluded_tasks"] == ["ghost"]
    assert "ghost" not in store.task_names()  # 配置记录已删除
    assert store.excluded_tasks() == {"ghost"}
    saved = json.loads((tmp_path / "engine.json").read_text(encoding="utf-8"))
    assert saved["runtime"]["excluded_tasks"] == ["ghost"]


def test_excluded_task_is_not_recreated_by_sync(tmp_path) -> None:
    store = ConfigStore(tmp_path)
    store.ensure_dirs()
    store.exclude_task("ghost")

    class _Ghost(ThreadService):
        name = "ghost"

        def run_once(self):  # pragma: no cover - 不会被调用
            return None

    @dataclass
    class _Desc:
        name: str = "ghost"
        cls: type = _Ghost

    store.sync([], descriptors=[_Desc()], force=True)

    assert "ghost" not in store.task_names()
    assert store.excluded_tasks() == {"ghost"}


def test_registry_records_absolute_entry_and_task_type(tmp_path) -> None:
    """内部任务：entry 是引擎包内的绝对路径，task_type=内部任务。"""
    from task_engine.tasks.counter_task import CounterTask

    store = ConfigStore(tmp_path)
    store.ensure_dirs()

    @dataclass
    class _Desc:
        name: str = "counter"
        cls: type = CounterTask

    registry = store.sync([], descriptors=[_Desc()], force=True)
    entry = registry["tasks"][0]
    assert Path(entry["entry"]).is_absolute()
    assert entry["entry"].endswith("/task_engine/tasks/counter_task.py")
    assert entry["task_type"] == "内部任务"
    assert validate_registry(store._registry_path) == []


def test_registry_marks_outside_engine_as_external(tmp_path) -> None:
    """外部任务：类定义在引擎包之外 → task_type=外部任务。"""
    from task_engine.config.store import TASK_TYPE_EXTERNAL

    store = ConfigStore(tmp_path)
    store.ensure_dirs()

    class _Outside(ThreadService):
        name = "outside"

        def run_once(self):  # pragma: no cover - 不会被调用
            return None

    @dataclass
    class _Desc:
        name: str = "outside"
        cls: type = _Outside

    registry = store.sync([], descriptors=[_Desc()], force=True)
    entry = registry["tasks"][0]
    assert entry["entry"].endswith("tests/test_config.py")
    assert entry["task_type"] == TASK_TYPE_EXTERNAL
    assert validate_registry(store._registry_path) == []


def test_validate_registry_reports_field_and_rule_issues(tmp_path) -> None:
    good = "/opt/plugins/task_engine/tasks/counter_task.py"
    bad = tmp_path / "registry.json"
    bad.write_text(
        json.dumps(
            {
                "count": 3,
                "tasks": [
                    {"name": "ok", "entry": good, "task_type": "内部任务"},
                    {"name": "wrong", "entry": good, "task_type": "外部任务"},
                    {"name": "rel", "entry": "relative/x.py", "task_type": "内部任务"},
                ],
            }
        ),
        encoding="utf-8",
    )
    text = "\n".join(validate_registry(bad))
    assert "与 entry 归属不一致" in text
    assert "必须是绝对路径" in text


def test_validate_registry_rejects_broken_json_and_missing_fields(tmp_path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert validate_registry(broken)

    missing = tmp_path / "missing.json"
    missing.write_text(
        json.dumps(
            {
                "count": 2,
                "tasks": [{"name": "a"}, {"name": "b", "entry": "/nope/x.py"}],
            }
        ),
        encoding="utf-8",
    )
    text = "\n".join(validate_registry(missing))
    assert "缺少入口路径 entry" in text
    assert "task_type 必须是" in text
    assert "文件不存在" in text
