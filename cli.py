"""task_engine 本地 CLI — 简洁的任务控制命令行。

用法（两种，等价）::

  cd task_engine/ && python cli.py hello_world start
  python -m task_engine.cli hello_world start

所有命令通过 HealthServer / APIServer 的 HTTP 端点与引擎通信；
引擎未启动时 CLI 会提示先 ``python cli.py run`` 启动引擎。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# 让两种 cwd 都能 import 到 task_engine 包
_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

# ------------------------------------------------------------------ 默认值
_DEFAULT_HEALTH = os.environ.get("TE_HEALTH_PORT", "127.0.0.1:8765")
_DEFAULT_API = os.environ.get("TE_API_PORT", "127.0.0.1:8766")


def _split_host_port(hp: str, default_port: int) -> tuple[str, int]:
    """解析 'host' 或 'host:port' 字符串。"""
    if ":" in hp:
        host, port = hp.rsplit(":", 1)
        return host, int(port)
    return hp, default_port


# ================================================================== HTTP 客户端
class EngineClient:
    """与已运行引擎通信的薄封装。"""

    def __init__(self, health_url: str = _DEFAULT_HEALTH, api_url: str = _DEFAULT_API):
        self.health_host, self.health_port = _split_host_port(health_url, 8765)
        self.api_host, self.api_port = _split_host_port(api_url, 8766)
        self.health_base = f"http://{self.health_host}:{self.health_port}"
        self.api_base = f"http://{self.api_host}:{self.api_port}"

    # --- 底层 --------------------------------------------------------
    def _get(self, base: str, path: str) -> tuple[int, dict | str]:
        url = base + path
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # nosec B310 - CLI fixed http scheme + timeout
                raw = resp.read().decode()
                if resp.headers.get("Content-Type", "").startswith("application/json"):
                    return resp.status, json.loads(raw)
                return resp.status, raw
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            try:
                return exc.code, json.loads(body)
            except Exception:
                return exc.code, body
        except (urllib.error.URLError, ConnectionError, OSError):
            return 0, f"连接失败：{url}（引擎可能未启动）"

    def _post(
        self, base: str, path: str, body: dict | None = None
    ) -> tuple[int, dict | str]:
        url = base + path
        data = json.dumps(body or {}).encode()
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310 - CLI fixed http scheme + timeout
                raw = resp.read().decode()
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode(errors="replace")
            try:
                return exc.code, json.loads(error_body)
            except Exception:
                return exc.code, error_body
        except (urllib.error.URLError, ConnectionError, OSError):
            return 0, f"连接失败：{url}（引擎可能未启动）"

    def _delete(self, base: str, path: str) -> tuple[int, dict | str]:
        url = base + path
        req = urllib.request.Request(url, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - CLI fixed http scheme + timeout
                raw = resp.read().decode()
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            try:
                return exc.code, json.loads(body)
            except Exception:
                return exc.code, body
        except (urllib.error.URLError, ConnectionError, OSError):
            return 0, f"连接失败：{url}（引擎可能未启动）"

    # --- 全局 API ----------------------------------------------------
    def health_ok(self) -> bool:
        code, _ = self._get(self.health_base, "/health")
        return code == 200

    def list_services(self) -> dict:
        """统一返回 {services: {name: info}, count: N}。

        两个后端的结构不同：
          - Health /status    → {"services": {name: {alive, runs, errors, paused, last_result}}}
          - API   /services   → {"services": [{name, alive, snapshot, last_result}]}
        本方法内部做归一化。API 优先，API 不可达时回退 Health。
        """
        code, data = self._get(self.api_base, "/api/v1/services")
        if code == 0:
            code2, data2 = self._get(self.health_base, "/status")
            if code2 != 0 and isinstance(data2, dict) and "services" in data2:
                return {
                    "services": data2["services"],
                    "count": data2.get("count", len(data2["services"])),
                    "_via": "health",
                }
            return {"services": {}, "count": 0, "error": "连接失败"}

        if isinstance(data, dict) and "services" in data:
            services_raw = data["services"]
            count = data.get("count", 0)
            # 归一化为 dict {name: info}
            if isinstance(services_raw, list):
                out = {}
                for item in services_raw:
                    snap = item.get("snapshot", {}) or {}
                    out[item["name"]] = {
                        "alive": item.get("alive", False),
                        "paused": snap.get("paused", False),
                        "runs": snap.get("runs", 0),
                        "errors": snap.get("errors", 0),
                        "last_result": item.get("last_result")
                        or snap.get("last_result"),
                    }
                return {"services": out, "count": count}
            if isinstance(services_raw, dict):
                return {"services": services_raw, "count": count}
        return data if isinstance(data, dict) else {"error": str(data)}

    def health_status(self) -> dict:
        code, data = self._get(self.health_base, "/status")
        return data if isinstance(data, dict) else {"error": str(data)}

    def task_types(self) -> dict:
        code, data = self._get(self.api_base, "/api/v1/task-types")
        return data if isinstance(data, dict) else {"error": str(data)}

    def external_tasks(self) -> list[dict]:
        """外部任务租约（不在本进程跑，但通过心跳被引擎监控）。失败返回空列表。"""
        code, data = self._get(self.api_base, "/api/v1/external/tasks")
        if code != 200 or not isinstance(data, dict):
            return []
        tasks = data.get("tasks")
        return tasks if isinstance(tasks, list) else []

    def history(self, service: str, limit: int = 20) -> dict:
        from urllib.parse import quote

        code, data = self._get(
            self.api_base,
            f"/api/v1/history?service={quote(service)}&limit={limit}",
        )
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def discover(self) -> dict:
        code, data = self._post(self.api_base, "/api/v1/discover")
        return data if isinstance(data, dict) else {"error": str(data)}

    # --- 单任务 API --------------------------------------------------
    def start_service(
        self, name: str, *, class_path: str | None = None, kwargs: dict | None = None
    ) -> dict:
        """动态注册并启动一个服务。class_path 为 None 时默认用 task_engine.tasks.{name}.{Name}Task。"""
        if class_path is None:
            cls_name = (
                "".join(part.capitalize() for part in name.replace("-", "_").split("_"))
                + "Task"
            )
            class_path = f"task_engine.tasks.{name}.{cls_name}"
        payload: dict[str, Any] = {"name": name, "class": class_path}
        if kwargs:
            payload["kwargs"] = kwargs
        code, data = self._post(self.api_base, "/api/v1/services", payload)
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def stop_service(self, name: str) -> dict:
        code, data = self._delete(self.api_base, f"/api/v1/services/{name}")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def pause_service(self, name: str) -> dict:
        code, data = self._post(self.api_base, f"/api/v1/services/{name}/pause")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def resume_service(self, name: str) -> dict:
        code, data = self._post(self.api_base, f"/api/v1/services/{name}/resume")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def terminate_service(self, name: str) -> dict:
        code, data = self._post(self.api_base, f"/api/v1/services/{name}/terminate")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def config_snapshot(self) -> dict:
        """任务配置快照（含 enabled / source / module），用于 status 与 delete。"""
        code, data = self._get(self.api_base, "/api/v1/config")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def save_task_config(self, name: str, payload: dict) -> dict:
        """合并保存单个任务配置（只允许已知键，如 enabled / params / note）。"""
        code, data = self._post(self.api_base, f"/api/v1/config/tasks/{name}", payload)
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def delete_task_config(self, name: str) -> dict:
        """从注册表删除任务（写排除名单 + 删配置记录）。"""
        code, data = self._delete(self.api_base, f"/api/v1/config/tasks/{name}")
        return {
            "_http": code,
            **(data if isinstance(data, dict) else {"error": str(data)}),
        }

    def once(self, service_name: str) -> dict:
        code, data = self._post(self.api_base, "/api/v1/run", {"service": service_name})
        if code != 202 or not isinstance(data, dict) or "task_id" not in data:
            return {
                "_http": code,
                **(data if isinstance(data, dict) else {"error": str(data)}),
            }
        tid = data["task_id"]
        # 轮询最多 15 秒
        for _ in range(15):
            time.sleep(1)
            code2, data2 = self._get(self.api_base, f"/api/v1/run/{tid}")
            if code2 == 200 and isinstance(data2, dict):
                if data2.get("status") in ("done", "error"):
                    return data2
        return data  # 超时返回任务尚未完成的状态


# ================================================================== 输出格式化
def _c(value: str) -> str:
    """简易颜色：终端支持就上色，不支持就原样。"""
    if not sys.stdout.isatty():
        return value
    markers = ("🟢", "🔴", "🟡", "🔵", "🟣", "⬜")
    suffix = ""
    for marker in markers:
        if marker in value:
            suffix = "\033[0m"
            break
    return f"{value}{suffix}"


def _display_width(s: str) -> int:
    """字符串在终端占的显示列数（CJK / emoji / fullwidth → 2，其余 → 1）。

    Python len() 算的是字符数，但终端对齐用的是显示列数。
    例如 "🟢 运行"  len=4，display_width=6（🟢 2 + 空格 1 + 运 2 + 行 1）。
    """
    import unicodedata

    total = 0
    for ch in s:
        cp = ord(ch)
        # 快速路径：ASCII + combining marks → 1
        if cp < 0x1100:
            total += 1
            continue
        # East Asian Width
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F"):  # Wide / Fullwidth → 2
            total += 2
        elif eaw == "A":  # Ambiguous → 2（稳妥起见）
            total += 2
        elif 0x1F300 <= cp <= 0x1FAFF or 0x1F600 <= cp <= 0x1F64F:
            # Emoji 补充（unicodedata 返回 N 但终端实际占 2 列）
            total += 2
        else:
            total += 1
    return total


def _display_pad(s: str, width: int) -> str:
    """按显示宽度右填充空格。"""
    need = width - _display_width(s)
    if need <= 0:
        return s
    return s + " " * need


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    # 用真实显示宽度算列宽
    col_widths = [_display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], _display_width(str(cell)))
    # 彩色表头
    if sys.stdout.isatty():
        header_line = " │ ".join(
            f"\033[1m{_display_pad(h, w)}\033[0m"
            for h, w in zip(headers, col_widths, strict=False)
        )
    else:
        header_line = " │ ".join(
            _display_pad(h, w) for h, w in zip(headers, col_widths, strict=False)
        )
    print(header_line)
    print("─┼─".join("─" * w for w in col_widths))
    for row in rows:
        line = " │ ".join(
            _display_pad(str(c), w) for c, w in zip(row, col_widths, strict=False)
        )
        print(line)


def print_json(data) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


# ================================================================== 子命令实现
def cmd_list(client: EngineClient, name: str | None = None) -> int:
    data = client.list_services()
    if "error" in data:
        print(f"❌  {data['error']}")
        return 1
    services = data.get("services", data)
    external = client.external_tasks()
    if not isinstance(external, list):
        external = []
    if name:
        services = {name: services[name]} if name in services else {}
        external = [
            task for task in external if name in (task.get("name"), task.get("task_id"))
        ]
        if not services and not external:
            print(f"❌  服务 '{name}' 未找到")
            return 1
    if not services and not external:
        print("（引擎运行中，但还没有启动任何服务）")
        return 0
    if services:
        headers = ["NAME", "ALIVE", "PAUSED", "RUNS", "ERRORS", "LAST_RESULT"]
        rows = []
        for sname, info in services.items():
            alive = info.get("alive", False)
            rows.append(
                [
                    sname,
                    "🟢 运行" if alive else "🔴 停",
                    "🟡 暂停" if info.get("paused") else "⬜ —",
                    str(info.get("runs", 0)),
                    str(info.get("errors", 0)),
                    _format_last_result(info.get("last_result")),
                ]
            )
        print_table(headers, rows)
    if external:
        _print_external(external)
    return 0


def _print_external(tasks: list[dict]) -> None:
    """外部任务租约表：心跳年龄是判活依据，lost 说明进程已失联。"""
    if tasks:
        print("\n外部任务（独立进程，心跳租约）：")
    headers = ["NAME", "STATUS", "HEARTBEAT", "RUNS", "ERRORS", "LAST_RESULT"]
    rows = []
    for task in tasks:
        status = task.get("status", "?")
        age = float(task.get("heartbeat_age_seconds") or 0.0)
        rows.append(
            [
                str(task.get("name", "?")),
                "🟢 运行" if status == "running" else f"🔴 {status}",
                f"{age:.1f}s 前",
                str(task.get("runs", 0)),
                str(task.get("errors", 0)),
                _format_last_result(task.get("last_result")),
            ]
        )
    print_table(headers, rows)


def _format_last_result(val) -> str:
    if val is None:
        return "—"
    if isinstance(val, dict):
        # 选最有代表性的 1-2 个 key 拼一起
        keys = list(val.keys())[:3]
        pairs = [f"{k}={val[k]}" for k in keys]
        text = ", ".join(pairs)
        return (text[:30] + "…") if len(text) > 30 else text
    text = str(val)
    return (text[:30] + "…") if len(text) > 30 else text


def _print_inactive(client: EngineClient, running: dict) -> None:
    """展示配置里存在、但当前没有运行实例的任务（已停止 / 已禁用）。

    退出时间与退出码目前没有持久化记录（引擎只保留实例快照，服务移除后即消失），
    因此这里只呈现配置态与累计 runs/errors 能给出的信息。
    """
    cfg = client.config_snapshot()
    code = cfg.pop("_http", 0)
    if code != 200:
        print(f"⚠️  无法读取任务配置（[{code}] {cfg.get('error', '')}），跳过未运行任务")
        return
    rows = []
    for task in cfg.get("tasks", []):
        if not isinstance(task, dict):
            continue
        name = str(task.get("name") or "")
        if not name or name in running:
            continue
        enabled = bool(task.get("enabled", True))
        rows.append(
            [
                name,
                "🔴 未运行" if enabled else "⚪ 已禁用",
                "是" if enabled else "否",
                str(task.get("source", "?")),
                str(task.get("module", "")),
            ]
        )
    if not rows:
        return
    print(f"\n未运行任务（配置中存在、当前无实例）：{len(rows)} 个")
    print_table(["NAME", "STATE", "ENABLED", "SOURCE", "MODULE"], rows)
    print("    ⚪ 已禁用 = 重启引擎也不会自动启动；恢复：python3 cli.py <name> enable")


def cmd_status(client: EngineClient) -> int:
    code, data = client._get(client.health_base, "/health")
    if code == 0:
        print(f"❌  引擎连接失败（health={client.health_base}/health）")
        print("    请先启动引擎:  python cli.py run")
        return 1
    if isinstance(data, dict):
        print(
            f"✅  引擎健康：{data.get('status', 'ok')}  {data.get('dependencies', {})}"
        )
    else:
        print(f"⚠️  引擎健康响应不可解析：{data}")
    code, data = client._get(client.health_base, "/ready")
    if isinstance(data, dict):
        print(f"{'✅' if data.get('ready') else '⚠️'}  Ready: {data.get('checks', {})}")
    cmd_list(client)
    services = client.list_services()
    running = services.get("services", services) if isinstance(services, dict) else {}
    _print_inactive(client, running if isinstance(running, dict) else {})
    return 0


def cmd_types(client: EngineClient) -> int:
    data = client.task_types()
    if "error" in data:
        print(f"❌  {data['error']}")
        return 1
    records = data.get("task_types", [])
    if not records:
        print("（没有可注册的任务类型）")
        return 0
    headers = ["NAME", "CLASS", "VERSION", "STATUS", "REMOTE"]
    rows = []
    for rec in records:
        rows.append(
            [
                rec.get("name", ""),
                rec.get("class", rec.get("class_name", ""))
                or rec.get("class_path", ""),
                rec.get("version", "—"),
                rec.get("status", "active"),
                "✅" if rec.get("remote_invocable") else "⬜",
            ]
        )
    print_table(headers, rows)
    print(f"\n共 {len(records)} 种类型   source={data.get('source', '—')}")
    return 0


def cmd_discover(client: EngineClient) -> int:
    data = client.discover()
    if "error" in data:
        print(f"❌  {data['error']}")
        return 1
    print(f"✅  扫描完成：generation={data.get('generation', '—')}")
    print(
        f"    新增 +{len(data.get('added', []))}  更新 ~{len(data.get('updated', []))} "
        f"删除 -{len(data.get('missing', []))}"
    )
    if data.get("errors"):
        print(f"    ⚠️  错误：{len(data['errors'])} 条（详细见引擎日志）")
    return 0


def cmd_task_start(client: EngineClient, name: str, args) -> int:
    """启动任务：要求已 enable（enabled=true），并按配置里的 module/class 精确启动。"""
    task = _load_task_record(client, name)
    if task is None:
        return 1
    if not bool(task.get("enabled", True)):
        print(f"❌  {name} 处于禁用状态（enabled=false）")
        print(f"    先执行：python3 cli.py {name} enable")
        return 1

    module = str(task.get("module") or "")
    cls_name = str(task.get("class") or "")
    # 长跑型流水线任务（如 video_*）没有 remote_invocable，API 按安全规则拒绝单独实例化
    if not _is_remote_invocable(client, name, cls_name):
        print(
            "ℹ️  该任务不支持热启动（未声明 remote_invocable），需重启引擎后随启动运行："
        )
        print("    python3 cli.py stop && python3 cli.py run")
        return 1

    kwargs = _parse_kwargs(getattr(args, "kwargs", None))
    class_path = f"{module}.{cls_name}" if module and cls_name else None
    result = client.start_service(name, class_path=class_path, kwargs=kwargs or None)
    return _print_result(result, "✅", "启动成功", False)


def cmd_task_stop(client: EngineClient, name: str, args) -> int:
    result = client.stop_service(name)
    return _print_result(result, "✅", "已停止并移除", False)


def cmd_task_pause(client: EngineClient, name: str, args) -> int:
    result = client.pause_service(name)
    return _print_result(result, "✅", "已暂停（下一个 idle 检查点生效）", False)


def cmd_task_resume(client: EngineClient, name: str, args) -> int:
    result = client.resume_service(name)
    return _print_result(result, "✅", "已恢复执行", False)


def cmd_task_terminate(client: EngineClient, name: str, args) -> int:
    """terminate 和 stop 对引擎等价（都是 stop + remove），但保留别名方便理解。"""
    result = client.terminate_service(name)
    return _print_result(result, "✅", "已终止并移除", False)


def _load_task_record(client: EngineClient, name: str) -> dict | None:
    """取单个任务配置；不存在时打印可用列表并返回 None。"""
    cfg = client.config_snapshot()
    code = cfg.pop("_http", 0)
    if code != 200:
        print(f"❌  读取任务配置失败 [{code}] {cfg.get('error', cfg)}")
        return None
    tasks = {
        str(t.get("name")): t
        for t in cfg.get("tasks", [])
        if isinstance(t, dict) and t.get("name")
    }
    if name not in tasks:
        print(f"❌  没有名为 '{name}' 的任务配置")
        print(f"    可用任务: {', '.join(sorted(tasks)) or '（无）'}")
        return None
    return tasks[name]


def cmd_task_disable(client: EngineClient, name: str, args) -> int:
    """禁用任务：停掉运行实例 + 配置 enabled=false，重启后不再自动启动。

    任务仍可见（``status`` 显示 ⚪ 已禁用）；要再跑需先 ``enable`` 再 ``start``。
    """
    if _load_task_record(client, name) is None:
        return 1

    # 1) 在跑就先停；停止失败不继续改配置，避免"配置说禁用、实际还在跑"
    running = client.list_services()
    if name in (running.get("services") or {}):
        result = client.stop_service(name)
        stop_code = result.pop("_http", 0)
        if stop_code not in (200, 204):
            print(f"❌  停止失败 [{stop_code}] {result.get('error', result)}")
            return 1
        print(f"🔴  已停止运行中的 {name}")

    # 2) 落盘禁用（sync 会保留用户设置的 enabled，重启后仍不启动）
    saved = client.save_task_config(name, {"enabled": False})
    save_code = saved.pop("_http", 0)
    if save_code != 200:
        print(f"❌  写入配置失败 [{save_code}] {saved.get('error', saved)}")
        return 1
    print(f"✅  已禁用 {name}：enabled=false，下次启动引擎不会再自动运行")
    print(f"    恢复：python3 cli.py {name} enable && python3 cli.py {name} start")
    return 0


def cmd_task_delete(client: EngineClient, name: str, args) -> int:
    """从注册表删除任务：删配置记录 + 写入排除名单，之后不再可见、不再发现。

    与 ``disable`` 的区别：disable 只改 enabled，随时可 enable 回来；
    delete 之后 ``status`` 与配置里都不再有它，恢复需手动编辑
    ``config/engine.json`` 的 ``runtime.excluded_tasks``。
    """
    if _load_task_record(client, name) is None:
        return 1

    # 先停：API 侧遇到运行中的任务会 409，这里提前给出明确动作
    running = client.list_services()
    if name in (running.get("services") or {}):
        result = client.stop_service(name)
        stop_code = result.pop("_http", 0)
        if stop_code not in (200, 204):
            print(f"❌  停止失败 [{stop_code}] {result.get('error', result)}")
            return 1
        print(f"🔴  已停止运行中的 {name}")

    result = client.delete_task_config(name)
    code = result.pop("_http", 0)
    if code != 200:
        print(f"❌  删除失败 [{code}] {result.get('error', result)}")
        return 1
    print(f"✅  已从注册表删除 {name}：配置记录已删除，任务不再出现在 status 中")
    print(
        "    恢复：从 config/engine.json 的 runtime.excluded_tasks 移除该名字后重启；"
        "任务包内的任务会自动重建，其余需手动恢复其配置记录"
    )
    return 0


def _is_remote_invocable(client: EngineClient, name: str, cls_name: str = "") -> bool:
    """任务是否声明了 remote_invocable（决定能否通过 API 单独热启动）。

    ``/api/v1/task-types`` 的 ``name`` 是注册名（如 hello_world），
    ``class`` 可能为空；两处都匹配，匹配不到按"不可热启动"处理。
    """
    data = client.task_types()
    if not isinstance(data, dict):
        return False
    for item in data.get("task_types", []):
        if not isinstance(item, dict):
            continue
        cls_field = str(item.get("class") or "")
        if (
            item.get("name") == name
            or (cls_name and cls_field == cls_name)
            or (cls_name and cls_field.endswith("." + cls_name))
        ):
            return bool(item.get("remote_invocable"))
    return False


def cmd_task_enable(client: EngineClient, name: str, args) -> int:
    """使能已禁用的任务：只写 enabled=true，不启动（启动用 start）。"""
    if _load_task_record(client, name) is None:
        return 1

    saved = client.save_task_config(name, {"enabled": True})
    save_code = saved.pop("_http", 0)
    if save_code != 200:
        print(f"❌  写入配置失败 [{save_code}] {saved.get('error', saved)}")
        return 1
    print(f"✅  已使能 {name}（enabled=true）")
    print(f"    启动：python3 cli.py {name} start")
    return 0


def cmd_task_once(client: EngineClient, name: str, args) -> int:
    print(f"🔵  一次性执行 {name} ... (最多等 15s)")
    result = client.once(name)
    status = result.get("status", "unknown")
    if status == "done":
        print(f"✅  完成  result={result.get('result')}")
        return 0
    if status == "error":
        err = result.get("error", {})
        print(f"❌  失败  {err}")
        return 1
    print(
        f"⏳  未完成  当前状态={status}  (可 GET /api/v1/run/{result.get('task_id')})"
    )
    return 0


def cmd_task_status(client: EngineClient, name: str, args) -> int:
    """查看单个任务；已注册但无运行实例时展示配置态，而非误报未找到。"""
    data = client.list_services()
    if "error" in data:
        print(f"❌  {data['error']}")
        return 1
    services = data.get("services", data)
    external = client.external_tasks()
    has_external = isinstance(external, list) and any(
        name in (task.get("name"), task.get("task_id"))
        for task in external
        if isinstance(task, dict)
    )
    if name in services or has_external:
        return cmd_list(client, name)

    task = _load_task_record(client, name)
    if task is None:
        return 1
    enabled = bool(task.get("enabled", True))
    print_table(
        ["NAME", "STATE", "ENABLED", "SOURCE", "MODULE"],
        [
            [
                name,
                "🔴 未运行" if enabled else "⚪ 已禁用",
                "是" if enabled else "否",
                str(task.get("source", "?")),
                str(task.get("module", "")),
            ]
        ],
    )
    return 0


def cmd_task_history(client: EngineClient, name: str, args) -> int:
    """打印该任务最近 N 次执行（需引擎启用 --history-db）。"""
    limit = int(getattr(args, "limit", 20) or 20)
    result = client.history(name, limit)
    http_code = result.pop("_http", 0)
    if http_code != 200 or "error" in result:
        print(f"❌  [{http_code}] {result.get('error', '查询失败')}")
        return 1
    if not result.get("enabled"):
        print(
            "⚠️  引擎未启用运行历史；启动时加 --history-db task_io_logs/run_history.db"
        )
        return 0

    stats = result.get("stats") or {}
    print(
        f"📜  {name}  累计 {stats.get('runs', 0)} 次，失败 {stats.get('errors', 0)} 次"
    )
    rows = result.get("runs") or []
    if not rows:
        print("    （暂无记录）")
        return 0
    for row in rows:
        flag = "✅" if row.get("ok") else "❌"
        print(
            f"    {flag} #{row['id']}  {row['finished_at']}  {row['elapsed_ms']:.1f}ms"
        )
        if not row.get("ok") and row.get("error"):
            lines = [ln for ln in row["error"].splitlines() if ln.strip()]
            print(f"        {lines[-1] if lines else 'unknown error'}")
    return 0


def cmd_task_watch(client: EngineClient, name: str, args) -> int:
    interval = getattr(args, "interval", 2)
    print(f"🔵  监控 {name}（{interval}s 刷新，Ctrl+C 退出）\n")
    try:
        while True:
            result = client.list_services()
            services = (
                result.get("services", result) if isinstance(result, dict) else {}
            )
            info = services.get(name)
            # 清屏 + 光标归位
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
            if info:
                alive = "🟢 运行" if info.get("alive") else "🔴 停"
                paused = "🟡 暂停" if info.get("paused") else "⬜ 正常"
                print(f"[{time.strftime('%H:%M:%S')}]  {name:<20} {alive}  {paused}")
                print(f"  runs={info.get('runs', 0)}  errors={info.get('errors', 0)}")
                print(f"  last_result={info.get('last_result')}")
            else:
                print(f"[{time.strftime('%H:%M:%S')}]  {name:<20} ❌  未找到")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nBye.")
    return 0


def cmd_task_restart(client: EngineClient, name: str, args) -> int:
    """便捷命令：先停再启动。"""
    print(f"🔄  重启 {name} ...")
    stop_r = client.stop_service(name)
    if stop_r.get("_http", 0) not in (200, 204, 404):
        return _print_result(stop_r, "❌", "停止失败", True)
    kwargs = _parse_kwargs(getattr(args, "kwargs", None))
    start_r = client.start_service(name, kwargs=kwargs or None)
    return _print_result(start_r, "✅", "重启成功", False)


def _parse_kwargs(raw: list[str] | None) -> dict | None:
    """解析 'key=val' 形式的 --kwargs 参数。"""
    if not raw:
        return None
    out = {}
    for item in raw:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"--kwargs 需形如 key=value，收到 '{item}'"
            )
        k, v = item.split("=", 1)
        with contextlib.suppress(Exception):
            v = json.loads(v)  # 支持 --kwargs count=42 / name="hi" / list=[1,2]
        out[k] = v
    return out


def _print_result(result: dict, ok_emoji: str, ok_msg: str, ascii_only: bool) -> int:
    http_code = result.pop("_http", 0)
    if "error" in result and "status" not in result:
        print(f"❌  [{http_code}] {result['error']}")
        print_json(result) if ascii_only else None
        return 1
    status = result.get("status", "")
    if status in ("started", "running", "paused") or http_code in (200, 201, 202):
        print(f"{ok_emoji}  {ok_msg}  name={result.get('name', '')}")
        if result.get("services_count") is not None:
            print(f"    当前共 {result['services_count']} 个服务在跑")
        return 0
    print_json(result)
    return 1


# ================================================================== 引擎进程生命周期

_PID_DIR = Path(tempfile.gettempdir())


def _pid_file_path(health_port: int) -> Path:
    return _PID_DIR / f"task_engine_{health_port}.pid"


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmd_stop(args, client: EngineClient) -> int:
    """优雅停止引擎进程（优先 PID 文件，回退端口查找）。"""
    health_host, health_port = _split_host_port(args.health_url, 8765)

    # --- 路径 1：PID 文件 ---
    pid_file = _pid_file_path(health_port)
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
        except ValueError:
            pid_file.unlink(missing_ok=True)
            print(f"⚠️  PID 文件格式损坏，已清理：{pid_file}")
        else:
            if not _is_pid_alive(pid):
                pid_file.unlink(missing_ok=True)
                print(f"⚠️  PID {pid} 进程不存在，已清理孤儿 PID 文件")
            else:
                print(f"📤  发送 SIGTERM 给 PID {pid}")
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError as exc:
                    print(f"❌  发信号失败：{exc}")
                    return 1

                # 等待端口释放
                deadline = time.time() + 10
                while time.time() < deadline:
                    time.sleep(0.5)
                    if not client.health_ok():
                        print("✅ 引擎已优雅停止（端口释放）")
                        pid_file.unlink(missing_ok=True)
                        return 0

                # 超时 → SIGKILL
                print("⚠️  SIGTERM 超时 10s，发送 SIGKILL 强制终止")
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
                time.sleep(1)
                pid_file.unlink(missing_ok=True)
                if not client.health_ok():
                    print("✅ 引擎已被强制终止")
                    return 0
                print(f"❌ 引擎仍在运行，进程 {pid} 未能终止")
                return 1

    # --- 路径 2：端口查找（fuser / ss） ---
    print(f"🔍  未找到 PID 文件，尝试从端口 {health_port} 查找进程 ...")
    pids: list[int] = []
    with contextlib.suppress(subprocess.TimeoutExpired, FileNotFoundError):
        result = subprocess.run(
            ["fuser", f"{health_port}/tcp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0:
            pids = [int(p) for p in result.stdout.strip().split() if p.isdigit()]
    if not pids:
        # 再试 ss
        with contextlib.suppress(subprocess.TimeoutExpired, FileNotFoundError):
            result = subprocess.run(
                ["ss", "-tlnp"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            for line in result.stdout.splitlines():
                if f":{health_port}" in line and "pid=" in line:
                    import re

                    match = re.search(r"pid=(\d+)", line)
                    if match:
                        pids.append(int(match.group(1)))
    if not pids:
        print("❌  找不到引擎进程")
        print(f"    PID 文件：{pid_file}（不存在）")
        print(f"    端口 {health_port}/tcp：无监听")
        print("    → 引擎可能未启动，或不在本机")
        return 1

    print(f"📤  向进程 {pids} 发送 SIGTERM")
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    time.sleep(3)

    survivors = [p for p in pids if _is_pid_alive(p)]
    if survivors:
        print(f"⚠️  {len(survivors)} 个进程未退出，发送 SIGKILL")
        for pid in survivors:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(1)

    if not client.health_ok():
        print(f"✅ 引擎已停止（终止 {len(pids)} 个进程）")
        return 0
    print("❌ 引擎仍在运行")
    return 1


def cmd_engine_pause(client: EngineClient) -> int:
    """暂停所有已注册的服务（引擎级暂停）。"""
    info = client.list_services()
    services = info.get("services", {})
    if not services:
        print("⚠️  没有运行中的服务")
        return 0
    done = skipped = failed = 0
    for name, meta in sorted(services.items()):
        if meta.get("paused"):
            skipped += 1
            continue
        result = client.pause_service(name)
        # pause/resume 端点成功返回 HTTP 200 + {"status": "paused"|"running"}
        if result.get("_http") == 200 and result.get("status") == "paused":
            done += 1
        else:
            failed += 1
    print(f"⏸️  完成：暂停 {done} / 已暂停跳过 {skipped} / 失败 {failed}")
    return 0 if failed == 0 else 1


def cmd_engine_resume(client: EngineClient) -> int:
    """恢复所有被暂停的服务（引擎级恢复）。"""
    info = client.list_services()
    services = info.get("services", {})
    if not services:
        print("⚠️  没有运行中的服务")
        return 0
    done = skipped = failed = 0
    for name, meta in sorted(services.items()):
        if not meta.get("paused"):
            skipped += 1
            continue
        result = client.resume_service(name)
        if result.get("_http") == 200 and result.get("status") == "running":
            done += 1
        else:
            failed += 1
    print(f"▶️  完成：恢复 {done} / 未暂停跳过 {skipped} / 失败 {failed}")
    return 0 if failed == 0 else 1


# ================================================================== 引擎启动子命令
def cmd_run(args, extra_args: list[str] | None = None) -> int:
    """以子进程方式启动引擎（Ctrl+C 两次可退出）。"""
    import task_engine.run as run_mod

    return run_mod.main(extra_args or [])


# ================================================================== main
_GLOBAL_CMDS = frozenset(
    ["run", "list", "status", "types", "discover", "stop", "pause", "resume"]
)

# 生成器命令：本地文件操作，不需要引擎在跑；参数由子命令自己的 parser 解析
_SCAFFOLD_CMDS = frozenset(["create"])
# 本地运维命令：读取本地配置/环境做自检，不需要引擎在跑
_LOCAL_CMDS = frozenset(["doctor"])
# 已废弃的旧入口：保留识别，给出迁移指引而不是静默改行为
_DEPRECATED_CMDS = frozenset(["new-project", "new_project"])

# 这些全局命令不需要 health_ok（stop 靠 PID/端口，pause/resume 需要但在函数内部自己判断）
_NO_HEALTH_CHECK = frozenset(["stop"])


def _build_parser() -> argparse.ArgumentParser:
    """构造 CLI 参数解析器；帮助文本与历史入口保持完全一致。"""
    parser = argparse.ArgumentParser(
        prog="task_engine.cli",
        description="task_engine 本地 CLI — 简洁的任务控制命令行",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
用法：
  python cli.py run [engine args]   启动引擎（等同于 python run.py ...）
  python cli.py list                列出所有运行中服务
  python cli.py status              引擎就绪检查 + 服务列表
  python cli.py types               列出所有可用任务类
  python cli.py discover            强制热扫描
  python cli.py doctor              单命令环境自检（依赖/配置/secret/端口/磁盘/Redis）
  python cli.py create project --name demo
                                    创建独立进程运行的项目（packages/projects/）
  python cli.py create module --name demo
                                    创建依附引擎进程的模块（packages/modules/）
  python cli.py create task --name demo
                                    创建内置引擎的任务（packages/tasks/）

  python cli.py <任务名> <操作>      单任务控制（自然语言语法）
    操作:  start / stop / pause / resume / terminate / disable / delete /
           enable / once / restart / watch / status / history

  disable = 禁用（停实例 + enabled=false，任务仍可见；恢复需 enable 再 start）
  enable  = 使能（只写 enabled=true，不启动）
  delete  = 从注册表删除（删配置记录 + 写 runtime.excluded_tasks，之后不可见）

示例：
  python cli.py run --api-port 8766 --only counter
  python cli.py list
  python cli.py video_camera disable     # 禁用摄像头任务（可恢复）
  python cli.py video_camera enable      # 使能
  python cli.py video_camera start       # 启动（长跑任务需重启引擎）
  python cli.py video_camera delete      # 从注册表彻底删除（需手改配置才能恢复）
  python cli.py hello_world start --kwargs say_hello=bonjour
  python cli.py hello_world pause
  python cli.py hello_world watch --interval 1
  python cli.py image_proc history --limit 10
""",
    )
    parser.add_argument(
        "--health-url",
        default=_DEFAULT_HEALTH,
        help=f"HealthServer host:port（默认 {_DEFAULT_HEALTH}）",
    )
    parser.add_argument(
        "--api-url",
        default=_DEFAULT_API,
        help=f"APIServer host:port（默认 {_DEFAULT_API}）",
    )
    parser.add_argument(
        "--kwargs",
        action="append",
        default=None,
        help="start 时传 kwargs：--kwargs say_hello=bonjour --kwargs count=5",
    )
    parser.add_argument(
        "--interval", type=float, default=2.0, help="watch 模式刷新秒数（默认 2.0）"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="history 模式返回记录条数（默认 20，最大 500）",
    )
    parser.add_argument(
        "arg1",
        nargs="?",
        default=None,
        help="全局命令名（run/list/status/types/discover）或任务名",
    )
    parser.add_argument(
        "arg2",
        nargs="?",
        default=None,
        help="对任务的操作：start/stop/pause/resume/terminate/disable/delete/"
        "enable/once/restart/watch/status/history",
    )
    return parser


def _dispatch_pre_client(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    unknown: list[str],
) -> int | None:
    """处理无需已运行引擎的本地命令；返回退出码，None 表示继续客户端流程。"""
    # --- create：生成 project / module / task 三类资源（起引擎前也能用） ---
    if args.arg1 in _SCAFFOLD_CMDS:
        from task_engine.scaffold.cli import create_main

        extra = ([args.arg2] if args.arg2 else []) + list(unknown)
        return create_main(extra)

    # --- doctor：本地环境自检，不依赖引擎运行 ---
    if args.arg1 in _LOCAL_CMDS:
        from task_engine.scripts.doctor import main as doctor_main

        extra = ([args.arg2] if args.arg2 else []) + list(unknown)
        return doctor_main(extra)

    # --- new-project：已废弃，只给出迁移指引 ---
    if args.arg1 in _DEPRECATED_CMDS:
        hint = "project"
        print(
            f"❌  `new-project` 已废弃，请改用：python3 cli.py create {hint} --name <名字>",
            file=sys.stderr,
        )
        print(
            "    三类资源：create project（独立进程）/ create module（依附引擎进程）"
            "/ create task（内置引擎）",
            file=sys.stderr,
        )
        return 2

    # --- run 特殊处理：把 run 后面的所有参数透传给 run.py ---
    if args.arg1 == "run":
        # unknown 里会是 --api-port 8766 这类
        return cmd_run(args, unknown)

    if args.arg1 is None:
        parser.print_help()
        return 0
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口：解析参数并分发本地/全局/单任务命令，返回进程退出码。"""
    parser = _build_parser()
    args, unknown = parser.parse_known_args(argv)
    early = _dispatch_pre_client(parser, args, unknown)
    if early is not None:
        return early

    client = EngineClient(args.health_url, args.api_url)

    # --- 全局命令 ---
    if args.arg1 in _GLOBAL_CMDS:
        if args.arg1 == "stop":
            # stop 不强制 health_ok（靠 PID 文件 / 端口查找）
            return cmd_stop(args, client)
        if not client.health_ok():
            print(f"❌  引擎未启动（health={args.health_url}/health 连接失败）")
            print("    先启动引擎:  python cli.py run --api-port 8766")
            return 1
        return _route_global(args.arg1, client)

    # --- 单任务命令 ---
    name = args.arg1
    action = args.arg2 or "status"
    if not client.health_ok():
        print(f"❌  引擎未启动（health={args.health_url}/health 连接失败）")
        print("    先启动引擎:  python cli.py run --api-port 8766")
        return 1
    return _route_task(name, action, client, args)


def _route_global(cmd: str, client: EngineClient) -> int:
    if cmd == "list":
        return cmd_list(client)
    if cmd == "status":
        return cmd_status(client)
    if cmd == "types":
        return cmd_types(client)
    if cmd == "discover":
        return cmd_discover(client)
    if cmd == "pause":
        return cmd_engine_pause(client)
    if cmd == "resume":
        return cmd_engine_resume(client)
    return 0


def _route_task(name: str, action: str, client: EngineClient, args) -> int:
    actions = {
        "start": cmd_task_start,
        "stop": cmd_task_stop,
        "pause": cmd_task_pause,
        "resume": cmd_task_resume,
        "terminate": cmd_task_terminate,
        "disable": cmd_task_disable,
        "delete": cmd_task_delete,
        "enable": cmd_task_enable,
        "once": cmd_task_once,
        "watch": cmd_task_watch,
        "restart": cmd_task_restart,
        "status": cmd_task_status,
        "history": cmd_task_history,
    }
    handler = actions.get(action)
    if handler is None:
        # 如果 action 不是已知操作，当作引擎参数透传的 run 命令处理一下——不对，那用户输错了
        print(f"❌  未知操作: '{action}'")
        print(f"    可用操作: {', '.join(sorted(actions))}")
        return 1
    return handler(client, name, args)


if __name__ == "__main__":
    sys.exit(main())
