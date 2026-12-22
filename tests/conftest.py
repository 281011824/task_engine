"""task_engine 测试 fixtures

核心 fixture:
  - empty_mgr:         空 TaskManager (services=[], nng_pub=None)
  - fake_services:     3 个 _FakeService
  - mgr_with_services: TaskManager 已注入 3 个 FakeService
  - mock_nng_pub:      MagicMock, 验证 PUB 广播
  - tmp_log_dir:       临时目录 (FileIOTask 用)
  - health_server:     临时端口 HealthServer
  - api_server:        临时端口 APIServer (auth_token 可传)

运行:
  cd /opt/stock_pro
  PYTHONPATH=. python -m pytest task_engine/tests/ -v
"""

from __future__ import annotations

import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

from task_engine import ThreadService
from task_engine.core.task_manager import TaskManager

if TYPE_CHECKING:
    from task_engine.network.http.health import HealthServer


# ================================================================== helpers
# ==================================================================
class _FakeService(ThreadService):
    name = "fake"

    def __init__(self, *, name: str = "fake", **kwargs):
        super().__init__(name=name, **kwargs)

    def run_once(self) -> None:
        self.last_result = {"name": self.name, "at": time.time()}

    def idle_seconds(self) -> float:
        return 60.0


def _free_port() -> int:
    """OS 分配的随机空闲端口。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ================================================================== fixtures
# ==================================================================
@pytest.fixture
def empty_mgr() -> TaskManager:
    return TaskManager(services=[], nng_pub_socket=None)


@pytest.fixture
def fake_services() -> list[_FakeService]:
    return [
        _FakeService(name="alpha"),
        _FakeService(name="beta"),
        _FakeService(name="gamma"),
    ]


@pytest.fixture
def mock_nng_pub() -> MagicMock:
    return MagicMock()


@pytest.fixture
def mgr_with_services(fake_services, mock_nng_pub) -> TaskManager:
    mgr = TaskManager(services=fake_services, nng_pub_socket=mock_nng_pub)
    return mgr


@pytest.fixture
def tmp_log_dir() -> str:
    with tempfile.TemporaryDirectory() as d:
        yield d


@pytest.fixture
def health_server() -> HealthServer:
    """启动一个 HealthServer (临时端口), yield 后自动 stop.
    yield 出来的对象带 _actual_port 属性 (port=0 自动分配后 OS 返回的真实端口).
    """
    from task_engine.network.http.health import HealthServer

    port = _free_port()
    svc = _FakeService(name="probe")
    hs = HealthServer(services=[svc], host="127.0.0.1", port=port)
    hs.start()
    # HealthServer 内部 start() 后 _actual_port 是真实绑定端口
    yield hs
    hs.stop()


@pytest.fixture
def api_server(tmp_log_dir) -> ThreadService:
    """启动一个 APIServer (临时端口, 空 auth_token=免鉴权), yield 后 stop。"""
    from task_engine.network.http.api_server import APIServer

    port = _free_port()
    svc = _FakeService(name="probe")
    api = APIServer(
        services=[svc],
        host="127.0.0.1",
        port=port,
        preload_modules=["task_engine.tasks"],
        auth_token="",
    )
    api.start()
    yield api
    api.stop()
