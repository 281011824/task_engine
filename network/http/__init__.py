"""HTTP 服务端实现（纯 stdlib，无第三方依赖）。

- ``api_server``：REST 管理面与一次性任务执行
- ``health``    ：健康检查、就绪探针与 Prometheus 指标
- ``sse``       ：通用 Server-Sent Events 帧输出工具

``__init__`` 保持零导入：``api_server`` / ``transport`` 会反向引用顶层包，
提前 re-export 会让导入顺序变成隐式契约。
"""
