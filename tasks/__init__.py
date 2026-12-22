"""示例任务包 — 引擎自动扫描这里的所有 ThreadService 子类。

新增自定义任务只需：
1. 在这里（或子目录）新建 .py 文件
2. 写一个继承 ThreadService 的类，设置 ``name`` 类属性
3. 实现 run_once()，按需覆盖 idle_seconds() 和 __init__()
"""
