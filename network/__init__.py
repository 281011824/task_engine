"""网络接口层：统一收敛 HTTP / NNG / Redis 等外部通信入口。

子模块：
- ``transport``   ：与协议无关的 RunRequest / RunResult / dispatch 执行入口
- ``http``        ：stdlib HTTP 服务端（APIServer / HealthServer / SSE）

本层只做「协议 ↔ 引擎内部对象」的转换，不承载业务语义，也不反向依赖
``business/``；因此 ``__init__`` 保持零导入，避免与顶层包形成循环依赖。
"""
