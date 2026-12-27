# task_engine/config —— 引擎配置目录

所有**具体参数**集中在这里，代码里只保留结构与默认值语义。优先级：

```
命令行参数  >  config/engine.json  >  代码内置默认值
```

## 目录

| 路径 | 谁写 | 说明 |
|------|------|------|
| `engine.json` | 人 | 引擎级参数：监听地址、任务包、执行形态、队列、协调、日志、面板、外部任务 |
| `tasks/<task>.json` | 人 + 引擎 | 单任务开关与参数；首次发现自动生成，之后只更新元数据，**不覆盖你改过的值** |
| `tasks/`（运行时生成） | 引擎 | 动态注册/热发现的任务会自动出现，`source=dynamic` 表示运行期注册 |
| `registry.json` | 引擎 | 动态注册快照（状态 / runs / errors / 参数），每 2s 刷新；**勿手改** |

改动 `engine.json` 后需要重启引擎生效；改动 `tasks/*.json` 后可在面板里重启对应任务，
或 `DELETE` + `POST /api/v1/services` 重新拉起。

## engine.json 分组

| 分组 | 关键参数 | 说明 |
|------|----------|------|
| `server` | `http_host` / `http_port` / `api_port` / `auth_token` | 健康端口与控制 API；非回环绑定必须配 token |
| `runtime` | `tasks_package` / `only` / `watch_dirs` / `scan_interval` / `hot_registry` / `auto_start_new` | 发现范围与热更新 |
| `execution` | `isolation` / `worker_process` | 全部子进程隔离 / Manager+Worker 模式 |
| `jobs` | `db` / `concurrency` / `lease_seconds` / `max_attempts` | 一次性任务持久队列 |
| `coordination` | `enabled` / `redis_url` / `zone` / `capacity` / `key_prefix` | 多实例协调 |
| `logging` | `daemon` / `log_file` / `log_max_bytes` / `log_backups` | 后台运行与日志轮转 |
| `panel` | `enabled` / `refresh_interval` / `allow_engine_control` | 监控面板 |
| `external` | `heartbeat_interval` / `lost_factor` / `command_ttl_seconds` | 外部任务租约判活、未 ACK 指令有效期与重投间隔（=心跳周期） |

未知分组或未知键会**直接报错并拒绝启动**（避免拼写错误被静默忽略）。

**敏感信息**：`GET /api/v1/config`、`/api/v1/panel/state`、`GET /api/v1/config/tasks/{name}` 与 `ConfigStore.snapshot()` 返回的都是**脱敏视图**——`auth_token` 与连接串密码段显示为 `***`，协议/用户名/主机保留；面板写回时 `***` 会被还原成当前真实值。BATCH-30 起 `server.auth_token`、`coordination.redis_url` 与 RBAC `tokens` 键可写 `env:NAME` 或 `file:PATH` 引用（相对路径以配置文件目录为基准），配置写回保留引用而不落盘解析后的 secret；`file:` secret 必须非其他用户可读写执行、非组可写（推荐 `0600`/`0640`）、≤64KB 且非空。`auth_token`/secret 文件支持换行分隔最多 8 个 token 的灰度 ring（滚动重启生效；热重载见 Q-P3-01）。文件本身仍建议 `0640`，生产不推荐明文保存 token。

## tasks/<task>.json

```json
{
  "name": "counter",
  "enabled": true,
  "params": {"interval": 2.0},
  "note": "本机调试用",
  "module": "task_engine.tasks.counter_task",
  "class": "CounterTask",
  "execution": "thread",
  "source": "discovered"
}
```

- `enabled=false`：引擎启动时跳过该任务（文件保留，便于随时改回）。
- `params`：按任务构造器或 `params_schema` 校验后注入；无法识别的参数启动即报错。
- `module` / `class` / `execution` / `source` 由引擎维护，手改无效（下次同步会覆盖）。
