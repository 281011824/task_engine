"""HotTaskRegistry（热发现）的两个关键分支：装载成功、坏文件不摧毁已有注册。

refresh 是全仓最高复杂度函数（E 级），此前只有约 21% 覆盖。这里不追求穷举，
只保证"新文件能注册"和"坏文件不会把旧版本顶掉"这两条最容易被改坏的契约。
"""

from __future__ import annotations

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.hot_registry import HotTaskRegistry  # noqa: E402

_VALID = """
from task_engine import ThreadService


class HotOkTask(ThreadService):
    name = "hot_ok"

    def run_once(self):
        return {"hot": True}
"""


def test_refresh_registers_new_file(tmp_path: Path) -> None:
    (tmp_path / "hot_ok.py").write_text(_VALID, encoding="utf-8")
    registry = HotTaskRegistry([tmp_path], package="task_engine.tasks")

    diff = registry.refresh()

    assert diff["scanned"] == 1
    assert [item["name"] for item in diff["added"]] == ["hot_ok"]
    assert registry.resolve("hot_ok") is not None
    assert [rec.name for rec in registry.active_records()] == ["hot_ok"]
    assert registry.stats()["errors"] == 0


def test_broken_file_keeps_previous_active_record(tmp_path: Path) -> None:
    path = tmp_path / "hot_ok.py"
    path.write_text(_VALID, encoding="utf-8")
    registry = HotTaskRegistry([tmp_path], package="task_engine.tasks")
    assert registry.refresh()["added"]

    # 第二次改成语法错误：应记录 error，且旧的 active 记录仍然可用
    path.write_text("class Broken(:\n", encoding="utf-8")
    diff = registry.refresh()

    assert diff["errors"], diff
    assert registry.resolve("hot_ok") is not None
    assert [rec.name for rec in registry.active_records()] == ["hot_ok"]
    assert registry.stats()["errors"] == 1
