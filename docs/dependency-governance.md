# 依赖 / SBOM 治理与升级节奏（M-03 / M07 / M10）

> 日期：2026-12-29
> 状态：`CLOSED-PENDING-REVIEW`（文档与本地可执行检查已交付；真实定时安全扫描运行证据归 M12 `BLOCKED-EXTERNAL`）
> 相关文件：`requirements.lock`、`requirements-optional.txt`、`scripts/dependency_lock.py`、`scripts/generate_sbom.py`、`scripts/release_check.py`、`.github/workflows/audit-gate.yml`

## 1. 当前口径

- 依赖安装一律 `pip install --require-hashes -r requirements.lock`（精确版本 + sha256，禁止区间安装）。
- SBOM 由 `python scripts/generate_sbom.py --commit <sha> --output task_io_logs/release/sbom.cdx.json` 生成；
  `--check` 必须字节级复算一致。
- 发布前统一执行 `python scripts/release_check.py`（依赖锁、SBOM、制品验真、签名验签、证据清单、
  告警/模板/安全默认值、准入材料），任一步失败聚合非零，不产出 GO 结论。
- `core/`、`common/` 保持零第三方依赖；`messages/` 仅依赖可选 `protobuf`（已锁定）。

## 2. 巡检节奏

| 频率 | 动作 | 命令/位置 | 失败处置 |
|---|---|---|---|
| 每次提交/PR | 锁文件与已安装环境一致性 | `python scripts/dependency_lock.py --check --check-installed` | 阻断合并；更新锁文件须说明版本与哈希来源 |
| 每次 PR | SBOM 确定性复算 | `python scripts/generate_sbom.py --check --commit "$GITHUB_SHA"` | 阻断；不得手改 SBOM 产物 |
| 每周（定时） | 已知漏洞扫描（`pip-audit`） | `pip-audit -r requirements.lock`；工具缺失时 **显式失败** 并给出安装/CI 步骤，禁止输出“通过” | 记录 CVE、影响面与处置期限；高危阻断发布 |
| 每月/季度 | 依赖升级评审与跨平台评估 | 本文件 §3；Windows/Linux 依赖行为差异清单 | 按升级流程执行；非 POSIX 支持边界书面确认 |
| 每次发布 | 制品/签名/证据闭环 | `python scripts/release_check.py` | 失败项如实列出并跟进，不跳过签名/验真 |

> 当前本地 CI 工作流（`.github/workflows/audit-gate.yml`）已包含锁安装、锁一致性、SBOM 生成/复算、
> 签名与验签、promtool（缺失 fail-closed）。`pip-audit`/`bandit` 定时任务与真实运行证据需在真实 CI 中补齐，
> 未运行前不得声称已完成安全巡检（M12 `BLOCKED-EXTERNAL`）。

## 3. 升级与回滚流程

1. **提出**：记录依赖名、当前版本、目标版本、上游变更/安全公告、影响目录（`core/`、`network/`、`tasks/`、`business/` 等）。
2. **本地验证**：在隔离环境执行 `pip install --require-hashes -r requirements.lock`；
   跑 `ruff check`、`ruff format --check`、`type_gate.py --production`、定向与全量 pytest（0 skipped）。
3. **更新锁与 SBOM**：重新生成 `requirements.lock`（精确版本 + 新 sha256）与 `sbom.cdx.json`；
   运行 `python scripts/release_check.py`，确认失败项只剩真实外部阻塞。
4. **灰度/回滚**：保留上一版锁文件与制品摘要；出现行为回归立即回滚锁文件并重新验证，
   不得通过放宽断言、删除测试或跳过门禁来“修复”升级问题。
5. **记录**：在 `docs/financial-production-guidance.md` 对应批次记录升级原因、验证结果与回滚点。

## 4. 非 POSIX / 跨平台评估

- 生产部署基线为 Linux/POSIX；非 POSIX 平台启动阶段由 `core/environment_checks.py` 显式拒绝。
- Windows 仅用于开发/CI 便携验证；`windows_portable` job 运行导入、便携测试与
  `python scripts/type_gate.py --production`（新增于 2026-12-29），真实 Windows Runner 结果归 M12。
- 依赖中涉及本地编译/平台差异的包（如 `redis`、`protobuf`、可选 `pynng`/`Pillow`）需在升级时复核
  Windows 安装与回退行为，缺失可选依赖在开发环境按 `quality_gate.py --allow-optional-skips`
  （仅显式本地 reduced 模式）呈现，生产门禁仍要求 0 skip。

## 5. 依赖异常跟踪表（模板，人工填写）

| ID | 依赖/组件 | 版本 | 异常/公告 | 影响模块 | 处置（升级/降级/接受） | 责任人 | 期限 | 状态 |
|---|---|---|---|---|---|---|---|---|
| ______ | ______ | ______ | ______ | ______ | ______ | ______ | ______ | 待评估 |

> 本表与真实 CVE 扫描结果由安全/平台负责人维护；AI 不代填结论或签字。
