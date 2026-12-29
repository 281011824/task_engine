"""脚手架测试：模板完整性、优先级、校验、生成结果、引擎可发现。"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = TESTS_DIR.parent
if str(ENGINE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT.parent))

from task_engine.core.registry import discover_services  # noqa: E402
from task_engine.scaffold import cli as scaffold_cli  # noqa: E402
from task_engine.scaffold import config_file, generator  # noqa: E402
from task_engine.scaffold.cli import main as scaffold_main  # noqa: E402
from task_engine.scaffold.spec import (  # noqa: E402
    ProjectSpec,
    spec_defaults,
    validate,
)


def unique_name(prefix: str = "scaffold_proj") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


MINIMAL_CONFIG = """
[project]
name = cfg_proj
tasks = alpha, beta
tick_interval = 2.5

[messages]
input = cfg_proj.input
output = cfg_proj.output

[engine]
http_port = 9101
api_port = 9102
"""


# --------------------------------------------------------------- 配置模板
def test_template_declares_every_field(tmp_path: Path) -> None:
    path = config_file.write_template(tmp_path / "project.cfg")

    values = config_file.load_file(path)

    # 模板必须覆盖 ProjectSpec 的全部字段（name 在 spec 里没有默认值）
    assert set(values) == set(spec_defaults()) | {"name"}


def test_template_defaults_match_spec_defaults(tmp_path: Path) -> None:
    path = config_file.write_template(tmp_path / "project.cfg")

    values = config_file.load_file(path)

    for field, default in spec_defaults().items():
        assert values[field] == default, f"[{field}] 模板默认值与 ProjectSpec 不一致"


def test_template_has_comments_for_every_key(tmp_path: Path) -> None:
    path = config_file.write_template(tmp_path / "project.cfg")
    text = path.read_text(encoding="utf-8")

    for key in (
        "name",
        "dir",
        "tasks",
        "mode",
        "tick_interval",
        "http_port",
        "api_port",
    ):
        assert "# " in text
        assert f"\n{key} = " in text
    assert "# 取值：" in text  # 每个参数都写了取值范围


def test_write_template_refuses_to_overwrite(tmp_path: Path) -> None:
    path = write(tmp_path / "project.cfg", "[project]\nname = x\n")

    with pytest.raises(config_file.ConfigError, match="已存在"):
        config_file.write_template(path)

    assert config_file.write_template(path, overwrite=True) == path


def test_unknown_key_and_section_are_reported(tmp_path: Path) -> None:
    path = write(
        tmp_path / "bad.cfg",
        "[project]\nname = demo\nnope = 1\n\n[weird]\nx = 1\n",
    )

    with pytest.raises(config_file.ConfigError) as excinfo:
        config_file.load_file(path)

    message = " ".join(excinfo.value.errors)
    assert "nope" in message and "weird" in message


def test_invalid_values_name_the_key(tmp_path: Path) -> None:
    path = write(
        tmp_path / "bad.cfg",
        "[project]\nname = demo\nmode = tick\n\n[engine]\nhttp_port = abc\n"
        "[components]\ntests = maybe\n",
    )

    with pytest.raises(config_file.ConfigError) as excinfo:
        config_file.load_file(path)

    message = " ".join(excinfo.value.errors)
    assert "http_port" in message
    assert "tests" in message


# --------------------------------------------------------------- 生成与优先级
def test_generates_expected_tree(tmp_path: Path) -> None:
    name = unique_name()
    code = scaffold_main(
        ["--name", name, "--dir", str(tmp_path), "--tasks", "alpha,beta"]
    )

    assert code == 0
    root = tmp_path / name
    expected = {
        "config.py",
        "app.py",
        "__init__.py",
        "__main__.py",
        "project.cfg",
        "Makefile",
        "README.md",
        "pyproject.toml",
        "requirements.txt",
        "services/runtime.py",
        "services/health.py",
        "services/bus.py",
        "services/transport.py",
        "services/policy.py",
        "services/extension.py",
        "input/subscriber.py",
        "data/models.py",
        "data/store.py",
        "workflow/pipeline.py",
        "output/publisher.py",
        "tasks/base.py",
        "tasks/alpha_task.py",
        "tasks/beta_task.py",
        "tests/conftest.py",
        "scripts/smoke.py",
    }
    assert expected <= {
        # Windows 上 str(Path) 是反斜杠，比较前统一成正斜杠
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_generated_python_files_compile(tmp_path: Path) -> None:
    name = unique_name()
    assert scaffold_main(["--name", name, "--dir", str(tmp_path)]) == 0

    for path in (tmp_path / name).rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_generated_project_is_discoverable(tmp_path: Path) -> None:
    name = unique_name()
    assert (
        scaffold_main(["--name", name, "--dir", str(tmp_path), "--tasks", "alpha,beta"])
        == 0
    )

    parent = str(tmp_path)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    descriptors = discover_services(f"{name}.tasks")

    assert [item.name for item in descriptors] == [f"{name}_alpha", f"{name}_beta"]


def test_cli_overrides_config_per_key(tmp_path: Path) -> None:
    name = unique_name()
    cfg = write(tmp_path / "project.cfg", MINIMAL_CONFIG.replace("cfg_proj", name))

    code = scaffold_main(
        ["--config", str(cfg), "--dir", str(tmp_path), "--http-port", "9201"]
    )

    assert code == 0
    generated = (tmp_path / name / "config.py").read_text(encoding="utf-8")
    assert "DEFAULT_HTTP_PORT = 9201" in generated  # 命令行覆盖
    assert "DEFAULT_API_PORT = 9102" in generated  # 配置文件生效
    assert "DEFAULT_TICK_INTERVAL = 2.5" in generated
    tasks = (tmp_path / name / "project.cfg").read_text(encoding="utf-8")
    assert "tasks = alpha, beta" in tasks


def test_reliable_cli_options_flow_into_generated_config(tmp_path: Path) -> None:
    name = unique_name("reliable_cli")
    code = scaffold_main(
        [
            "--name",
            name,
            "--dir",
            str(tmp_path),
            "--transport",
            "auto",
            "--guarantee",
            "reliable",
            "--redis-url",
            "redis://127.0.0.1:6379/2",
            "--redis-group",
            "workers",
        ]
    )

    assert code == 0
    cfg = config_file.load_file(tmp_path / name / "project.cfg")
    assert cfg["transport"] == "auto"
    assert cfg["guarantee"] == "reliable"
    assert cfg["redis_url"] == "redis://127.0.0.1:6379/2"
    assert cfg["redis_group"] == "workers"
    generated = (tmp_path / name / "config.py").read_text(encoding="utf-8")
    assert '"GUARANTEE": "guarantee"' in generated
    assert '"REDIS_URL": "redis_url"' in generated
    assert '"REDIS_GROUP": "redis_group"' in generated


def test_config_requires_message_topics(tmp_path: Path, capsys) -> None:
    """配置文件里 input/output 为空必须拒绝：空话题等于消息链路没接上。"""
    name = unique_name()
    cfg = write(
        tmp_path / "project.cfg",
        MINIMAL_CONFIG.replace("cfg_proj", name)
        .replace(f"input = {name}.input", "input =")
        .replace(f"output = {name}.output", "output ="),
    )

    assert scaffold_main(["--config", str(cfg), "--dir", str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert "输入订阅消息名" in err and "不能为空" in err


def test_workflow_and_policy_demo_are_wired(tmp_path: Path) -> None:
    """空脚手架必须把「输入 → 工作流 → 输出」与可复用服务接好。"""
    name = unique_name("wired")
    assert (
        scaffold_main(["--name", name, "--dir", str(tmp_path), "--tasks", "demo"]) == 0
    )
    root = tmp_path / name

    pipeline = (root / "workflow" / "pipeline.py").read_text(encoding="utf-8")
    assert "def run_cycle" in pipeline
    assert "consume(" in pipeline and "complete(" in pipeline
    task = (root / "tasks" / "demo_task.py").read_text(encoding="utf-8")
    assert "def tick(self, records" in task
    assert "get_policy()" in task
    assert (root / "services" / "policy.py").is_file()


def test_streaming_mode_generates_bus_and_streaming_base(tmp_path: Path) -> None:
    name = unique_name()
    assert (
        scaffold_main(
            [
                "--name",
                name,
                "--dir",
                str(tmp_path),
                "--tasks",
                "ingest",
                "--mode",
                "streaming",
            ]
        )
        == 0
    )

    root = tmp_path / name
    assert (root / "services" / "bus.py").is_file()
    assert (root / "input" / "subscriber.py").is_file()
    assert "StreamingTask" in (root / "tasks" / "base.py").read_text(encoding="utf-8")
    task_file = (root / "tasks" / "ingest_task.py").read_text(encoding="utf-8")
    assert "def step(self)" in task_file
    assert f"/{name}/status" in (root / "services" / "extension.py").read_text(
        encoding="utf-8"
    )


def test_optional_components_can_be_disabled(tmp_path: Path) -> None:
    name = unique_name()
    code = scaffold_main(
        [
            "--name",
            name,
            "--dir",
            str(tmp_path),
            "--without-tests",
            "--without-scripts",
            "--without-readme",
            "--without-gitignore",
        ]
    )

    assert code == 0
    root = tmp_path / name
    assert not (root / "tests").exists()
    assert not (root / "scripts").exists()
    assert not (root / "README.md").exists()
    assert (root / "Makefile").is_file()


# --------------------------------------------------- 执行形态：inline / external
def test_inline_is_default_and_uses_app_entry(tmp_path: Path) -> None:
    name = unique_name("inline")
    assert scaffold_main(["--name", name, "--dir", str(tmp_path)]) == 0

    root = tmp_path / name
    assert (root / "app.py").is_file()
    assert (root / "services" / "extension.py").is_file()
    assert not (root / "run.py").exists()
    assert not (root / "client.py").exists()
    assert "execution = inline" in (root / "project.cfg").read_text(encoding="utf-8")


def test_external_generation_creates_runner_and_client(tmp_path: Path) -> None:
    name = unique_name("external")
    code = scaffold_main(
        ["--name", name, "--dir", str(tmp_path), "--execution", "external"]
    )

    assert code == 0
    root = tmp_path / name
    # 外部形态：不启动引擎，因此没有 app.py / extension.py，改由 run.py + client.py 承担
    assert (root / "run.py").is_file()
    assert (root / "client.py").is_file()
    assert not (root / "app.py").exists()
    assert not (root / "services" / "extension.py").exists()

    config = (root / "config.py").read_text(encoding="utf-8")
    assert "DEFAULT_ENGINE_URL" in config
    assert "DEFAULT_HEARTBEAT_INTERVAL" in config

    task_file = (root / "tasks" / "demo_task.py").read_text(encoding="utf-8")
    assert 'execution = "process"' in task_file

    makefile = (root / "Makefile").read_text(encoding="utf-8")
    assert "$(PY) run.py" in makefile
    assert ".runtime/external.pid" in makefile

    entry = (root / "__main__.py").read_text(encoding="utf-8")
    assert f"from {name}.run import main" in entry

    cfg = config_file.load_file(root / "project.cfg")
    assert cfg["execution"] == "external"


def test_external_generated_python_compiles(tmp_path: Path) -> None:
    name = unique_name("externalsrc")
    assert (
        scaffold_main(
            ["--name", name, "--dir", str(tmp_path), "--execution", "external"]
        )
        == 0
    )

    for path in (tmp_path / name).rglob("*.py"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_external_rejects_streaming_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = scaffold_main(
        [
            "--name",
            unique_name("extstream"),
            "--dir",
            str(tmp_path),
            "--execution",
            "external",
            "--mode",
            "streaming",
        ]
    )

    assert code == 2
    assert "事件总线" in capsys.readouterr().err


# --------------------------------------------------------------- 校验与交互
@pytest.mark.parametrize(
    ("argv", "expect"),
    [
        (["--name", "Bad-Name"], "name"),
        (["--name", "task_engine"], "保留名"),
        (["--name", "demo", "--tasks", "base"], "保留名"),
        (["--name", "demo", "--tasks", "a,a"], "重复"),
        (["--name", "demo", "--http-port", "9000", "--api-port", "9000"], "不能相同"),
        (["--name", "demo", "--tick-interval", "0.01"], "tick_interval"),
        (["--name", "demo", "--tasks", ""], "任务名"),
    ],
)
def test_invalid_arguments_exit_2(
    argv: list[str], expect: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """参数错误返回 2，并且错误信息指向具体键。"""
    assert scaffold_main(argv) == 2
    captured = capsys.readouterr()
    assert expect in captured.err


def test_non_empty_target_needs_overwrite(tmp_path: Path) -> None:
    name = unique_name()
    target = tmp_path / name
    target.mkdir()
    write(target / "keep.txt", "x")

    assert scaffold_main(["--name", name, "--dir", str(tmp_path)]) == 2
    assert (
        scaffold_main(["--name", name, "--dir", str(tmp_path), "--with-overwrite"]) == 0
    )
    assert (target / "keep.txt").read_text(encoding="utf-8") == "x"  # 不删用户文件


def test_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = unique_name()

    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--dry-run"]) == 0

    assert not (tmp_path / name).exists()
    assert "config.py" in capsys.readouterr().out


def test_init_config_prints_to_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert scaffold_main(["--init-config", "-", "--name", "demo_x"]) == 0

    out = capsys.readouterr().out
    assert "[project]" in out and "tick_interval" in out
    assert "name = demo_x" in out  # 名字已预填


def test_init_config_writes_file(tmp_path: Path) -> None:
    target = tmp_path / "project.cfg"

    assert scaffold_main(["--init-config", str(target)]) == 0

    assert target.is_file()
    assert config_file.load_file(target)["name"] == "demo_project"


# --------------------------------------------------- 两步流程：先配置，后生成代码
def test_init_config_creates_pending_project_only(tmp_path: Path) -> None:
    """裸 --init-config：只建目录 + project.cfg + 就地生成入口，不生成业务代码。"""
    name = unique_name("pending")

    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--init-config"]) == 0

    root = tmp_path / name
    files = sorted(p.name for p in root.iterdir())
    assert files == ["project.cfg", "scaffold.py"]
    assert config_file.load_file(root / "project.cfg")["name"] == name


def test_in_place_runner_generates_project_from_its_own_dir(tmp_path: Path) -> None:
    """改完配置后在项目目录里 `python3 scaffold.py init` 就地生成全部代码。"""
    name = unique_name("inplace")
    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--init-config"]) == 0
    root = tmp_path / name

    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    first = subprocess.run(
        [sys.executable, "scaffold.py", "init"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert (root / "__main__.py").is_file()
    assert (root / "tasks").is_dir()
    assert (root / "workflow" / "pipeline.py").is_file()
    assert config_file.load_file(root / "project.cfg")["name"] == name

    # 二次执行：已存在文件保留而不是报错，配置不被覆盖
    second = subprocess.run(
        [sys.executable, "scaffold.py", "init"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "已跳过" in second.stdout


def test_in_place_runner_forwards_extra_args(tmp_path: Path) -> None:
    """`python3 scaffold.py init --dry-run` 透传给生成器，不落盘。"""
    name = unique_name("inplace_dry")
    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--init-config"]) == 0
    root = tmp_path / name

    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "scaffold.py", "init", "--dry-run"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "计划生成" in proc.stdout
    assert not (root / "__main__.py").exists()


def test_init_config_defaults_to_engine_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不带 --dir 时，默认落在 task_engine 的同级目录。"""
    name = unique_name("sibling")
    monkeypatch.setattr(scaffold_cli, "ENGINE_PARENT", tmp_path)

    assert scaffold_main(["--name", name, "--init-config"]) == 0

    assert (tmp_path / name / "project.cfg").is_file()


def test_init_config_requires_project_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert scaffold_main(["--init-config"]) == 2

    assert "项目名" in capsys.readouterr().err


def test_two_phase_build_in_place_and_preserve_config(tmp_path: Path) -> None:
    """完整两步：建目录 → 改配置 → 原地生成；用户的 project.cfg 必须原样保留。"""
    name = unique_name("twophase")
    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--init-config"]) == 0

    config_path = tmp_path / name / "project.cfg"
    edited = config_path.read_text(encoding="utf-8").replace(
        "tasks = demo", "tasks = alpha, beta"
    )
    edited += "# 用户手工注释：不要覆盖\n"
    config_path.write_text(edited, encoding="utf-8")

    assert scaffold_main(["--config", str(config_path)]) == 0

    root = tmp_path / name
    assert (root / "tasks" / "alpha_task.py").is_file()
    assert (root / "tasks" / "beta_task.py").is_file()
    assert (root / "app.py").is_file()
    # 配置被保留（含手工注释），没有被 dump_resolved 覆盖
    assert config_path.read_text(encoding="utf-8") == edited


def test_second_phase_is_idempotent(tmp_path: Path) -> None:
    name = unique_name("rebuild")
    assert scaffold_main(["--name", name, "--dir", str(tmp_path), "--init-config"]) == 0
    config_path = tmp_path / name / "project.cfg"

    assert scaffold_main(["--config", str(config_path)]) == 0
    assert scaffold_main(["--config", str(config_path)]) == 0  # 再生成一次也不报错

    assert (tmp_path / name / "config.py").is_file()


# --------------------------------------------------------------- 规格本身
def _transport_spec(**overrides: object) -> ProjectSpec:
    values: dict[str, object] = {
        "name": "demo",
        "input_topic": "demo.input",
        "output_topic": "demo.output",
    }
    values.update(overrides)
    return ProjectSpec(**values)  # type: ignore[arg-type]


def test_default_transport_remains_local_realtime() -> None:
    spec = _transport_spec()

    assert spec.transport == "local"
    assert spec.guarantee == "realtime"
    assert validate(spec) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"guarantee": "unknown"}, "guarantee"),
        ({"transport": "auto", "guarantee": "reliable"}, "redis_url"),
        ({"transport": "redis", "guarantee": "reliable"}, "redis_url"),
        (
            {"transport": "redis", "redis_url": "http://127.0.0.1:6379"},
            "redis_url",
        ),
        (
            {
                "transport": "nng",
                "guarantee": "reliable",
                "pub_address": "tcp://127.0.0.1:5588",
            },
            "reliable",
        ),
        ({"transport": "local", "guarantee": "reliable"}, "reliable"),
        ({"transport": "auto", "guarantee": "realtime"}, "pub_address"),
    ],
)
def test_transport_and_guarantee_validation(
    overrides: dict[str, object], expected: str
) -> None:
    errors = " ".join(validate(_transport_spec(**overrides)))

    assert expected in errors


def test_auto_reliable_and_manual_redis_are_valid() -> None:
    auto = _transport_spec(
        transport="auto",
        guarantee="reliable",
        redis_url="redis://127.0.0.1:6379/0",
    )
    redis = _transport_spec(
        transport="redis",
        guarantee="reliable",
        redis_url="rediss://127.0.0.1:6379/0",
    )

    assert validate(auto) == []
    assert validate(redis) == []


def test_spec_rejects_duplicate_service_names(tmp_path: Path) -> None:
    spec = ProjectSpec(name="demo", directory=str(tmp_path), tasks=("a", "a"))

    errors = " ".join(validate(spec))
    assert "重复" in errors


def test_generation_is_deterministic(tmp_path: Path) -> None:
    name = unique_name()
    spec = ProjectSpec(name=name, directory=str(tmp_path), tasks=("alpha",))

    first = generator.collect_files(spec)
    second = generator.collect_files(spec)

    assert first == second
