"""可选：NNG (Nanomsg Next Gen) PubSub 任务提交 Consumer。

引擎启动后，这个 ThreadService 会订阅一个 NNG Topic，
收到 RunRequest 后调 transport.dispatch() 执行。

前置条件：pip install pynng

用法（demo.py 里会自动根据 --nng 开关启用）::

    from task_engine.tasks.nng_consumer import NngConsumerTask
    services.append(NngConsumerTask(connect_url="tcp://localhost:5555"))

NNG 模式说明：
  - PULL 模式（默认）：引擎是 Pull socket，生产者 PUSH 进来 → 可靠、有背压
  - SUB 模式：引擎是 Sub socket，生产者 PUB 广播 → 简单但无 ACK、可能丢消息
"""

from __future__ import annotations

import json
import logging
import time

from task_engine import ThreadService

logger = logging.getLogger(__name__)

# 可选依赖 — 版本自适应：pynng >= 0.9.0 用 import pynng，旧版用 import nng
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


class NngConsumerTask(ThreadService):
    """消费 NNG 消息，拿到 RunRequest 后分发给引擎执行。

    类属性 name 为空 → discover_services 默认跳过，
    只有显式构造时才给 name 赋值（demo.py --nng-url 会自动做）。
    """

    name = ""  # 空 name → discover_services 跳过

    def __init__(
        self,
        *,
        bind_url: str | None = None,
        connect_url: str | None = None,
        topic: str = "task_engine.run_requests",
        socket_type: str = "pull",
        recv_timeout_ms: int = 3000,
        result_pub_url: str | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)

        # 无论有没有依赖，先把所有字段初始化 — 保证 stop() 不会 AttributeError
        self._sock = None
        self._result_pub = None
        self._bind_url = bind_url
        self._connect_url = connect_url
        self._topic = topic
        self._socket_type = socket_type.lower()
        self._recv_timeout_ms = recv_timeout_ms

        if not _NNG_AVAILABLE:
            # 没装依赖：把 name 设空 → discover_services 自动跳过
            self.name = ""
            self.logger.warning(
                "pynng package not installed — NngConsumerTask disabled (use pip install pynng)"
            )
            return

        # 主 socket
        try:
            if self._socket_type == "pull":
                self._sock = nng.Pull0()
                if bind_url:
                    self._sock.listen(bind_url)
                elif connect_url:
                    self._sock.dial(connect_url)
            elif self._socket_type == "sub":
                self._sock = nng.Sub0()
                self._sock.subscribe(topic)
                if bind_url:
                    self._sock.listen(bind_url)
                elif connect_url:
                    self._sock.dial(connect_url)
            else:
                raise ValueError(f"unknown socket_type: {socket_type}")

            # 设置 recv timeout（让 run_once 能定期返回给引擎）
            self._sock.recv_timeout = self._recv_timeout_ms
            self.logger.info(
                "nng_consumer: %s %s, topic=%s",
                self._socket_type,
                bind_url or connect_url,
                self._topic,
            )
        except Exception as exc:
            self.logger.error("nng_consumer: init failed: %s", exc)
            self._sock = None

        # 结果回传 socket（可选）
        self._result_pub = None
        if result_pub_url:
            try:
                pub = nng.Pub0()
                # 慢订阅者不能阻塞消费线程：超时就丢这一条结果
                pub.send_timeout = 2000
                pub.listen(result_pub_url)
                self._result_pub = pub
            except Exception as exc:
                self.logger.error("nng_consumer: result_pub init failed: %s", exc)
                self._result_pub = None

    # ------------------------------------------------------------- 核心
    def run_once(self):
        """尝试收一条消息。recv_timeout 到了就 return。"""
        if self._sock is None:
            time.sleep(1.0)
            return

        try:
            # recv_timeout 在 __init__ 里已设置，这里直接 recv() 即可
            raw = self._sock.recv()
        except (_TIMEOUT_EXCEPTION, TimeoutError, OSError):
            return  # 超时正常（pynng.Timeout 或 TimeoutError 都捕获）
        except Exception as exc:
            self.logger.error("nng_consumer: recv failed: %s", exc)
            time.sleep(2.0)
            return

        # SUB 模式下消息带 topic prefix → 去掉
        if self._socket_type == "sub" and isinstance(raw, bytes):
            topic_bytes = (
                self._topic.encode() if isinstance(self._topic, str) else self._topic
            )
            if raw.startswith(topic_bytes):
                raw = raw[len(topic_bytes) :]

        # 解析 JSON
        try:
            if isinstance(raw, bytes):
                payload = json.loads(raw.decode("utf-8"))
            else:
                payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self.logger.error("nng_consumer: bad message: %s", exc)
            return

        # 构造 RunRequest + dispatch
        from task_engine.network.transport import RunRequest, dispatch

        try:
            req = RunRequest.from_dict(payload)
            result = dispatch(req)
        except Exception as exc:
            # M-1：非对象 JSON / 构造异常等必须在此拦截，不能逃出 run_once
            self.logger.error("nng_consumer: message rejected: %s", exc)
            self.last_result = {
                "last_status": "error",
                "last_error": type(exc).__name__,
            }
            return

        # 结果回传
        if self._result_pub is not None and req.request_id:
            try:
                payload_bytes = json.dumps(result.to_dict(), ensure_ascii=False).encode(
                    "utf-8"
                )
                self._result_pub.send(payload_bytes)
            except Exception as exc:
                self.logger.error("nng_consumer: result send failed: %s", exc)

        self.last_result = {
            "last_request_id": req.request_id,
            "last_status": result.status,
            "last_class": req.class_path,
        }

    @property
    def ready(self) -> bool:
        """主 socket 是否创建成功（启动期健康门禁用，避免静默降级）。"""
        return self._sock is not None

    def idle_seconds(self) -> float:
        return 0.0  # run_once 自己阻塞

    def stop(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
        if self._result_pub is not None:
            try:
                self._result_pub.close()
            except Exception:
                pass
        super().stop()
