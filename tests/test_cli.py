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
        rc = main(["list"])
        assert rc == 1
        assert "引擎未启动" in capsys.readouterr().out

    def test_engine_down_task(self, capsys):
        rc = main(["hello_world", "status"])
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


class TestTaskCommands:
    """用 MagicMock client 验证命令处理函数的正确调用和返回码。"""

    def test_start_ok(self, capsys):
        c = MagicMock(spec=EngineClient)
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
        c = EngineClient(api_url="127.0.0.1:8766", health_url=f"127.0.0.1:{port}")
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
