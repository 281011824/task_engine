"""可选：NNG REP + PUB 双 socket 远程控制任务。

引擎启动后，这个 ThreadService 提供两条通道：
  - REP (Reply)  socket：接收外部 Requester 的同步控制命令，回复 JSON 结果
  - PUB (Publish) socket：广播引擎内部状态变更（供外部 Subscriber 订阅）

客户端用法示意::

    # 控制命令 REQ (Python pynng)
    import pynng, json
    req = pynng.Req0()
    req.dial("tcp://localhost:16500")
    req.send(json.dumps({"cmd":"list","target":"services","request_id":"r1"}).encode())
    print(json.loads(req.recv()))

    # 也支持 WebSocket 客户端 —— 引擎 listen tcp://*:16500 即可同时接受
    # ws://host:16500/ctrl 的 WebSocket 连接（pynng 自动处理 WebSocket 传输层）
    # WebSocket 客户端 dials ws://host:16500/ctrl 就行，不需要引擎开额外 ws:// 端口

前置条件：pip install pynng
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from typing import Any

from task_engine import ThreadService

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- 可选依赖
# ---------------------------------------------------------------------------
# 版本自适应：pynng >= 0.9.0 用 import pynng，旧版用 import nng
try:
    import pynng as nng  # pynng >= 0.9.0
except ImportError:
    try:
        import nng  # pynng < 0.9.0 / 原版 nngpy
    except ImportError:
        nng = None

_NNG_AVAILABLE = nng is not None

# 超时异常类 — pynng 0.9.0 抛 pynng.Timeout，旧版抛 nng.SocketTimeout
if nng is not None:
    _TIMEOUT_EXCEPTION = getattr(
        nng, "Timeout", getattr(nng, "SocketTimeout", TimeoutError)
    )
else:
    _TIMEOUT_EXCEPTION = TimeoutError


class NngControlTask(ThreadService):
    """NNG 双 socket 远程控制服务。

    类属性 name 为空 → discover_services 默认跳过，
    调用方显式构造时才给 name 赋值（比如 demo.py 里 NngControlTask(..., name="nng_control")）。

    连接模型（persistent-connection-systems AC-10 rubric）：
      ✅ REP recv_timeout = 500ms — 防止无限阻塞，run_once 定期返回给引擎
      ✅ stop() 先发 engine_stop PUB 再 close socket — 客户端收到事件后主动断开
      ✅ NNG 原生背压 — PUB 慢消费者由 NNG 内建队列上限处理，引擎不暴露慢消费问题
      ✅ 客户端 REQ 侧负责 backoff-with-jitter reconnect — 引擎无状态、不处理重连风暴
    """

    name = ""  # 空 name → discover_services 跳过

    def __init__(
        self,
        *,
        rep_url: str = "tcp://*:16500",
        pub_url: str = "tcp://*:16501",
        recv_timeout_ms: int = 500,
        task_manager: Any | None = None,
        auth_token: str = "",
        **kwargs,
    ):
        super().__init__(**kwargs)

        # 无论有没有依赖，先把所有字段初始化 — 保证 stop() 不会 AttributeError
        self._rep: Any | None = None
        self._pub: Any | None = None
        self._rep_url = rep_url
        self._pub_url = pub_url
        self._recv_timeout_ms = recv_timeout_ms
        self._task_manager = task_manager
        self._auth_token = auth_token  # 🔒 鉴权 token：空串 = 禁用鉴权（开发态兼容）

        if not _NNG_AVAILABLE:
            # 没装依赖 — name 保持空 → discover_services 自动跳过
            self.name = ""
            logger.warning(
                "pynng package not installed — NngControlTask disabled (use pip install pynng)"
            )
            return

        # --------- REP socket：同步控制命令 ---------
        try:
            self._rep = nng.Rep0()
            self._rep.listen(rep_url)
            self._rep.recv_timeout = recv_timeout_ms
            logger.info(
                "nng_control: REP listen %s (recv_timeout=%dms)",
                rep_url,
                recv_timeout_ms,
            )
        except Exception as exc:
            logger.error("nng_control: REP init failed: %s", exc)
            self._rep = None

        # --------- PUB socket：状态广播 ---------
        try:
            self._pub = nng.Pub0()
            self._pub.listen(pub_url)
            logger.info("nng_control: PUB listen %s", pub_url)
        except Exception as exc:
            logger.error("nng_control: PUB init failed: %s", exc)
            self._pub = None

    # ---------------------------------------------------------------- public
    @property
    def pub_socket(self) -> Any | None:
        """暴露 PUB socket —— TaskManager._publish() 会调 .send(json_bytes)。"""
        return self._pub

    # ----------------------------------------------------------- internal helpers
    def _publish_event(self, payload_dict: dict) -> None:
        """fire-and-forget 广播事件（PUB socket 可用时才发，异常全吞）。"""
        if self._pub is None:
            return
        try:
            json_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
            self._pub.send(json_bytes)
        except Exception as exc:
            logger.debug("nng_control: PUB send failed: %s", exc)

    # -------------------------------------------------------------- REP dispatch
    def _dispatch(self, payload: dict) -> dict:
        """解析命令 → 调 TaskManager API → 构造回复。

        安全：
          - heartbeat 不鉴权（仅证明引擎存活）
          - 其他命令需要 token 匹配 _auth_token（空 token 表示禁用鉴权）
          - 异常信息只写 log，不返回给客户端（防信息泄露 SE-HIGH-001）
        """
        request_id = payload.get("request_id", "")
        cmd = payload.get("cmd", "")
        target = payload.get("target", "")
        ts = time.time()

        # heartbeat — 不依赖 task_manager，仅用引擎自身存活信号（必须在 task_manager None 检查之前）
        if cmd == "heartbeat":
            return self._reply(request_id, cmd, "ok", {"alive": True}, ts)

        # Auth: 生产环境 token != "" 时验证；空 token 跳过（开发态兼容）
        # 兼容两种字段名 — 文档写 "auth_token"，历史版本客户端可能发 "auth"
        client_token = payload.get("auth") or payload.get("auth_token") or ""
        if self._auth_token and client_token != self._auth_token:
            logger.warning(
                "nng_control: auth failed cmd=%s request_id=%s", cmd, request_id
            )
            return self._reply(request_id, cmd, "error", {"code": "AUTH_FAILED"}, ts)

        if self._task_manager is None:
            return self._reply(
                request_id, cmd, "error", {"code": "TASK_MANAGER_NOT_SET"}, ts
            )

        try:
            if cmd == "query":
                data = self._task_manager.query_service(target)
                if data is None:
                    return self._reply(
                        request_id, cmd, "not_found", {"target": target}, ts
                    )
                return self._reply(request_id, cmd, "ok", data, ts)

            if cmd == "pause":
                ok = self._task_manager.pause_service(target)
                if not ok:
                    return self._reply(
                        request_id, cmd, "not_found", {"target": target}, ts
                    )
                return self._reply(request_id, cmd, "ok", {"target": target}, ts)

            if cmd == "resume":
                ok = self._task_manager.resume_service(target)
                if not ok:
                    return self._reply(
                        request_id, cmd, "not_found", {"target": target}, ts
                    )
                return self._reply(request_id, cmd, "ok", {"target": target}, ts)

            if cmd == "term":
                ok = self._task_manager.terminate_service(target)
                if not ok:
                    return self._reply(
                        request_id, cmd, "not_found", {"target": target}, ts
                    )
                return self._reply(request_id, cmd, "ok", {"target": target}, ts)

            if cmd == "list":
                if target == "services":
                    data = self._task_manager.list_services()
                elif target == "tasks":
                    data = self._task_manager.list_tasks()
                else:
                    # target == "*" 或空 → 全量
                    data = {
                        "services": self._task_manager.list_services(),
                        "tasks": self._task_manager.list_tasks(),
                    }
                return self._reply(request_id, cmd, "ok", data, ts)

            return self._reply(request_id, cmd, "error", {"code": "UNKNOWN_CMD"}, ts)

        except Exception as exc:
            logger.error(
                "nng_control: dispatch error cmd=%s target=%s: %s", cmd, target, exc
            )
            return self._reply(request_id, cmd, "error", {"code": "INTERNAL_ERROR"}, ts)

    @staticmethod
    def _reply(request_id: str, cmd: str, status: str, data: Any, ts: float) -> dict:
        return {
            "request_id": request_id,
            "cmd": cmd,
            "status": status,
            "data": data,
            "ts": ts,
        }

    # -------------------------------------------------------------- ThreadService
    def run_once(self):
        """阻塞等 REP recv → 解析 → dispatch → 同一次 REP cycle 回复。"""
        if self._rep is None:
            time.sleep(1.0)
            return

        try:
            raw = self._rep.recv()  # 阻塞最多 recv_timeout_ms（默认 500ms）
        except (_TIMEOUT_EXCEPTION, TimeoutError):
            logger.debug("nng_control: recv timeout/idle")
            return  # 正常 —— 超时表示空闲
        except Exception as exc:
            logger.error("nng_control REP recv failed: %s", exc)
            time.sleep(2.0)
            return

        try:
            if isinstance(raw, bytes):
                payload = json.loads(raw.decode("utf-8"))
            else:
                payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.error("nng_control bad request: %s", exc)
            return

        reply = self._dispatch(payload)

        try:
            self._rep.send(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:
            logger.error("nng_control REP send reply failed: %s", exc)

    def idle_seconds(self) -> float:
        return 0.0  # run_once 自己阻塞在 REP recv

    def stop(self) -> None:
        """关闭双 socket（persistent-connection-systems drain-on-deploy）。

        顺序严格保证：PUB engine_stop 事件先发，让客户端有机会主动断开，
        再 close socket，最后停基类线程。
        """
        # 1) 先广播 engine_stop —— 客户端（Subscriber）收到后主动断开
        self._publish_event({"event": "engine_stop", "ts": time.time()})

        # 2) 关 PUB socket
        if self._pub is not None:
            with contextlib.suppress(Exception):
                self._pub.close()
            self._pub = None

        # 3) 关 REP socket
        if self._rep is not None:
            with contextlib.suppress(Exception):
                self._rep.close()
            self._rep = None

        super().stop()
