"""``create`` 与 ``scaffold.py init`` 测试：目录、配置、六层结构与运行形态。

运行（在 task_engine 目录）::

    PYTHONPATH=.. python3 -m pytest tests/test_create_resources.py -q
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = TESTS_DIR.parent
if str(ENGINE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT.parent))

from task_engine import cli as engine_cli  # noqa: E402
from task_engine.scaffold import cli as scaffold_cli  # noqa: E402
from task_engine.scaffold import config_file  # noqa: E402
from task_engine.scaffold.cli import create_main  # noqa: E402

# (资源类型, 默认目录名, 配置文件, 默认执行形态, 任务载体)
RESOURCE_CASES = [
    ("project", "projects", "project.cfg", "external", "process"),
    ("module", "modules", "module.cfg", "inline", "process"),
    ("task", "tasks", "task.cfg", "inline", "auto"),
]

# 脚手架必须严格具备的六层模块
CORE_PACKAGES = ("input", "services", "data", "tasks", "workflow", "output")


def unique_name(prefix: str = "create_res") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把默认父目录改到 tmp，避免污染真实 packages/。"""
    monkeypatch.setattr(scaffold_cli, "ENGINE_PARENT", tmp_path)
    return tmp_path


def init_resource(root: Path) -> None:
    """在资源目录内执行 ``python3 scaffold.py init``。"""
    proc = subprocess.run(
        [sys.executable, "scaffold.py", "init"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    ("resource", "folder", "config_name", "execution", "carrier"), RESOURCE_CASES
)
def test_create_writes_only_config_and_script(
    workspace: Path,
    resource: str,
    folder: str,
    config_name: str,
    execution: str,
    carrier: str,
) -> None:
    """创建后目录内只允许配置文件与脚手架脚本两类文件。"""
    name = unique_name(resource)
    assert create_main([resource, "--name", name]) == 0

    root = workspace / "packages" / folder / name
    assert sorted(item.name for item in root.iterdir()) == sorted(
        [config_name, "scaffold.py"]
    )


@pytest.mark.parametrize(
    ("resource", "folder", "config_name", "execution", "carrier"), RESOURCE_CASES
)
def test_init_generates_layered_resource(
    workspace: Path,
    resource: str,
    folder: str,
    config_name: str,
    execution: str,
    carrier: str,
) -> None:
    name = unique_name(resource)
    assert create_main([resource, "--name", name]) == 0

    root = workspace / "packages" / folder / name
    init_resource(root)

    cfg = config_file.load_file(root / config_name)
    assert cfg["resource"] == resource
    assert cfg["execution"] == execution
    assert cfg["input_topic"] == f"{name}.input"
    assert cfg["output_topic"] == f"{name}.output"

    # 六层模块必须齐全，且各自有实现文件而不是空包
    for package in CORE_PACKAGES:
        assert (root / package / "__init__.py").is_file(), package
    assert (root / "input" / "subscriber.py").is_file()
    assert (root / "services" / "bus.py").is_file()
    assert (root / "data" / "models.py").is_file()
    assert (root / "workflow" / "pipeline.py").is_file()
    assert (root / "services" / "policy.py").is_file()
    assert (root / "output" / "publisher.py").is_file()
    assert (root / "tasks" / "demo_task.py").is_file()

    # 运行形态：project 独立进程（run.py），module/task 依附引擎（app.py）
    if resource == "project":
        assert (root / "run.py").is_file()
        assert not (root / "app.py").exists()
    else:
        assert (root / "app.py").is_file()
        assert not (root / "run.py").exists()
        assert (root / "services" / "extension.py").is_file()

    task_file = (root / "tasks" / "demo_task.py").read_text(encoding="utf-8")
    assert f'execution = "{carrier}"' in task_file

    publisher = (root / "output" / "publisher.py").read_text(encoding="utf-8")
    expected_publish = "True" if resource == "task" else "False"
    assert f"PUBLISH_OUTPUT = {expected_publish}" in publisher

    for path in root.rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_init_streaming_task_uses_input_module(workspace: Path) -> None:
    name = unique_name("stream")
    assert create_main(["task", "--name", name, "--mode", "streaming"]) == 0

    root = workspace / "packages" / "tasks" / name
    init_resource(root)

    task_file = (root / "tasks" / "demo_task.py").read_text(encoding="utf-8")
    assert "def step(self)" in task_file
    assert "get_pipeline" in task_file
    test_file = (root / "tests" / "test_demo_task.py").read_text(encoding="utf-8")
    assert f'assert status["topic"] == "{name}.input"' in test_file


def test_scaffold_check_reports_mountable_services(workspace: Path) -> None:
    """`scaffold.py check` 必须能在不启动引擎的情况下证明可挂载。"""
    name = unique_name("check")
    assert create_main(["module", "--name", name]) == 0
    root = workspace / "packages" / "modules" / name
    init_resource(root)

    proc = subprocess.run(
        [sys.executable, "scaffold.py", "check"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "可挂载" in proc.stdout
    assert f"{name}_demo" in proc.stdout


def test_init_rejects_blank_message_topics(workspace: Path) -> None:
    """init 读到空话题必须失败：空话题意味着消息链路没接上。"""
    name = unique_name("blank")
    assert create_main(["module", "--name", name]) == 0
    root = workspace / "packages" / "modules" / name
    config_path = root / "module.cfg"
    lines = []
    for line in config_path.read_text(encoding="utf-8").splitlines():
        if line.startswith(("input =", "output =")):
            line = line.split("=", 1)[0].rstrip() + " ="
        lines.append(line)
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "scaffold.py", "init"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode != 0
    assert "不能为空" in proc.stderr
    assert not (root / "config.py").exists()


def test_init_requires_explicit_command(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """裸跑 scaffold.py 必须提示 ``init``，不能静默生成。"""
    name = unique_name("noinit")
    assert create_main(["module", "--name", name]) == 0
    root = workspace / "packages" / "modules" / name

    proc = subprocess.run(
        [sys.executable, "scaffold.py"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode != 0
    assert "scaffold.py init" in proc.stderr
    assert not (root / "config.py").exists()
    assert sorted(item.name for item in root.iterdir()) == [
        "module.cfg",
        "scaffold.py",
    ]


def test_create_accepts_auto_reliable_transport(workspace: Path) -> None:
    name = unique_name("reliable")
    assert (
        create_main(
            [
                "task",
                "--name",
                name,
                "--transport",
                "auto",
                "--guarantee",
                "reliable",
                "--redis-url",
                "redis://127.0.0.1:6379/4",
                "--redis-group",
                "reliable-workers",
            ]
        )
        == 0
    )

    root = workspace / "packages" / "tasks" / name
    cfg = config_file.load_file(root / "task.cfg")
    assert cfg["transport"] == "auto"
    assert cfg["guarantee"] == "reliable"
    assert cfg["redis_url"] == "redis://127.0.0.1:6379/4"
    assert cfg["redis_group"] == "reliable-workers"

    init_resource(root)
    transport = (root / "services" / "transport.py").read_text(encoding="utf-8")
    assert "create_bus" in transport
    assert '"backend": settings.transport' in transport
    assert "settings.redis_group.strip() or " in transport


def test_create_custom_dir(workspace: Path) -> None:
    name = unique_name("custom")
    target = workspace / "elsewhere"
    assert create_main(["module", "--name", name, "--dir", str(target)]) == 0

    assert (target / name / "module.cfg").is_file()
    init_resource(target / name)
    assert (target / name / "app.py").is_file()


def test_create_dry_run_writes_nothing(workspace: Path) -> None:
    name = unique_name("dry")
    assert create_main(["project", "--name", name, "--dry-run"]) == 0

    assert not (workspace / "packages").exists()


def test_init_is_idempotent_and_preserves_config(workspace: Path) -> None:
    name = unique_name("idem")
    assert create_main(["task", "--name", name]) == 0
    root = workspace / "packages" / "tasks" / name
    config_path = root / "task.cfg"
    edited = config_path.read_text(encoding="utf-8") + "# 用户手工注释\n"
    config_path.write_text(edited, encoding="utf-8")

    init_resource(root)
    init_resource(root)

    assert config_path.read_text(encoding="utf-8") == edited
    assert (root / "workflow" / "pipeline.py").is_file()


def test_create_requires_resource_type(capsys: pytest.CaptureFixture[str]) -> None:
    assert create_main([]) == 2
    assert "缺少资源类型" in capsys.readouterr().err


def test_create_requires_name(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create_main(["module"]) == 2
    assert "缺少资源名" in capsys.readouterr().err


def test_create_rejects_invalid_name(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create_main(["project", "--name", "Bad-Name"]) == 2
    assert "name" in capsys.readouterr().err


def test_project_rejects_streaming_mode(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """独立进程形态没有共享事件总线，streaming 必须拒绝而不是假装可用。"""
    assert (
        create_main(["project", "--name", unique_name("p"), "--mode", "streaming"]) == 2
    )
    assert "事件总线" in capsys.readouterr().err


def test_module_rejects_streaming_mode(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """module 的任务载体是 process，子进程里的主题收不到引擎事件，必须拒绝。"""
    assert (
        create_main(["module", "--name", unique_name("m"), "--mode", "streaming"]) == 2
    )
    assert "process 载体" in capsys.readouterr().err


def test_unknown_resource_is_rejected() -> None:
    with pytest.raises(SystemExit):
        create_main(["widget", "--name", "demo"])


def test_inline_resources_are_discoverable(workspace: Path) -> None:
    """module / task 的资源包必须能被引擎按 ``--tasks-package`` 发现。"""
    from task_engine.core.registry import discover_services

    for resource, carrier in (("module", "process"), ("task", "auto")):
        name = unique_name(f"load_{resource}")
        assert create_main([resource, "--name", name]) == 0
        init_resource(workspace / "packages" / f"{resource}s" / name)

        parent = str(workspace / "packages" / f"{resource}s")
        if parent not in sys.path:
            sys.path.insert(0, parent)
        try:
            descriptors = discover_services(f"{name}.tasks")
        finally:
            sys.path.remove(parent)

        assert [item.name for item in descriptors] == [f"{name}_demo"]
        assert descriptors[0].cls.execution == carrier


def test_engine_cli_routes_create(workspace: Path) -> None:
    name = unique_name("routed")
    assert engine_cli.main(["create", "project", "--name", name]) == 0

    root = workspace / "packages" / "projects" / name
    assert sorted(item.name for item in root.iterdir()) == [
        "project.cfg",
        "scaffold.py",
    ]


def test_engine_cli_rejects_deprecated_new_project(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert engine_cli.main(["new-project", "--name", "demo"]) == 2

    err = capsys.readouterr().err
    assert "已废弃" in err
    assert "create project" in err
