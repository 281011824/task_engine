# 演练常态化计划（M-04 / M09）

> 日期：2026-12-29
> 状态：模板与本地汇总脚本已交付（`CLOSED-PENDING-REVIEW`）；**所有真实演练当前均为“待外部执行”**，不得预填结果或伪造证据。
> 配套：`scripts/capacity_report.py`（本地只读汇总）、`docs/observability-and-capacity-template.md`、`docs/deployment_checklist.md`、`task_io_logs/drill/manifest.json`

## 1. 节奏与角色

- **季度演练**：每季度至少一次全量演练窗口；高风险项（掉电、Redis 接管、AZ 故障）可与季度窗口合并但必须分别留证。
- **变更触发**：涉及存储/队列/协调/部署模板/关键业务链路的变更，在发布前补做对应演练或书面说明不适用理由。
- **角色（待责任人确认，当前留空）**：
  - 演练指挥：______（运维/平台）
  - 执行人：______（平台/消息/安全）
  - 业务观察：______（交易/业务）
  - 合规留证：______（合规/安全）
  - 结论签核：______（技术负责人）

## 2. 演练项目矩阵

| ID | 演练项 | 目标 | 前置条件 | 进入/中止/回滚条件 | 证据文件命名（工作区根 `task_io_logs/`） | manifest 更新 | 当前状态 |
|---|---|---|---|---|---|---|---|
| D1 | 多 AZ 故障与节点排空 | 验证多 AZ 打散、PDB 驱逐、单 Pod 故障不影响就绪 | 真实集群访问、K8s 模板渲染、窗口审批 | 进入：基线 `/ready` 全绿；中止：控制面不可用/数据不一致扩大；回滚：按 `scripts/deploy/rollout_rollback.py rollback` | `drill/az_failure_<date>.json` | `evidence_manifest.py --dir` 重生成并 `--verify` | 待外部执行（`BLOCKED-EXTERNAL`） |
| D2 | 网络分区 | 验证 Leader/Agent 失联先停本地、不脑裂、恢复收敛 | 多实例 + 真实 Redis；可控网络隔离手段 | 进入：协调正常、epoch 可见；中止：出现双写或租约异常；回滚：停止演练实例并恢复网络后复核 assignment | `drill/network_partition_<date>.json` | 同上 | 待外部执行 |
| D3 | 时钟漂移 | 验证调度窗口/租约 TTL 对时钟漂移的容忍与告警 | 隔离环境可调整时钟（需审批）；窗口台账开启 | 进入：记录基线窗口；中止：出现提前执行/重复提交；回滚：恢复时钟并核对 fire_id | `drill/clock_drift_<date>.json` | 同上 | 待外部执行 |
| D4 | 磁盘满 | 验证 SQLite FULL/写入失败 fail-closed、告警可见、恢复后可继续 | 隔离分区/配额可控；测试数据 | 进入：记录磁盘基线；中止：出现静默丢消息/成功假象；回滚：释放空间并核对数据库一致性 | `drill/disk_full_<date>.json` | 同上 | 待外部执行 |
| D5 | Redis 接管/重启 | 验证消费组接管、PENDING 回收、重启补偿与追峰 | 真实 Redis 7.2 隔离环境；受控测试前缀 | 进入：记录 lag/PEL 基线；中止：产生越权清理或重复副作用；回滚：停止消费者并按台账核对 | `drill/redis_takeover_<date>.json` | 同上 | 待外部执行 |
| D6 | 掉电恢复 | 实测 RPO ≤ 5s、RTO ≤ 60s | 隔离环境与动力操作窗口；备份/恢复演练脚本 | 进入：记录注入时间线；中止：无法恢复或超出 RPO/RTO 须终止并整改；回滚：按灾备恢复流程 | `drill/power_loss_<date>.json` | 同上 | 待外部执行 |
| D7 | 4h 容量 soak 与混合负载 | 真实 4h soak、容量基线、HTTP+业务+Redis 混合峰值 | 性能环境 + 受控 Redis；`scripts/drill/jobqueue_soak.py` 等 | 进入：记录基线阈值；中止：错误率/延迟超阈值；回滚：停止压测并保留现场证据 | `release/jobqueue_soak_full_<date>.json`（`profile=4h`、`full_4h_soak_executed=true`） | 同上 | 待外部执行；本地仅 smoke（`full_4h_soak_executed=false`） |
| D8 | 告警真实触发 | 12 条规则真实 firing 与路由可达 | promtool + Prometheus/Alertmanager 环境 | 进入：规则加载成功；中止：误报/无法路由；回滚：恢复服务后确认 resolved | `drill/alerts_firing_<date>.json` | 同上 | 待外部执行 |

## 3. 执行步骤（每次演练均适用）

1. **前置检查**：`python cli.py doctor --json`（健康/端口/目录/Redis/磁盘）；保存输出到演练记录；确认无正在进行的发布。
2. **记录基线**：记录 commit（`git rev-parse HEAD`）、配置摘要、`/ready`、关键指标与日志位置；不得包含明文密钥。
3. **执行注入**：严格按窗口与中止条件执行；所有命令与观察时间写入时间线。
4. **证据落盘**：证据 JSON 使用确定性排序与不含密钥；文件名按上表命名；失败即保留现场，不改写历史证据。
5. **更新 manifest**：`python scripts/drill/evidence_manifest.py --dir <evidence_dir>` 重新生成清单并 `--verify`。
6. **本地汇总**：`python scripts/capacity_report.py --input-dir /opt/plugins/task_io_logs --output task_io_logs/release/capacity_report.json --markdown task_io_logs/release/capacity_report.md`；`ok=false` 时逐条记录缺口，不得手工改绿。
7. **结论模板**（人工填写）：
   - 演练 ID/日期/commit：______
   - 实际时间线与关键指标：______
   - 达标结论（通过 / 整改复测 / 不通过）：______
   - 遗留项与责任人/期限：______
   - 签核人/日期：______

## 4. 看板说明

- 本地可交付部分为**可复核的 JSON/Markdown 容量趋势摘要**（`scripts/capacity_report.py` + `docs/observability-and-capacity-template.md`），不冒充 Grafana/Prometheus 看板已上线。
- 真实 Grafana/Prometheus 面板部署、真实告警触发、真实 4h soak 与全部 D1–D8 演练归 M12 `BLOCKED-EXTERNAL`；在完成之前整体结论保持 **NO-GO**。
