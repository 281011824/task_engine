"""cli.py 单元测试

运行:
  cd /opt/stock_pro && python -m pytest task_engine/tests/test_cli.py -v

覆盖:
  EngineClient:
    - _split_host_port 解析 host/port（模块级函数）
    - health_ok / list_services 双端点归一化（API list vs Health dict）
    - start_service / stop_service / pause_service / resume_service / once
    - _get / _post / _delete 基础 HTTP（monkeypatch cli_mod.urllib.request.urlopen）

  辅助函数:
    - _format_last_result 截断美化
    - _parse_kwargs key=value + JSON 智能类型
    - _print_result 成功/失败输出

  main() 路由:
    - 全局命令 (list/status/types/discover)
    - 单任务命令 (hello_world start/pause/resume/stop/once/watch)
    - 引擎未启动友好提示
    - 未知操作提示

  命令处理:
    - cmd_list 单任务/全部/空列表
    - cmd_task_start / pause / resume / once / stop / restart
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

import pytest
from task_engine import cli as cli_mod
from task_engine.cli import (
    EngineClient,
    _format_last_result,
    _parse_kwargs,
    _print_result,
    _split_host_port,
    main,
)


# ================================================================== helpers
# ==================================================================
class _FakeResp:
    """模拟 urlopen 返回的 file-like 对象。"""

    def __init__(
        self,
        body: bytes = b"{}",
        status: int = 200,
        content_type: str = "application/json",
    ):
        self._body = body
        self.status = status
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def _extract_path(req_or_url) -> str:
    """从 urlopen 传入的 str URL 或 Request 对象中提取 path。"""
    # urllib.request.Request 有 .full_path 和 .full_url
    full_url = getattr(req_or_url, "full_url", None)
    if full_url is not None:
        return urlparse(full_url).path
    full_path = getattr(req_or_url, "full_path", None)
    if full_path is not None:
        return full_path
    if isinstance(req_or_url, str):
        return urlparse(req_or_url).path
    return str(req_or_url)


def _make_urlopen(responses: dict[str, _FakeResp]):
    """patch cli_mod.urllib.request.urlopen 用的 fake。
    responses 是 {path_substring: FakeResp} 映射。
    """

    def _fake(req_or_url, *_, **__):
        path = _extract_path(req_or_url)
        for key, resp in responses.items():
            if key in path:
                return resp
        raise AssertionError(
            f"urlopen 未命中预设响应\n  path={path}\n  预设 keys={list(responses.keys())}"
        )

    return _fake


# ================================================================== _split_host_port
# ==================================================================
class TestSplitHostPort:
    def test_explicit_port(self):
        assert _split_host_port("127.0.0.1:8765", 80) == ("127.0.0.1", 8765)

    def test_default_port(self):
        assert _split_host_port("0.0.0.0", 80) == ("0.0.0.0", 80)

    def test_hostname_with_port(self):
        assert _split_host_port("example.com:9000", 80) == ("example.com", 9000)


# ================================================================== EngineClient.list_services 归一化
# ==================================================================
class TestListServicesNormalization:
    """API /services 返回 list；Health /status 返回 dict。list_services 要统一成 dict。"""

    def test_api_list_normalized_to_dict(self):
        fake_resp = _make_urlopen(
            {
                "/api/v1/services": _FakeResp(
                    body=json.dumps(
                        {
                            "services": [
                                {
                                    "name": "counter",
                                    "alive": True,
                                    "snapshot": {
                                        "runs": 5,
                                        "errors": 0,
                                        "paused": False,
                                        "last_result": {"count": 5, "at": 1.0},
                                    },
                                    "last_result": {"count": 5, "at": 1.0},
                                },
                                {
                                    "name": "weather",
                                    "alive": False,
                                    "snapshot": {
                                        "runs": 0,
                                        "errors": 1,
                                        "paused": False,
                                        "last_result": None,
                                    },
                                    "last_result": None,
                                },
                            ],
                            "count": 2,
                        }
                    ).encode()
                ),
            }
        )
        with patch.object(cli_mod.urllib.request, "urlopen", side_effect=fake_resp):
            c = EngineClient()
            result = c.list_services()

        assert result["count"] == 2
        services = result["services"]
        assert isinstance(services, dict)
        assert "counter" in services and "weather" in services
        assert services["counter"]["alive"] is True
        assert services["counter"]["runs"] == 5
        assert services["weather"]["alive"] is False
        assert services["weather"]["errors"] == 1

    def test_health_dict_passthrough(self):
        """API 不可达 → 回退 HealthServer，已是 dict 结构，直接 passthrough。"""

        def _fake(req_or_url, *_, **__):
            path = _extract_path(req_or_url)
            if "/api/v1/services" in path:
                raise cli_mod.urllib.error.URLError("api down")
            return _FakeResp(
                body=json.dumps(
                    {
                        "services": {"probe": {"alive": True, "runs": 1, "errors": 0}},
                        "count": 1,
                    }
                ).encode()
            )

        with patch.object(cli_mod.urllib.request, "urlopen", side_effect=_fake):
            c = EngineClient()
            result = c.list_services()

        assert result["count"] == 1
        assert result.get("_via") == "health"
        assert result["services"]["probe"]["alive"] is True


# ================================================================== EngineClient 单任务 API
# ==================================================================
class TestEngineClientTaskApi:
    def test_start_service(self):
        fake_resp = _make_urlopen(
            {
                "/api/v1/services": _FakeResp(
                    body=json.dumps(
                        {
                            "status": "started",
                            "name": "hello",
                            "source": "reflection",
                            "services_count": 9,
                        }
                    ).encode(),
                    status=201,
                ),
            }
        )
        with patch.object(cli_mod.urllib.request, "urlopen", side_effect=fake_resp):
            c = EngineClient()
            result = c.start_service("hello", kwargs={"count": 5})

        assert result["status"] == "started"
        assert result["services_count"] == 9

    def test_stop_service(self):
        fake_resp = _make_urlopen(
            {
                "/api/v1/services/hello": _FakeResp(
                    body=json.dumps({"status": "stopped", "name": "hello"}).encode(),
                ),
            }
        )
        with patch.object(cli_mod.urllib.request, "urlopen", side_effect=fake_resp):
            c = EngineClient()
            result = c.stop_service("hello")

        assert result["status"] == "stopped"

    def test_pause_and_resume(self):
        fake_resp = _make_urlopen(
            {
                "/pause": _FakeResp(
                    body=json.dumps({"status": "paused", "name": "hello"}).encode()
                ),
                "/resume": _FakeResp(
                    body=json.dumps({"status": "running", "name": "hello"}).encode()
                ),
            }
        )
        with patch.object(cli_mod.urllib.request, "urlopen", side_effect=fake_resp):
            c = EngineClient()
            assert c.pause_service("hello")["status"] == "paused"
            assert c.resume_service("hello")["status"] == "running"

    def test_once_returns_result(self):
        """once() 先 POST /run 返回 task_id，再 GET /run/{id} 完成。"""
        call_count = {"n": 0}

        def _fake(req_or_url, *_, **__):
            path = _extract_path(req_or_url)
            call_count["n"] += 1
            # 第一次请求：POST /run（不带 task_id 在 path 里）→ 返回 pending + task_id
            if path == "/api/v1/run":
                return _FakeResp(
                    body=json.dumps({"task_id": "xyz", "status": "pending"}).encode(),
                    status=202,
                )
            # 后续请求：GET /run/{id} 或其他 → 返回 done
            return _FakeResp(
                body=json.dumps(
                    {
                        "task_id": "xyz",
                        "status": "done",
                        "result": {"msg": "hi", "count": 42},
                    }
                ).encode(),
            )

        with (
            patch.object(cli_mod.urllib.request, "urlopen", side_effect=_fake),
            patch.object(cli_mod.time, "sleep", return_value=None),
        ):
            c = EngineClient()
            result = c.once("hello")

        assert result["status"] == "done"
        assert result["result"] == {"msg": "hi", "count": 42}


# ================================================================== 辅助函数
# ==================================================================
class TestFormatLastResult:
    def test_none(self):
        assert _format_last_result(None) == "—"

    def test_short_dict(self):
        assert _format_last_result({"a": 1}) == "a=1"

    def test_long_dict_truncated(self):
        out = _format_last_result({"x": "a" * 50})
        assert out.endswith("…")
        assert len(out) <= 31

    def test_plain_value(self):
        assert _format_last_result(42) == "42"
        assert _format_last_result("ok") == "ok"


class TestParseKwargs:
    def test_key_value_int(self):
        assert _parse_kwargs(["count=5"]) == {"count": 5}

    def test_key_value_string(self):
        assert _parse_kwargs(["name=hi"]) == {"name": "hi"}

    def test_json_list(self):
        assert _parse_kwargs(["items=[1,2,3]"]) == {"items": [1, 2, 3]}

    def test_json_object(self):
        """JSON dict 要用双引号。"""
        out = _parse_kwargs(['opts={"a": 1}'])
        assert out == {"opts": {"a": 1}}

    def test_string_fallback(self):
        """非 JSON 值保留字符串（路径类参数）。"""
        out = _parse_kwargs(["path=/some/path"])
        assert out == {"path": "/some/path"}

    def test_none_and_empty(self):
        assert _parse_kwargs(None) is None
        assert _parse_kwargs([]) is None

    def test_malformed_raises(self):
        with pytest.raises(argparse.ArgumentTypeError):
            _parse_kwargs(["no_equals_sign"])


class TestPrintResult:
    def test_success(self, capsys):
        rc = _print_result(
            {"_http": 200, "status": "started", "name": "demo", "services_count": 5},
            "✅",
            "启动成功",
            ascii_only=False,
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "启动成功" in out
        assert "demo" in out
        assert "共 5 个服务" in out

    def test_error(self, capsys):
        rc = _print_result(
            {"_http": 400, "error": "unknown class"},
            "❌",
            "失败",
            ascii_only=False,
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "unknown class" in out


# ================================================================== main() 路由
# ==================================================================
class TestMainRouting:
    """main() 路由分支。"""

    def test_no_arg_prints_help(self, capsys):
        assert main([]) == 0
        assert "用法" in capsys.readouterr().out

    def test_unknown_action(self, capsys):
        """要先 mock EngineClient 让 health_ok=True，否则走引擎未启动分支。"""
        fake_client = MagicMock(spec=EngineClient)
        fake_client.health_ok.return_value = True
        with patch.object(cli_mod, "EngineClient", return_value=fake_client):
            rc = main(["hello", "bogus"])
        assert rc == 1
        assert "未知操作" in capsys.readouterr().out

    # -- 引擎未启动提示 --------------------------------------------------
    def test_engine_down_global(self, capsys):
        rc = main(
            [
                "--health-url",
                "127.0.0.1:1",
                "--api-url",
                "127.0.0.1:1",
                "list",
            ]
        )
        assert rc == 1
        assert "引擎未启动" in capsys.readouterr().out

    def test_engine_down_task(self, capsys):
        rc = main(
            [
                "--health-url",
                "127.0.0.1:1",
                "--api-url",
                "127.0.0.1:1",
                "hello_world",
                "status",
            ]
        )
        assert rc == 1
        assert "引擎未启动" in capsys.readouterr().out

    # -- 全局命令（monkeypatch EngineClient） ----------------------------
    def test_global_list(self, capsys):
        fake_client = MagicMock(spec=EngineClient)
        fake_client.health_ok.return_value = True
        fake_client.list_services.return_value = {
            "services": {
                "probe": {
                    "alive": True,
                    "runs": 3,
                    "errors": 0,
                    "paused": False,
                    "last_result": {"count": 3},
                },
            },
            "count": 1,
        }
        with patch.object(cli_mod, "EngineClient", return_value=fake_client):
            assert main(["list"]) == 0
        assert "probe" in capsys.readouterr().out

    def test_global_status(self, capsys):
        fake_client = MagicMock(spec=EngineClient)
        fake_client.health_ok.return_value = True
        fake_client.health_base = "http://127.0.0.1:8765"
        # _get 返回 (int, dict) tuple — side_effect 按调用顺序返回
        fake_client._get.side_effect = [
            (200, {"status": "ok", "dependencies": {}}),
            (200, {"ready": True, "checks": {"process": True}}),
        ]
        fake_client.list_services.return_value = {"services": {}, "count": 0}
        fake_client.config_snapshot.return_value = {"_http": 200, "tasks": []}
        with patch.object(cli_mod, "EngineClient", return_value=fake_client):
            assert main(["status"]) == 0
        assert "引擎健康" in capsys.readouterr().out

    def test_global_types(self, capsys):
        fake_client = MagicMock(spec=EngineClient)
        fake_client.health_ok.return_value = True
        fake_client.task_types.return_value = {
            "source": "reflection",
            "task_types": [
                {
                    "name": "counter",
                    "class": "CounterTask",
                    "status": "active",
                    "remote_invocable": True,
                },
            ],
        }
        with patch.object(cli_mod, "EngineClient", return_value=fake_client):
            assert main(["types"]) == 0
        assert "counter" in capsys.readouterr().out


# ================================================================== 命令处理函数
# ==================================================================
class TestCmdList:
    def test_list_empty(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.list_services.return_value = {"services": {}, "count": 0}
        assert cli_mod.cmd_list(c) == 0
        assert "还没有启动" in capsys.readouterr().out

    def test_list_name_not_found(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.list_services.return_value = {
            "services": {"alpha": {"alive": True}},
            "count": 1,
        }
        assert cli_mod.cmd_list(c, name="beta") == 1
        assert "未找到" in capsys.readouterr().out

    def test_list_single(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.list_services.return_value = {
            "services": {
                "hello": {
                    "alive": True,
                    "paused": True,
                    "runs": 42,
                    "errors": 0,
                    "last_result": {"count": 42},
                },
            },
            "count": 1,
        }
        assert cli_mod.cmd_list(c, name="hello") == 0
        out = capsys.readouterr().out
        assert "hello" in out and "暂停" in out and "42" in out


class TestCmdTaskStatus:
    def _client(self, *, enabled: bool = True, running: bool = False) -> MagicMock:
        c = MagicMock(spec=EngineClient)
        c.list_services.return_value = {
            "services": {
                "image": {
                    "alive": True,
                    "paused": False,
                    "runs": 7,
                    "errors": 0,
                    "last_result": None,
                }
            }
            if running
            else {},
            "count": 1 if running else 0,
        }
        c.external_tasks.return_value = []
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [
                {
                    "name": "image",
                    "enabled": enabled,
                    "source": "discovered",
                    "module": "task_engine.tasks.image_task",
                }
            ],
        }
        return c

    def test_status_shows_enabled_task_without_instance(self, capsys):
        c = self._client(enabled=True)
        assert cli_mod.cmd_task_status(c, "image", None) == 0
        out = capsys.readouterr().out
        assert "image" in out and "未运行" in out
        assert "未找到" not in out

    def test_status_shows_disabled_task_without_instance(self, capsys):
        c = self._client(enabled=False)
        assert cli_mod.cmd_task_status(c, "image", None) == 0
        out = capsys.readouterr().out
        assert "image" in out and "已禁用" in out
        assert "未找到" not in out

    def test_status_running_task_keeps_runtime_details(self, capsys):
        c = self._client(running=True)
        assert cli_mod.cmd_task_status(c, "image", None) == 0
        out = capsys.readouterr().out
        assert "运行" in out and "7" in out
        c.config_snapshot.assert_not_called()


class TestTaskCommands:
    """用 MagicMock client 验证命令处理函数的正确调用和返回码。"""

    def test_start_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [
                {
                    "name": "hello",
                    "enabled": True,
                    "module": "task_engine.tasks.hello_world",
                    "class": "HelloWorldTask",
                }
            ],
        }
        c.task_types.return_value = {
            "task_types": [{"class": "HelloWorldTask", "remote_invocable": True}]
        }
        c.start_service.return_value = {
            "_http": 201,
            "status": "started",
            "name": "hello",
            "services_count": 9,
        }
        args = MagicMock(kwargs=None)
        assert cli_mod.cmd_task_start(c, "hello", args) == 0
        assert c.start_service.called
        assert "启动成功" in capsys.readouterr().out

    def test_start_with_kwargs(self):
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [{"name": "hello", "enabled": True, "class": "HelloTask"}],
        }
        c.task_types.return_value = {
            "task_types": [{"class": "HelloTask", "remote_invocable": True}]
        }
        c.start_service.return_value = {
            "_http": 201,
            "status": "started",
            "name": "hello",
        }
        args = MagicMock(kwargs=["count=5"])
        cli_mod.cmd_task_start(c, "hello", args)
        call_kwargs = c.start_service.call_args.kwargs
        assert call_kwargs.get("kwargs") == {"count": 5}

    def test_pause_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.pause_service.return_value = {
            "_http": 200,
            "status": "paused",
            "name": "hello",
        }
        assert cli_mod.cmd_task_pause(c, "hello", MagicMock()) == 0
        assert "已暂停" in capsys.readouterr().out

    def test_resume_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.resume_service.return_value = {
            "_http": 200,
            "status": "running",
            "name": "hello",
        }
        assert cli_mod.cmd_task_resume(c, "hello", MagicMock()) == 0
        assert "已恢复" in capsys.readouterr().out

    def test_stop_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.stop_service.return_value = {
            "_http": 200,
            "status": "stopped",
            "name": "hello",
            "services_count": 8,
        }
        assert cli_mod.cmd_task_stop(c, "hello", MagicMock()) == 0
        assert "已停止" in capsys.readouterr().out

    def test_once_done(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.once.return_value = {"status": "done", "result": {"count": 42}}
        assert cli_mod.cmd_task_once(c, "hello", MagicMock()) == 0
        assert "完成" in capsys.readouterr().out

    def test_once_error(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.once.return_value = {"status": "error", "error": {"message": "boom"}}
        assert cli_mod.cmd_task_once(c, "hello", MagicMock()) == 1
        assert "失败" in capsys.readouterr().out

    def test_restart_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.stop_service.return_value = {
            "_http": 200,
            "status": "stopped",
            "name": "hello",
        }
        c.start_service.return_value = {
            "_http": 201,
            "status": "started",
            "name": "hello",
        }
        args = MagicMock(kwargs=None)
        assert cli_mod.cmd_task_restart(c, "hello", args) == 0
        assert c.stop_service.called and c.start_service.called

    def test_task_not_found(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.stop_service.return_value = {
            "_http": 404,
            "error": "service not found",
            "name": "ghost",
        }
        assert cli_mod.cmd_task_stop(c, "ghost", MagicMock()) == 1
        assert "service not found" in capsys.readouterr().out


# ================================================================== 集成: EngineClient ↔ HealthServer
# ==================================================================
class TestEngineClientAgainstRealHealthServer:
    """用 conftest 的 health_server fixture 端到端验证。"""

    def test_list_against_health_server(self, health_server):
        port = health_server._actual_port
        c = EngineClient(api_url="127.0.0.1:1", health_url=f"127.0.0.1:{port}")
        # APIServer 没开 → 自动回退 HealthServer
        result = c.list_services()
        # probe 存在（fixture 创建了 _FakeService 但没 start，alive 为 False）
        assert result["count"] >= 1
        assert "probe" in result["services"]

    def test_health_ok_true(self, health_server):
        port = health_server._actual_port
        c = EngineClient(health_url=f"127.0.0.1:{port}")
        assert c.health_ok() is True

    def test_health_ok_false(self):
        # 1 端口一般没人监听
        c = EngineClient(health_url="127.0.0.1:1")
        assert c.health_ok() is False


# ================================================================== 删除 / 激活
class TestCmdTaskDisable:
    """disable = 停实例 + enabled=false（仍可见，可用 enable + start 恢复）。"""

    def _client(self, *, running: bool) -> MagicMock:
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [
                {
                    "name": "video_camera",
                    "enabled": True,
                    "source": "discovered",
                    "module": "task_engine.tasks.video_samples",
                }
            ],
        }
        c.list_services.return_value = {
            "services": {"video_camera": {"alive": True}} if running else {},
            "count": 1 if running else 0,
        }
        c.stop_service.return_value = {"_http": 200, "status": "terminated"}
        c.save_task_config.return_value = {"_http": 200, "enabled": False}
        return c

    def test_disable_stops_running_and_disables(self, capsys):
        c = self._client(running=True)
        assert cli_mod.cmd_task_disable(c, "video_camera", None) == 0
        c.stop_service.assert_called_once_with("video_camera")
        c.save_task_config.assert_called_once_with("video_camera", {"enabled": False})
        out = capsys.readouterr().out
        assert "已禁用" in out
        assert "enable" in out and "start" in out  # 恢复两步提示

    def test_disable_skips_stop_when_not_running(self):
        c = self._client(running=False)
        assert cli_mod.cmd_task_disable(c, "video_camera", None) == 0
        c.stop_service.assert_not_called()
        c.save_task_config.assert_called_once_with("video_camera", {"enabled": False})

    def test_disable_unknown_task_fails_with_choices(self, capsys):
        c = self._client(running=False)
        assert cli_mod.cmd_task_disable(c, "nope", None) == 1
        out = capsys.readouterr().out
        assert "没有名为 'nope'" in out
        assert "video_camera" in out  # 列出可用任务
        c.save_task_config.assert_not_called()

    def test_disable_does_not_write_config_when_stop_fails(self, capsys):
        c = self._client(running=True)
        c.stop_service.return_value = {"_http": 500, "error": "boom"}
        assert cli_mod.cmd_task_disable(c, "video_camera", None) == 1
        c.save_task_config.assert_not_called()
        assert "停止失败" in capsys.readouterr().out


class TestCmdTaskDelete:
    """delete = 从注册表删除（删配置 + 写排除名单），之后不可见。"""

    def _client(self, *, running: bool) -> MagicMock:
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [{"name": "video_camera", "enabled": True}],
        }
        c.list_services.return_value = {
            "services": {"video_camera": {"alive": True}} if running else {},
            "count": 1 if running else 0,
        }
        c.stop_service.return_value = {"_http": 200, "status": "terminated"}
        c.delete_task_config.return_value = {
            "_http": 200,
            "name": "video_camera",
            "excluded_tasks": ["video_camera"],
        }
        return c

    def test_delete_stops_then_removes_from_registry(self, capsys):
        c = self._client(running=True)
        assert cli_mod.cmd_task_delete(c, "video_camera", None) == 0
        c.stop_service.assert_called_once_with("video_camera")
        c.delete_task_config.assert_called_once_with("video_camera")
        out = capsys.readouterr().out
        assert "已从注册表删除" in out
        assert "runtime.excluded_tasks" in out  # 恢复方式

    def test_delete_unknown_task_fails(self, capsys):
        c = self._client(running=False)
        c.config_snapshot.return_value = {"_http": 200, "tasks": []}
        assert cli_mod.cmd_task_delete(c, "nope", None) == 1
        c.delete_task_config.assert_not_called()
        assert "没有名为" in capsys.readouterr().out

    def test_delete_reports_api_rejection(self, capsys):
        c = self._client(running=False)
        c.delete_task_config.return_value = {"_http": 409, "error": "task is running"}
        assert cli_mod.cmd_task_delete(c, "video_camera", None) == 1
        assert "删除失败" in capsys.readouterr().out


class TestCmdTaskEnable:
    def _client(self) -> MagicMock:
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [{"name": "video_camera", "enabled": False}],
        }
        c.save_task_config.return_value = {"_http": 200, "enabled": True}
        return c

    def test_enable_only_writes_config_and_hints_start(self, capsys):
        """enable 只使能，不启动；启动由 start 负责。"""
        c = self._client()
        assert cli_mod.cmd_task_enable(c, "video_camera", None) == 0
        c.save_task_config.assert_called_once_with("video_camera", {"enabled": True})
        c.start_service.assert_not_called()
        out = capsys.readouterr().out
        assert "已使能" in out
        assert "start" in out

    def test_enable_save_failure(self, capsys):
        c = self._client()
        c.save_task_config.return_value = {"_http": 500, "error": "disk full"}
        assert cli_mod.cmd_task_enable(c, "video_camera", None) == 1
        assert "写入配置失败" in capsys.readouterr().out


class TestCmdTaskStart:
    def _client(self, *, enabled: bool, invocable: bool) -> MagicMock:
        c = MagicMock(spec=EngineClient)
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [
                {
                    "name": "video_camera",
                    "enabled": enabled,
                    "module": "task_engine.tasks.video_samples",
                    "class": "CameraTask",
                }
            ],
        }
        c.task_types.return_value = {
            "task_types": [{"class": "CameraTask", "remote_invocable": invocable}]
        }
        c.start_service.return_value = {"_http": 201, "status": "started"}
        return c

    def test_start_refuses_disabled_task(self, capsys):
        c = self._client(enabled=False, invocable=True)
        assert cli_mod.cmd_task_start(c, "video_camera", None) == 1
        c.start_service.assert_not_called()
        assert "先执行" in capsys.readouterr().out

    def test_start_uses_configured_class_path(self):
        c = self._client(enabled=True, invocable=True)
        args = MagicMock(kwargs=None)
        assert cli_mod.cmd_task_start(c, "video_camera", args) == 0
        c.start_service.assert_called_once_with(
            "video_camera",
            class_path="task_engine.tasks.video_samples.CameraTask",
            kwargs=None,
        )

    def test_start_non_invocable_hints_restart(self, capsys):
        c = self._client(enabled=True, invocable=False)
        args = MagicMock(kwargs=None)
        assert cli_mod.cmd_task_start(c, "video_camera", args) == 1
        c.start_service.assert_not_called()
        assert "重启引擎" in capsys.readouterr().out


class TestCmdStatusInactive:
    def test_status_lists_stopped_and_disabled(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.health_base = "http://127.0.0.1:8765"
        c._get.side_effect = [
            (200, {"status": "ok", "dependencies": {}}),
            (200, {"ready": True, "checks": {}}),
        ]
        c.list_services.return_value = {
            "services": {"hello_world": {"alive": True, "runs": 1, "errors": 0}},
            "count": 1,
        }
        c.external_tasks.return_value = []
        c.config_snapshot.return_value = {
            "_http": 200,
            "tasks": [
                {"name": "hello_world", "enabled": True},
                {"name": "video_camera", "enabled": False, "source": "discovered"},
                {"name": "network", "enabled": True, "source": "discovered"},
            ],
        }
        assert cli_mod.cmd_status(c) == 0
        out = capsys.readouterr().out
        assert "未运行任务" in out
        assert "video_camera" in out and "已禁用" in out
        assert "network" in out and "未运行" in out
        assert "hello_world" not in out.split("未运行任务")[1]  # 运行中不重复列

    def test_status_without_config_endpoint_degrades(self, capsys):
        c = MagicMock(spec=EngineClient)
        c.health_base = "http://127.0.0.1:8765"
        c._get.side_effect = [
            (200, {"status": "ok", "dependencies": {}}),
            (200, {"ready": True, "checks": {}}),
        ]
        c.list_services.return_value = {"services": {}, "count": 0}
        c.external_tasks.return_value = []
        c.config_snapshot.return_value = {
            "_http": 404,
            "error": "config store not configured",
        }
        assert cli_mod.cmd_status(c) == 0
        assert "无法读取任务配置" in capsys.readouterr().out
