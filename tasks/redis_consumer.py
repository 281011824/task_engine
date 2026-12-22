"""可选：Redis Stream 任务提交 Consumer。

引擎启动后，这个 ThreadService 会阻塞消费一个 Redis Stream（`task_engine:run_requests`），
拿到 RunRequest 后调 transport.dispatch() 执行，结果回写到 `task_engine:results`。

前置条件：pip install redis

用法（demo.py 里会自动根据 --redis 开关启用）::

    from task_engine.tasks.redis_consumer import RedisConsumerTask
    services.append(RedisConsumerTask(redis_url="redis://localhost:6379/0"))

隔离性证明（Experience 1914314 4 元组）：
  stream  = "task_engine:run_requests"   ← 与任何其他系统的 Stream 不同
  group   = "task-engine-grp"             ← 专属 consumer group
  consumer = RedisConsumerTask 实例名      ← 自动生成（每次启动不同）
  schema  = RunRequest JSON               ← 强 schema
  → 其他系统往 Redis 里塞任务不会被这个引擎抢，反之亦然。
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from task_engine import ThreadService

logger = logging.getLogger(__name__)

# 可选依赖 — 没装就优雅降级
try:
    import redis

    _REDIS_AVAILABLE = True
except ImportError:
    _REDIS_AVAILABLE = False


class RedisConsumerTask(ThreadService):
    """消费 Redis Stream，拿到 RunRequest 后分发给引擎执行。

    这是一个**长期运行**任务 — idle_seconds() 返回 0（阻塞等 Stream），
    run_once() 就是"阻塞一次 + 处理一批消息"的逻辑。

    注意：类属性 name 为空 → discover_services 默认跳过，
    只有显式构造时才给 name 赋值（demo.py --redis-url 会自动做）。
    """

    name = ""  # 空 name → discover_services 跳过；显式构造时传 kwargs["name"] 赋值

    # 默认 Stream / Group 名称（可配置）
    DEFAULT_STREAM = "task_engine:run_requests"
    DEFAULT_GROUP = "task-engine-grp"
    DEFAULT_RESULT_STREAM = "task_engine:results"

    def __init__(
        self,
        *,
        redis_url: str = "redis://localhost:6379/0",
        stream: str | None = None,
        group: str | None = None,
        consumer_name: str | None = None,
        result_stream: str | None = None,
        block_ms: int = 3000,  # 阻塞等待超时（毫秒）
        max_messages_per_poll: int = 10,
        **kwargs,
    ):
        super().__init__(**kwargs)

        # 无论有没有依赖，先把所有字段初始化 — 保证 stop() 不会炸
        self._redis = None
        self._redis_url = redis_url
        self._stream = stream or self.DEFAULT_STREAM
        self._group = group or self.DEFAULT_GROUP
        self._result_stream = result_stream or self.DEFAULT_RESULT_STREAM
        self._consumer_name = consumer_name or f"engine-{uuid.uuid4().hex[:8]}"
        self._block_ms = block_ms
        self._max_msg = max_messages_per_poll

        if not _REDIS_AVAILABLE:
            self.name = ""  # discover_services 跳过
            self.logger.warning(
                "redis package not installed — RedisConsumerTask disabled (use pip install redis)"
            )
            return

        # 连接 — decode_responses=True 让 xreadgroup 返回 str 而非 bytes
        try:
            self._redis = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=5.0,
                socket_timeout=3.0,
            )
            # 确保 Stream + Group 存在（XGROUP CREATE 会在已存在时报错 → ignore）
            try:
                self._redis.xgroup_create(self._stream, self._group, mkstream=True)
            except redis.ResponseError:
                pass  # group 已存在
            self.logger.info(
                "redis_consumer: connected %s, stream=%s, group=%s, consumer=%s",
                redis_url,
                self._stream,
                self._group,
                self._consumer_name,
            )
        except Exception as exc:
            self.logger.error("redis_consumer: connect failed: %s", exc)
            self._redis = None

    # ------------------------------------------------------------- 核心：消费 + 分发
    def run_once(self):
        """阻塞式读一条或一批消息。每次 run_once 处理一批后 return，引擎 idling 回来继续。"""
        if self._redis is None:
            # 没连 Redis → 睡一会儿再试
            time.sleep(1.0)
            return

        # AF-09 fix: 每次 run_once 先轮转 PENDING 消息（空闲 60s 以上的转移到当前 consumer）
        # 之前只在 stop() 里调 autoclaim(min_idle=3600_000) → 正常运行时 PENDING 消息等 1 小时
        try:
            self._redis.xautoclaim(
                self._stream,
                self._group,
                self._consumer_name,
                min_idle_time=60_000,  # 60 秒以上的 PENDING 就认领
                count=50,
            )
        except Exception as exc:
            self.logger.debug("redis_consumer: autoclaim skipped: %s", exc)

        # ① 先回收本 consumer 名下的 PENDING（非阻塞；重启后未 ACK 的消息在这里补处理）
        pending = None
        try:
            pending = self._redis.xreadgroup(
                self._group,
                self._consumer_name,
                {self._stream: "0"},  # "0" = 本 consumer 的 PENDING 列表
                count=self._max_msg,
            )
        except Exception as exc:
            self.logger.error("redis_consumer: xreadgroup(pending) failed: %s", exc)

        batch = pending[0][1] if pending and pending[0] else []

        # ② 没有 PENDING → 阻塞读新消息（">" 才是新消息；"0" 永远读不到新消息）
        if not batch:
            try:
                result = self._redis.xreadgroup(
                    self._group,
                    self._consumer_name,
                    {self._stream: ">"},
                    count=self._max_msg,
                    block=self._block_ms,
                )
            except Exception as exc:
                self.logger.error("redis_consumer: xreadgroup(new) failed: %s", exc)
                time.sleep(2.0)
                return
            batch = result[0][1] if result and result[0] else []

        if not batch:
            return  # 阻塞超时，没有新消息
        self.logger.debug("redis_consumer: got %d messages", len(batch))

        for msg_id, fields in batch:
            try:
                self._process_message(msg_id, fields)
            except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
                # M-1：坏消息记录后 ACK，避免 PENDING 被 autoclaim 无限重投
                self.logger.error("redis_consumer: bad payload %s: %s", msg_id, exc)
                self._ack(msg_id)
            except Exception as exc:
                # M-1：可解析但无法处理（非对象 JSON / 构造/执行异常）→ 死信 + ACK
                self.logger.error("redis_consumer: message %s failed: %s", msg_id, exc)
                self._dead_letter(msg_id, fields, exc)
                self._ack(msg_id)

    def _process_message(self, msg_id, fields) -> None:
        if not isinstance(fields, dict):
            raise TypeError("message fields must be a mapping")
        payload_json = fields.get("json") or fields.get("payload")
        if not payload_json:
            payload = fields  # 扁平结构
        else:
            payload = json.loads(payload_json)

        from task_engine.network.transport import RunRequest, dispatch

        req = RunRequest.from_dict(payload)  # 非对象 JSON → ValueError
        req.request_id = req.request_id or msg_id
        run_result = dispatch(req)
        self._write_result(req, run_result, msg_id)
        self._ack(msg_id)

    def _write_result(self, req, run_result, msg_id) -> None:
        """结果回写到 result stream（带 request_id）。"""
        try:
            self._redis.xadd(
                self._result_stream,
                {
                    "request_id": run_result.request_id or msg_id,
                    "class": req.class_path,
                    "status": run_result.status,
                    "error": run_result.error or "",
                    "result": json.dumps(run_result.result, ensure_ascii=False)
                    if run_result.result is not None
                    else "",
                    "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                maxlen=10000,  # 结果 Stream 自动截断
            )
        except Exception as exc:
            self.logger.error("redis_consumer: xadd result failed: %s", exc)

    def _dead_letter(self, msg_id, fields, exc) -> None:
        """M-1：把无法处理的消息写入死信 Stream，便于排查且不再重投。"""
        try:
            self._redis.xadd(
                f"{self._stream}:dead",
                {
                    "original_id": str(msg_id),
                    "payload": json.dumps(fields, ensure_ascii=False, default=str)[
                        :8000
                    ],
                    "error_type": exc.__class__.__name__,
                    "error": str(exc)[:500],
                    "consumer": self._consumer_name,
                    "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                maxlen=1000,
            )
        except Exception as dl_exc:
            self.logger.error("redis_consumer: dead-letter failed: %s", dl_exc)

    def _ack(self, msg_id) -> None:
        try:
            self._redis.xack(self._stream, self._group, msg_id)
        except Exception:
            pass

    @property
    def ready(self) -> bool:
        """是否已连上 Redis（启动期健康门禁用，避免静默降级）。"""
        return self._redis is not None

    def idle_seconds(self) -> float:
        """永远不 sleep — run_once 自己阻塞等 Stream。"""
        return 0.0

    def stop(self) -> None:
        """清理 PENDING（优雅关闭时更激进）。"""
        if self._redis is not None:
            try:
                self._redis.xautoclaim(
                    self._stream,
                    self._group,
                    self._consumer_name,
                    min_idle_time=30_000,  # AF-09 fix: 原来 3600_000（1h）→ 30s，优雅关闭尽量认领
                    count=100,
                )
            except Exception:
                pass
            self._redis.close()
        super().stop()
