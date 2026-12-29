# M-P2-02 协议兼容迁移：范围盘点与双轨方案（2026-12-29 启动）

状态：**CLOSED-PENDING-REVIEW（2026-12-29 兼容层 + HTTP/Redis/NNG 入口接入与自动化灰度/回滚演练完成；待人工复核）**。
目标完成时限：2027-02-10。

## 1. 入口盘点与决策

| 入口 | 现有协议 | 决策 | 兼容边界 |
|---|---|---|---|
| HTTP 控制面 `/api/v1/*` | JSON 请求/响应 | **保留 JSON（兼容窗口）**；业务事件可显式选择 `protobuf.v1` 传输 | 现有客户端不改；未知版本 fail-loud，不静默降级 |
| Redis Stream 消息 | 旧 JSON payload + Envelope 包装 | 双轨：新消费可协商 `protobuf.v1`，旧消费者继续 `json` | topic 灰度/回滚开关；关键 topic 仍强制 RELIABLE |
| NNG 控制/数据面 | 旧 JSON/文本 | 兼容期保留；新消息通过统一 Envelope 序列化 | 现场 NNG 核查完成前不破坏现有端点 |
| 扩展路由/一次性任务请求 | JSON | 保持 JSON 兼容入口 | 字段校验失败显式返回错误，不吞错 |
| `messages/MessageEnvelope` | ProtoBuf v1 | ProtoBuf 作为新协议真源 | `protocol_version=1`；超限/截断/畸形 DecodeError 显式失败 |

## 2. 已实现兼容基础层（`messages/compat.py`）

- `negotiate_protocol(offered, allow_legacy_json=True)`：在 `json` 与 `protobuf.v1` 中显式协商；无能力/未知版本/不允许旧 JSON 时抛 `ProtocolNegotiationError`，不静默降级。
- `select_topic_protocol(topic, offered, overrides=...)`：按 topic override 灰度切换或回滚；非法 override fail-loud。
- `envelope_to_json` / `envelope_from_json`：三类消息（MarketSnapshot/TradingCommand/MonitorStatus）与 Envelope 的显式字段/枚举/optional 有无映射；未知字段、未知枚举、类型错误、非有限数、多 payload、超限输入全部显式失败。
- `encode_transport` / `decode_transport`：`protobuf.v1` 走确定性 ProtoBuf；`json` 走确定性 JSON（`sort_keys`），双轨字节稳定可做 golden 回归。
- 回归：`tests/test_messages_compat.py` 覆盖三类消息双轨语义一致、optional 0/缺省区分、畸形/未知字段/未知枚举/超限失败、协商与 topic 灰度回滚。

## 3. 灰度与回滚步骤（后续接入业务时）

1. 部署兼容层，不改变默认协议（默认 `json`）。
2. 按 topic 配置 `overrides={"topic": "protobuf.v1"}` 灰度；指标/日志记录协商结果（`protocol` 字段）。
3. 新旧消费者并行观察 golden 语义与错误率；异常时把 override 回退为 `json` 即可回滚。
4. 旧入口在兼容窗口内保留；待客户端全部升级且外部复核通过后再评估废弃。

## 4. 业务入口接入与灰度演练结果（2026-12-29）

| 入口 | 实现 | 演练验证 |
|---|---|---|
| HTTP | `POST /api/v1/messaging/channels/<topic>/publish` 支持 legacy JSON envelope、规范 JSON envelope 与 `application/x-protobuf`；`POST .../protocol` 运行期灰度/回滚 override | 真实 HTTP server：JSON/protobuf 请求 202、422 畸形/未知协议、override 切 protobuf.v1 后旧 JSON 请求转 protobuf 传输、切回 json 回滚正常 |
| Redis Stream | `RedisStreamAdapter` 支持 `protocol` + `protocol_overrides`，每消息写入 `protocol` 字段；protobuf 有效载荷以 base64 存入 envelope（兼容 decode_responses=True），消费端按字段逐条解码 | 真实 Redis：JSON→protobuf.v1→JSON 三条消息混合写入，同一解码路径还原相同 payload；未知协议/畸形帧显式失败 |
| NNG | `NngAdapter`/`LocalAdapter` 支持 `protocol` + `protocol_overrides`；protobuf 帧用 `__protocol__`+`__envelope_b64__` 包装在 transport dict，旧 JSON 帧保持原样 | 真实 TCP NNG socket：JSON publish→gray protobuf publish→rollback JSON publish 同一订阅均正确接收；畸形/未知标记显式失败；LocalAdapter 同步支持 |
| 配置/控制面 | `read_config`/`create_bus` 校验协议配置并透传；`MessageBus.set_protocol_override` 运行期切换 | 配置非法协议启动 fail-loud；runtime override 返回生效协议 |

演练命令（真实 Redis + 真实 NNG socket + 真实 HTTP server）：

```bash
PW=$(sed -n 's/^-a //p' ~/.rediscli)
PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
  /opt/plugins/env/bin/python -m pytest -q tests/test_protocol_gray_integration.py
```

结果：`tests/test_protocol_gray_integration.py` 5 passed；全量质量门禁 **1034 passed / 0 skipped / 249 文件**。

## 5. 尚未完成（保持诚实）

- 旧 JSON 入口废弃评审与兼容窗口结束后的清理需人工复核；
- 真实 Redis 6.0 环境无 XAUTOCLAIM（生产基线 7.2），Redis 灰度演练以直接字段双轨解码验证，完整消费组接管语义仍依赖生产 Redis 7.2/集群演练；
- 外部真实集群/跨主机 NNG 现场证据与人工签核未完成；整体发布结论仍 **NO-GO**。
