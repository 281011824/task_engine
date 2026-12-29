"""HTTP 端点轮询面板。"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

# scripts/monitor.py → 包根在上两级，两种 cwd 都支持
_PKG_ROOT = Path(__file__).resolve().parents[2]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))


def fetch(path: str, base: str = "http://127.0.0.1:8765") -> dict:
    url = f"{base}{path}"
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return {"error": f"unsupported monitor url: {url}"}
    try:
        with urllib.request.urlopen(  # nosec B310 - http/https validated above
            url, timeout=2
        ) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.URLError as exc:
        return {"error": str(exc)}


def main() -> int:
    print("Polling HealthServer every 2s. Ctrl+C to quit.\n")
    try:
        while True:
            health = fetch("/health")
            status = fetch("/status")
            ready = fetch("/ready")

            # 简易摘要
            svc_summary = []
            for name, info in status.get("services", {}).items():
                flag = "🟢" if info.get("alive") else "🔴"
                svc_summary.append(
                    f"  {flag} {name:<15} runs={info.get('runs', 0):>3} errors={info.get('errors', 0)}"
                )

            print("\033[2J\033[H", end="")  # 清屏
            print(f"[Health]   {health}")
            print(f"[Ready]    {ready}")
            print(f"[Services] ({status.get('count', 0)} total)")
            print("\n".join(svc_summary) or "  (none)")
            print(f"\nUpdated at {time.strftime('%H:%M:%S')}")
            time.sleep(2)
    except KeyboardInterrupt:
        print("\nBye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
