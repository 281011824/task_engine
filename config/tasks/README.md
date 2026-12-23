# config/tasks —— 单任务配置

本目录由引擎在启动/运行期自动填充：每个被发现或动态注册的任务生成一个
`<task>.json`，包含开关、参数与来源（`discovered` / `dynamic`）。

- **不要**改 `module` / `class` / `execution` / `source`：这些是引擎维护的元数据。
- 可以改 `enabled` 与 `params`；参数必须匹配任务构造器签名或 `params_schema`，否则启动报错。
- 本目录的 `*.json` 属于运行期产物（已在 `.gitignore` 中忽略），文档与说明保留在本文件。
