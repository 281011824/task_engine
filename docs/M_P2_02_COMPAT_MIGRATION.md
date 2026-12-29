# M-P2-02 协议兼容迁移：范围盘点与双轨方案（2026-12-29 启动）

状态：**IN PROGRESS（兼容适配层与协商已落地，业务入口灰度迁移待后续）**。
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

## 4. 尚未完成（保持诚实）

- 将 `messages/compat.py` 实际接入 HTTP/Redis/NNG 生产数据路径并做真实组件双轨集成测试；
- 真实 Redis/NNG 跨进程灰度演练与回滚证据；
- 迁移后旧 JSON 入口废弃评审与文档/部署清单最终收口；
- 上述完成前 `M-P2-02` 保持 `IN PROGRESS`，整体仍 **NO-GO**。
